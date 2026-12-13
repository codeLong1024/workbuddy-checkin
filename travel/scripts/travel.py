#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""WorkBuddy 成长空间·派猫旅行工具（单文件，纯标准库）。

用法:
    python travel.py status      查旅行状态
    python travel.py depart      派出（自动选奖励上限最高的地点）
    python travel.py depart --watch   派出并轮询，到达后自动领奖（时长随机也通用）
    python travel.py watch       轮询现有旅行直到到达并领奖（已派出时用）
    python travel.py claim       立即领奖（仅到达后有效）
    python travel.py records     旅行记录

接口（基址 copilot.tencent.com）:
    GET  /activity/growth/buddy/travel/config    地点配置
    GET  /activity/growth/buddy/travel/status    旅行状态
    POST /activity/growth/buddy/travel/depart    派出 {location_id}
    POST /activity/growth/buddy/travel/claim     领奖 {}
    GET  /activity/growth/buddy/travel/records   记录 {page,page_size}

规则: 每日可派 1 次（自然日重置），旅行 1-4 小时，奖励 5-10 积分。

登录态: 客户端 2026-09 起把 accessToken 改为 at-rest 信封存储，本脚本不再读 token，
请求统一交给 wb_oracle/（借 WorkBuddy 客户端进程运行）在进程内取出并代发。
客户端 5.11.3 起不再把传入目录当 app 执行，改为 ELECTRON_RUN_AS_NODE=1 直接跑 main.js。
oracle 定位顺序：环境变量 WB_ORACLE_DIR > 脚本同级 > 上一级（~/.workbuddy/scripts/wb_oracle）。
退出码: 0 成功 | 1 业务失败或环境错误（布局/传输/契约、缺 oracle 通道）|
        2 登录态缺失/失效（提示重登，重试无意义）
"""

import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))

# 鉴权底层共享模块（wb_oracle/wb_oracle_client.py）：客户端定位 / oracle 代发 /
# 输出契约解析统一在彼处维护，客户端布局再变只改一处。
_SHARE = os.environ.get("WB_ORACLE_DIR") or os.path.join(HERE, os.pardir, "wb_oracle")
if _SHARE not in sys.path:
    sys.path.insert(0, os.path.abspath(_SHARE))
try:
    import wb_oracle_client as _auth
except ImportError:      # 共享层缺失：不 crash，调用时按环境错误（退出码 1）报明确指引
    _auth = None


class _StubOracleError(RuntimeError):
    """_auth 缺失时的占位异常类型，保证 import 期不炸。"""


# 共享层错误类型；缺共享层时用占位类型（调用时按环境错误处理）
OracleError = _auth.OracleError if _auth else _StubOracleError


def _exit_for(exc):
    """异常 -> 退出码：2 = 登录态缺失/失效；1 = 布局/传输/契约等环境错误。

    环境错误提示重登毫无用处，且调度层对 2 不重试 —— 归到 1 才能自愈。
    """
    return _auth.exit_code_for(exc) if _auth else 1


def ensure_utf8_console():
    """把标准输出切到 UTF-8。

    Windows 控制台默认 GBK，本脚本输出含中文，重定向/管道下可能直接抛
    UnicodeEncodeError（表现为退出码 1 的假失败）。切不了就静默沿用。
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


def call(method, path, body=None):
    """经共享鉴权底层发起已鉴权请求，返回 (http_status, json_body)。

    失败一律抛异常（OracleError 一族），不在库函数里 sys.exit ——
    travel_auto.py 用 importlib 复用本函数，sys.exit 会被它的 `except SystemExit`
    吞成普通返回码，从而绕过「领奖任务必须重排」的分支（任务停在过去时间就
    再也不会跑，这趟旅行无人领奖）。退出码统一由 main() 映射。
    """
    if _auth is None:
        raise OracleError("未找到 wb_oracle 目录（先安装 oracle 模块，或用 WB_ORACLE_DIR 指定）")
    return _auth.request(method, path, body, here=HERE)


def fmt_time(ts):
    import time
    return time.strftime("%H:%M", time.localtime(ts)) if ts else "-"


def iso_time(ts):
    """ISO 8601 分钟级时间，供 LLM 直接换算 scheduledAt 用。"""
    import time
    return time.strftime("%Y-%m-%dT%H:%M", time.localtime(ts)) if ts else ""


