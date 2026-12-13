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
    OracleError          环境/登录态不可用，调用方一般映射为退出码 2（提示重登）
    OracleOutputError    （子类）进程跑通但 stdout 无 `HTTP <status>` 行
    OracleTransportError （子类）子进程起不来/超时，或 oracle 侧 fetch 抛错
                         —— 瞬态、可重试，与登录态无关，调用方不要提示重登
    OracleLayoutError    （子类）客户端运行时定位/探测失败 —— 与登录态无关

退出码口径由本模块的 exit_code_for() 单点决定（checkin / travel / travel_auto 共用），
不要在各 CLI 里各自硬编码。
"""

import json
import os
import subprocess
import sys


class OracleError(RuntimeError):
    """环境 / 登录态层错误。"""


class OracleOutputError(OracleError):
    """oracle 进程正常结束但输出不符合 `HTTP <status>` 契约。"""


class OracleTransportError(OracleError):
    """传输层失败：子进程起不来/超时，或 oracle 侧 fetch 抛错（退出码 4）。

    瞬态错误，重试有意义；把它当「登录态失效」会让调用方既不去重试、
    又误导用户去重新登录。
    """


# CLI 退出码口径（checkin / travel / travel_auto 共用，别再各自硬编码）：
#   0 = 成功/无事可做
#   1 = 业务失败或环境类错误（布局/传输/契约）—— 重登无用，重跑可能自愈，
#       调度层照常重试
#   2 = 登录态缺失/失效 —— 提示重登，重试无意义
EXIT_LOGIN = 2
EXIT_ENV = 1

# oracle 进程传输层失败的退出码，与 main.js 的 EXIT_NET 对齐
EXIT_TRANSPORT = 4


def exit_code_for(exc):
    """异常 -> CLI 退出码（跨模块单点口径）。

    环境/布局/传输/契约错误返回 1，让调度层照常重试；只有真正的登录态
    错误才返回 2（提示重登）。历史实现一律返回 2，导致客户端升级换布局时
    提示「请重新登录」，而调度层判定 2 不重试 —— 当天任务直接放弃。
    """
    if isinstance(exc, (OracleLayoutError, OracleTransportError, OracleOutputError)):
        return EXIT_ENV
    return EXIT_LOGIN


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


_PROBE_MARK = "WB_ORACLE_NODE_OK"
_PROBE_TIMEOUT = 2          # 真身起进程 <1s；2s 还没出标记即判失败，不空等
_exe_cache = {}


class OracleLayoutError(OracleError):
    """客户端运行时定位/探测失败 —— 与登录态无关，调用方不要提示重登。"""


def _probe_exe(exe):
    """能力探测：让候选 exe 以 node 模式跑一段内联 JS，能打出标记才是真身。

    返回 (ok, reason)：失败时给出一句可诊断原因，绝不让调用方干等超时。
    不读 main.js、不碰登录态、不依赖目录名/版本号。
    """
    env = os.environ.copy()
    env["ELECTRON_RUN_AS_NODE"] = "1"
    try:
        proc = subprocess.run(
            [exe, "-e", "process.stdout.write('%s')" % _PROBE_MARK],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=_PROBE_TIMEOUT, env=env)
    except subprocess.TimeoutExpired:
        return False, "探测超时 %ss" % _PROBE_TIMEOUT
    except OSError as e:
        return False, "无法启动 (%s)" % e
    if proc.returncode != 0:
        return False, "退出码 %d" % proc.returncode
    if _PROBE_MARK not in (proc.stdout or ""):
        return False, "无探针标记"
    return True, ""


def _has_runtime(exe):
    """候选旁边是否落地了真实运行时资源（resources/app.asar.unpacked）。

    这一步必须在探测前做：启动器（根 WorkBuddy.exe）、升级 stub、
    `.gc-deleting` 临时目录都没有这份资源，跑它们不会安静失败，而是弹
    「WorkBuddy 无法启动」的 GUI 错误框 —— 之前能力探测把所有候选挨个
    跑了一遍，正是弹窗来源。老布局（5.11 扁平）的根真身自带 unpacked，
    不受影响；macOS 的 Resources 在 .app/Contents/Resources，布局不同，
    不套此判据。
    """
    if sys.platform == "darwin":
        return True
    return os.path.isdir(os.path.join(
        os.path.dirname(exe), "resources", "app.asar.unpacked"))


def _exe_candidates(base):
    """枚举有完整运行时资源的真身候选，启动器/stub 在这里就被排除。

    能力探测负责验真，结构判据负责不碰会弹窗的东西 —— 两道关卡，缺一不可。
    """
    out = []
    ver_dir = os.path.join(base, "versions")
    try:
        names = os.listdir(ver_dir)
    except OSError:
        names = []
    # 大版本优先只为少探几次；判定权完全在探测，顺序不影响正确性。
    def vkey(n):
        return tuple(int(x) for x in n.split(".") if x.isdigit())
    for name in sorted(names, key=vkey, reverse=True):
        for b in _bin_names():
            cand = os.path.join(ver_dir, name, b)
            if os.path.isfile(cand) and _has_runtime(cand):
                out.append(cand)
    for b in _bin_names():
        legacy = os.path.join(base, b)
        if os.path.isfile(legacy) and _has_runtime(legacy):
            out.append(legacy)
    return out


def find_exe(base=None):
    """返回能当 Node 解释器用的 Electron 真身，找不到返回 None。

    判据是能力探测而非路径猜测：逐个候选跑内联 JS，能输出标记的才是真身。
    5.11→5.12→5.13 的布局变迁、升级期的 stub / gc-deleting 垃圾目录都不需要
    再改代码。环境变量 WB_ORACLE_EXE 可显式钉死（跳过探测，排障用）。
    进程内按候选清单缓存：同一进程重复调用零开销；客户端升级导致候选变化时
    缓存 key 随之变化，自动失效。
    """
    pinned = os.environ.get("WB_ORACLE_EXE")
    if pinned:
        if os.path.isfile(pinned):
            return pinned
        raise OracleLayoutError("WB_ORACLE_EXE 指向的文件不存在: %s" % pinned)
    base = base or _default_base()
    cands = _exe_candidates(base)
    key = (base, tuple(cands))
    if key in _exe_cache:
        return _exe_cache[key]
    if not cands:
        raise OracleLayoutError(
            "客户端运行时未落地: %s 下无带完整资源的可执行候选" % base)
    failures = []
    for cand in cands:
        ok, reason = _probe_exe(cand)
        if ok:
            _exe_cache[key] = cand
            return cand
        failures.append("%s (%s)" % (cand, reason))
    # 全部候选失败：立即抛错并列出逐个原因，不返回 None 让调用方等到后续超时。
    raise OracleLayoutError(
        "Electron 真身探测失败，%d 个候选均不可用:\n  %s"
        % (len(failures), "\n  ".join(failures)))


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
        # 起不来/超时都属瞬态，单独归类，调用方据此决定重试而不是提示重登
        raise OracleTransportError("调用 oracle 失败: {}".format(e))
    if proc.returncode == EXIT_TRANSPORT:
        raise OracleTransportError((proc.stderr or "").strip()
                                   or "oracle 网络请求失败（可重试）")
    if proc.returncode != 0:
        raise OracleError((proc.stderr or "").strip()
                          or "登录态不可用，请重新登录 WorkBuddy 客户端")
    parsed = parse_output(proc.stdout)
    if not parsed:
        raise OracleOutputError("oracle 输出异常: {}".format(proc.stdout[:200]))
    return parsed
