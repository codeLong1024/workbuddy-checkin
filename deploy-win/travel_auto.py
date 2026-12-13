#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""派猫旅行「派一次、到点领、失败自己往后挪」的执行体（供计划任务调用）。

和上一版的区别：领奖不再靠每 10 分钟轮询，而是在派出成功后拿到 arrive_at，
直接把 WorkBuddyTravelClaim 这条计划任务的触发时间改到 arrive_at + 10 分钟。
领奖没成（未到达 / 接口报错）就再往后挪 10 分钟，成功则把触发时间推到远期占位。
这样"动态"仍然存在，但由脚本算时间，不再需要 LLM 在运行时回写任务。

用法:
    python travel_auto.py depart   今日未派则派出，并定时领奖
    python travel_auto.py claim    到点领奖，按结果重排下一次

退出码沿用 travel.py 约定:
    0  本次动作完成 / 无需动作
    1  业务失败或环境错误（派出侧，交给 wb-task 重试）
    2  登录态/鉴权通道不可用（领奖侧已自动把下次触发时间往后挪，重登后可补领）
"""

import importlib.util
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
TRAVEL_PY = os.path.join(HERE, "travel.py")

CLAIM_TASK = "WorkBuddyTravelClaim"
CLAIM_DELAY = 10 * 60          # arrive_at + 10 分钟
RETRY_DELAY = 10 * 60          # 领奖没成，往后挪 10 分钟再试
LOGIN_RETRY_DELAY = 30 * 60    # 登录态失效，往后挪 30 分钟（当天重登即可自动补领）
GIVE_UP_AFTER = 12 * 3600      # 超过到达时间 12 小时还领不到就放弃（次日 depart 会重排）
FAR_FUTURE = "2030-01-01T00:00:00"   # 今日已领完 / 尚未派出时的占位时间


class LoginError(RuntimeError):
    """登录态失效。必须显式抛出而不是 sys.exit，否则领奖任务不会重排（停在过去时间里）。"""


def ensure_utf8_console():
    """同 checkin.py：Windows 控制台默认 GBK，中文输出重定向时会抛 UnicodeEncodeError。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


def load_travel():
    """按文件路径加载 travel.py，复用它的 call()/oracle 定位，不复制接口逻辑。"""
    spec = importlib.util.spec_from_file_location("wb_travel", TRAVEL_PY)
    if spec is None or spec.loader is None:
        raise ImportError("无法加载 {}".format(TRAVEL_PY))
    mod = importlib.util.module_from_spec(spec)
    prev = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.dont_write_bytecode = prev
    return mod


def set_claim_time(target_epoch=None):
    """改 WorkBuddyTravelClaim 的触发时间；None = 推到远期占位（表示今日无事）。"""
    at = FAR_FUTURE if target_epoch is None else time.strftime(
        "%Y-%m-%dT%H:%M:%S", time.localtime(target_epoch))
    script = (
        "Set-ScheduledTask -TaskName '{name}' "
        "-Trigger (New-ScheduledTaskTrigger -Once -At '{at}') -ErrorAction Stop"
    ).format(name=CLAIM_TASK, at=at)
    try:
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive",
             "-ExecutionPolicy", "Bypass", "-Command", script],
            capture_output=True, text=True, timeout=90,
            encoding="utf-8", errors="replace")
    except (OSError, subprocess.SubprocessError) as exc:
        print("[warn] 调整领奖任务时间失败: {}".format(exc))
        return False
    if proc.returncode != 0:
        print("[warn] 调整领奖任务时间失败: {}".format((proc.stderr or "").strip()[:200]))
        return False
    if target_epoch:
        print("领奖任务已定时: {}".format(time.strftime("%H:%M", time.localtime(target_epoch))))
    return True


def status_of(travel):
    code, resp = travel.call("GET", "/activity/growth/buddy/travel/status")
    if code == 401:
        raise LoginError("登录态失效（401），请重新登录 WorkBuddy 客户端")
    return resp.get("data") or {}


def reschedule_login_retry(arrive=0):
    """登录态失效时把领奖时间往后挪 30 分钟：当天重登就能自动补领，超时则收手。"""
    if arrive and time.time() > arrive + GIVE_UP_AFTER:
        set_claim_time(None)
        return
    set_claim_time(time.time() + LOGIN_RETRY_DELAY)
    print("已把领奖时间挪到 {}，重登后可自动补领".format(
        time.strftime("%H:%M", time.localtime(time.time() + LOGIN_RETRY_DELAY))))


