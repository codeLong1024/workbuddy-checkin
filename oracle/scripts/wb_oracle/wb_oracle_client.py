# -*- coding: utf-8 -*-
"""wb_oracle 共用 Python 通道 —— travel / checkin 等脚本的鉴权底层（单点维护）。

职责：
1. 定位真实 Electron 运行时 —— 客户端 5.12.3 起为版本化布局，顶层 WorkBuddy.exe
   只是启动器（打 activation-log 后派生子进程），不再接受 ELECTRON_RUN_AS_NODE
   跑脚本；真实运行时在 versions/<x.y.z>/WorkBuddy-app.exe，取版本号最大者，
   找不到回退顶层 WorkBuddy.exe（旧布局）。
2. 定位 wb_oracle 目录（含 main.js）—— 顺序：WB_ORACLE_DIR > 脚本同级 > 上一级。
3. 借客户端进程代发已鉴权请求（token 只在客户端内存里流转，不落盘、不进 argv）。
4. 解析 oracle stdout 契约：`HTTP <status>` 行 + 其后的原始 body。

异常：
    OracleError        环境/登录态不可用，调用方一般映射为退出码 2（提示重登）
    OracleOutputError  （OracleError 子类）进程跑通但 stdout 无 `HTTP <status>` 行
"""

import json
import os
import subprocess
import sys


class OracleError(RuntimeError):
    """环境 / 登录态层错误。"""


class OracleOutputError(OracleError):
    """oracle 进程正常结束但输出不符合 `HTTP <status>` 契约。"""


def _default_base():
    """客户端安装根目录（版本化布局的 versions/ 在其下）。"""
    if sys.platform == "darwin":
        # macOS：二进制在 .app 内，无 versions/ 子目录（直取即兼容旧布局）
        return "/Applications/WorkBuddy.app/Contents/MacOS"
    return os.path.join(
        os.environ.get("LOCALAPPDATA", os.path.expanduser("~/AppData/Local")),
        "Programs", "WorkBuddy")


def _bin_names():
    return ("WorkBuddy-app.exe", "WorkBuddy-app", "WorkBuddy.exe", "WorkBuddy")


def find_exe(base=None):
    """返回可执行脚本的 Electron 路径，客户端不存在时返回 None。

    5.12.3 起 Windows 客户端改为版本化布局：顶层 WorkBuddy.exe 只是启动器
    （打 activation-log 后派生子进程），不再接受 ELECTRON_RUN_AS_NODE 跑脚本；
    真实运行时在 versions/<x.y.z>/WorkBuddy-app.exe，取版本号最大者。
    无版本化目录（旧布局 / macOS）时回退到根目录下的裸二进制。
    """
    base = base or _default_base()
    ver_dir = os.path.join(base, "versions")
    best = None
    try:
        for name in os.listdir(ver_dir):
            parts = tuple(int(x) for x in name.split(".") if x.isdigit())
            for b in _bin_names():
                cand = os.path.join(ver_dir, name, b)
                if os.path.isfile(cand) and (best is None or parts > best[0]):
                    best = (parts, cand)
                    break
    except OSError:
        pass
    if best:
        return best[1]
    for b in _bin_names():
        legacy = os.path.join(base, b)
        if os.path.isfile(legacy):
            return legacy
    return None


def find_dir(here=None):
    """定位 wb_oracle 目录（含 main.js），找不到返回 None。

    顺序：WB_ORACLE_DIR 显式指定 > here/wb_oracle（单模块安装）>
    here/../wb_oracle（共享安装）> here 自身（client 与 main.js 同目录时）。
    """
    env = os.environ.get("WB_ORACLE_DIR")
    if env:
        return env if os.path.isfile(os.path.join(env, "main.js")) else None
    here = here or os.path.dirname(os.path.abspath(__file__))
    for cand in (os.path.join(here, "wb_oracle"),
                 os.path.join(here, os.pardir, "wb_oracle"),
                 here):
        if os.path.isfile(os.path.join(cand, "main.js")):
            return os.path.abspath(cand)
    return None


def parse_output(text):
    """解析 oracle stdout -> (http_status, body_dict)，定位不到状态返回 None。

    不假定首行即状态：客户端偶尔会往 stdout 打噪音，按 `HTTP <数字>` 定位，
    该行之后全部内容作为 body。
    """
    lines = text.splitlines()
    for i, line in enumerate(lines):
        parts = line.split()
        if len(parts) == 2 and parts[0] == "HTTP" and parts[1].isdigit():
            rest = "\n".join(lines[i + 1:]).strip()
            try:
                return int(parts[1]), (json.loads(rest) if rest else {})
            except ValueError:
                return int(parts[1]), {"msg": rest}
    return None


def request(method, path, body=None, here=None, timeout=60):
    """经 wb_oracle 发起一次已鉴权请求，返回 (http_status, json_body)。

    here 传调用脚本所在目录，用于相对定位 wb_oracle。
    失败抛 OracleError / OracleOutputError，由调用方映射退出码。
    """
    exe = find_exe()
    if not exe:
        raise OracleError("未找到 WorkBuddy 客户端（%s 下无 versions/<x>/WorkBuddy-app.exe "
                          "也无 WorkBuddy.exe）" % os.path.join(
                              os.environ.get("LOCALAPPDATA", "~/AppData/Local"),
                              "Programs", "WorkBuddy"))
    oracle_dir = find_dir(here)
    if not oracle_dir:
        raise OracleError("未找到 wb_oracle 目录（可用 WB_ORACLE_DIR 指定）")
    args = [exe, os.path.join(oracle_dir, "main.js"), "request", method, path]
    if body is not None:
        args.append(json.dumps(body))
    env = os.environ.copy()
    env["ELECTRON_RUN_AS_NODE"] = "1"
    try:
        # 显式 utf-8 + replace：中文 Windows 的 locale 是 GBK，裸 text=True 会在
        # oracle 输出含非 ASCII 时抛 UnicodeDecodeError（12-03 事故形态）
        proc = subprocess.run(args, capture_output=True, text=True,
                              encoding="utf-8", errors="replace",
                              timeout=timeout, env=env)
    except (OSError, subprocess.SubprocessError) as e:
        raise OracleError("调用 oracle 失败: {}".format(e))
    if proc.returncode != 0:
        raise OracleError((proc.stderr or "").strip()
                          or "登录态不可用，请重新登录 WorkBuddy 客户端")
    parsed = parse_output(proc.stdout)
    if not parsed:
        raise OracleOutputError("oracle 输出异常: {}".format(proc.stdout[:200]))
    return parsed