def run_watch(interval=120, timeout=6 * 3600):
    """轮询旅行状态直到到达，然后自动领奖。时长随机（1-4h）也通用。"""
    import time
    deadline = time.time() + timeout
    while True:
        code, resp = call("GET", "/activity/growth/buddy/travel/status")
        d = resp.get("data") or {}
        state = d.get("state")
        arrive = d.get("arrive_at") or 0
        now = d.get("server_now") or int(time.time())
        loc = (d.get("location") or {}).get("name", "-")
        if state == "traveling" and now < arrive:
            left = arrive - now
            print("[watch] 旅行中 {} | 还有 {:.1f}h 到达（{}）".format(
                loc, left / 3600, fmt_time(arrive)), flush=True)
            time.sleep(max(10, min(interval, left + 1)))
            continue
        # 到达 / 空闲 → 尝试领奖
        code, resp = call("POST", "/activity/growth/buddy/travel/claim", {})
        rd = resp.get("data") or {}
        if resp.get("code") == 0:
            print("✅ 领奖成功: +{} 积分".format(
                rd.get("reward_credit", rd.get("credit", 0))))
            if rd.get("letter"):
                print("信件: {}".format(rd["letter"]))
            return 0
        print("领奖未成功: code={} msg={}".format(resp.get("code"), resp.get("msg")))
        if time.time() > deadline:
            return 1
        time.sleep(interval)


def main():
    ensure_utf8_console()
    if len(sys.argv) < 2:
        print(__doc__)
        return 1
    try:
        return dispatch(sys.argv[1])
    except OracleError as exc:
        print(exc)
        return _exit_for(exc)


def dispatch(cmd):
    """按子命令执行并返回退出码；失败只抛异常，由 main() 统一映射。"""
    if cmd == "status":
        code, resp = call("GET", "/activity/growth/buddy/travel/status")
        d = resp.get("data") or {}
        loc = d.get("location") or {}
        print("状态: {} | 地点: {} | 旅行时长: {}h | 奖励: {} 积分 | 今日上限: {}".format(
            d.get("state"), loc.get("name", "-"), d.get("duration_hours", 0),
            d.get("reward_credit", 0), "已达" if d.get("daily_limit_reached") else "未达"))
        if d.get("arrive_at"):
            if d["server_now"] >= d["arrive_at"]:
                print("预计到达: {}（已到达，可执行 claim 领奖）".format(fmt_time(d["arrive_at"])))
            else:
                left_h = (d["arrive_at"] - d["server_now"]) / 3600
                print("预计到达: {}（还有 {:.1f} 小时）".format(fmt_time(d["arrive_at"]), left_h))
            print("arrive_at_iso: {}".format(iso_time(d["arrive_at"])))
        if d.get("letter"):
            print("信件: {}".format(d["letter"]))
        return 0

    if cmd == "depart":
        code, cfg = call("GET", "/activity/growth/buddy/travel/config")
        locs = (cfg.get("data") or {}).get("locations") or []
        if not locs:
            print("获取地点失败")
            return 1
        best = max(locs, key=lambda l: (l["reward_credit_max"], -l["sort"]))
        code, resp = call("POST", "/activity/growth/buddy/travel/depart",
                          {"location_id": best["id"]})
        d = resp.get("data") or {}
        if resp.get("code") != 0:
            print("派出失败: code={} msg={}".format(resp.get("code"), resp.get("msg")))
            # 幂等：今日已派则接管现有旅行（watch 到到达后自动领奖）
            if "--watch" in sys.argv:
                return run_watch()
            return 1
        # 实测坑：depart 成功响应缺 duration_hours/reward_credit（与 status 响应结构不同），
        # 直接 d.get(..., 0) 会落默认 0 → 简报曾出现"0h / 0积分"。缺字段时回查 status 补齐权威值。
        if d.get("arrive_at") is None or d.get("duration_hours") is None or d.get("reward_credit") is None:
            _, sresp = call("GET", "/activity/growth/buddy/travel/status")
            sd = sresp.get("data") or {}
            if d.get("arrive_at") is None:
                d["arrive_at"] = sd.get("arrive_at", 0)
            if d.get("duration_hours") is None:
                d["duration_hours"] = sd.get("duration_hours", 0)
            if d.get("reward_credit") is None:
                d["reward_credit"] = sd.get("reward_credit", 0)
        print("✅ 已派出: {}（{}）| {}h | 预计 {} 到达 | 奖励已锁定 {}".format(
            best["name"], best["code"], d.get("duration_hours", 0),
            fmt_time(d.get("arrive_at", 0)), d.get("reward_credit", 0)))
        if d.get("arrive_at"):
            print("arrive_at_iso: {}".format(iso_time(d["arrive_at"])))
        if "--watch" in sys.argv:
            return run_watch()
        return 0

    if cmd == "watch":
        return run_watch()

    if cmd == "claim":
        code, resp = call("POST", "/activity/growth/buddy/travel/claim", {})
        d = resp.get("data") or {}
        if resp.get("code") == 0:
            print("✅ 领奖成功: +{} 积分".format(d.get("reward_credit", d.get("credit", 0))))
            if d.get("letter"):
                print("信件: {}".format(d["letter"]))
        else:
            print("领奖未成功: code={} msg={}".format(resp.get("code"), resp.get("msg")))
            return 1
        return 0

    if cmd == "records":
        code, resp = call("GET", "/activity/growth/buddy/travel/records",
                          {"page": 1, "page_size": 10})
        print(json.dumps(resp, ensure_ascii=False, indent=1)[:2000])
        return 0

    print("未知命令: {}".format(cmd))
    return 1


if __name__ == "__main__":
    sys.exit(main())