def cmd_depart(travel):
    d = status_of(travel)
    state = d.get("state")
    arrive = int(d.get("arrive_at") or 0)
    limit = bool(d.get("daily_limit_reached"))

    if state == "traveling":
        # 已在外：不动接口，只把领奖时间校准到这次航班的到达时间（自愈用）
        if arrive:
            return 0 if set_claim_time(arrive + CLAIM_DELAY) else 1
        print("旅行中，无需派出")
        return 0
    if state == "arrived":
        # 上次漏领（如机器关机错过了 claim）：先补领这一程，再落到下面派新一程
        r = cmd_claim(travel)
        if r != 0:
            print("[warn] 补领未成功(exit={})，仍尝试派出".format(r))
    if limit:
        print("今日派猫次数已用完，跳过")
        return 0

    # 交给 travel.py 自己挑地点（奖励上限最高），不复制选点逻辑
    proc = subprocess.run([sys.executable, TRAVEL_PY, "depart"],
                          capture_output=True, text=True, timeout=180,
                          encoding="utf-8", errors="replace")
    out = (proc.stdout or "").strip()
    if out:
        print(out)
    if proc.returncode != 0:
        err = (proc.stderr or "").strip()
        if err:
            print("[stderr] " + err)
        return proc.returncode

    # travel.py 成功后会打印 arrive_at_iso: YYYY-MM-DDTHH:MM，用它定时
    arrive = 0
    for line in out.splitlines():
        if line.startswith("arrive_at_iso:"):
            iso = line.split(":", 1)[1].strip()
            for fmt in ("%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S"):
                try:
                    arrive = int(time.mktime(time.strptime(iso, fmt)))
                    break
                except ValueError:
                    continue
    if not arrive:
        # 兜底：回查 status 拿权威到达时间
        arrive = int(status_of(travel).get("arrive_at") or 0)
    if arrive:
        # 定时失败必须让 depart 失败（wb-task 会记日志并重试），否则 claim 停在
        # 2030 占位，当天这趟旅行没人领奖——最阴性的部分失败
        return 0 if set_claim_time(arrive + CLAIM_DELAY) else 1
    print("[warn] 派出成功但拿不到到达时间，领奖任务未定时")
    return 1


def cmd_claim(travel):
    d = status_of(travel)
    state = d.get("state")
    arrive = int(d.get("arrive_at") or 0)
    now = int(d.get("server_now") or time.time())
    limit = bool(d.get("daily_limit_reached"))

    if state == "traveling" and now < arrive:
        set_claim_time(max(arrive + CLAIM_DELAY, now + 60))
        print("未到达（预计 {}），已把领奖时间挪到到达后".format(
            time.strftime("%H:%M", time.localtime(arrive)) if arrive else "-"))
        return 0

    if not arrive and not limit:
        set_claim_time(None)
        print("未到达（本日无航班），领奖任务推到远期占位")
        return 0

    code, resp = travel.call("POST", "/activity/growth/buddy/travel/claim", {})
    rd = resp.get("data") or {}
    if code == 401:
        reschedule_login_retry(arrive)
        print("登录态失效（401），请重新登录 WorkBuddy 客户端")
        return 2
    if resp.get("code") == 0:
        set_claim_time(None)
        # 信件内容（rd["letter"]）只是展示文案，日志只需留下"成功 + 多少积分"
        print("领奖成功 +{} 积分".format(rd.get("reward_credit", rd.get("credit", 0))))
        return 0

    # 403 no unclaimed travel = 当前无可领（已领完/未派出），不是故障：
    # 推到远期占位等次日 depart 重排。若不特判，放弃条件依赖 arrive，而 idle
    # 状态 arrive=0 恒假，任务会每 10 分钟空转 403 直到次日。
    if code == 403:
        set_claim_time(None)
        print("无可领: {}".format(resp.get("msg")))
        return 0

    # 没领到：能重试就往后挪 10 分钟，超过时限就收手（次日 depart 会重排）
    msg = "领奖未成功: code={} msg={}".format(resp.get("code"), resp.get("msg"))
    if arrive and time.time() > arrive + GIVE_UP_AFTER:
        set_claim_time(None)
        print(msg + "（已超 12 小时，放弃本轮）")
        return 1
    set_claim_time(time.time() + RETRY_DELAY)
    print(msg)
    return 1


def main():
    ensure_utf8_console()
    action = sys.argv[1] if len(sys.argv) > 1 else "depart"
    if action not in ("depart", "claim"):
        print(__doc__)
        return 1
    try:
        travel = load_travel()
    except Exception as exc:
        print("加载 travel.py 失败: {}: {}".format(type(exc).__name__, exc))
        return 1
    try:
        return cmd_depart(travel) if action == "depart" else cmd_claim(travel)
    except LoginError as exc:
        print(exc)
        # 只有领奖任务会因此"停在过去时间"再也不会跑，必须显式重排
        if action == "claim":
            reschedule_login_retry()
        return 2
    except travel.OracleError as exc:
        # oracle 层的布局/传输/契约/凭证错误。领奖任务此刻已经触发过一次，
        # 不复位触发时间就永远不再运行 —— 这正是本模块第 38 行注释要防的事，
        # 但它曾被 SystemExit 分支静默吞掉（travel.py 的 call() 里 sys.exit）。
        print("鉴权通道不可用: {}".format(exc))
        if action == "claim":
            reschedule_login_retry()
            return 2
        return 1          # 派出失败交给 wb-task 重试
    except SystemExit as exc:
        return int(exc.code or 0)
    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
        print("执行失败: {}".format(exc))
        return 1


if __name__ == "__main__":
    sys.exit(main())
