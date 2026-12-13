#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""WorkBuddy「Buddy 加油站」每日积分自动签到（单文件，纯标准库）。

不依赖界面自动化，不存储任何凭证。

用法:
    python checkin.py            执行签到（幂等，今日已签则跳过）
    python checkin.py --dry-run  只查询签到状态，不执行签到
    python checkin.py --force    忽略"今日已签"强制调接口（依赖服务端幂等）

退出码:
    0  签到成功 / 今日已签
    1  业务失败或环境类错误（接口错误、重试耗尽、客户端布局/传输/契约异常）
    2  登录态失效或缺失，需重新登录 WorkBuddy 客户端

幂等: 业务码 10001，或（无业务码时）HTTP 非 2xx 且 msg 含「已签」类文案，
      才判定为「今日已签」（退出码 0）。空 msg / 网关 HTML 400 一律按失败上报。

登录态: 客户端 2026-09 起把 accessToken 改为 at-rest 信封存储，本脚本不再读 token，
请求统一交给 wb_oracle/（借 WorkBuddy 客户端进程运行）在进程内取出并代发。
oracle 定位顺序：环境变量 WB_ORACLE_DIR > 脚本同级 > 上一级（~/.workbuddy/scripts/wb_oracle）。
"""

import argparse
import os
import sys
import time

# 基址为 copilot.tencent.com（oracle 默认值）；/v2 为客户端实际调用路径（实测确认）
STATUS_PATH = "/v2/billing/meter/checkin-activity-status"
CHECKIN_PATH = "/v2/billing/meter/daily-checkin"
RETRIES = 2              # 网络/5xx 最多额外重试次数
RETRY_DELAYS = (5, 10)   # 重试间隔（秒）

HERE = os.path.dirname(os.path.abspath(__file__))

# 鉴权底层共享模块（wb_oracle/wb_oracle_client.py）：客户端定位 / oracle 代发 /
# 输出契约解析统一在彼处维护，客户端布局再变只改一处（与 travel.py 共用）。
_SHARE = os.environ.get("WB_ORACLE_DIR") or os.path.join(HERE, os.pardir, "wb_oracle")
if _SHARE not in sys.path:
    sys.path.insert(0, os.path.abspath(_SHARE))
try:
    import wb_oracle_client as _auth
except ImportError:      # 共享层缺失：调用时报明确指引，按退出码 2 处理
    _auth = None


class _StubOracleError(RuntimeError):
    """_auth 缺失时的占位异常类型，保证 import 期不炸。"""


# 复用共享层的错误类型（缺共享层时用占位类型）；退出码由 _exit_for 统一映射：
# 登录态 -> 2（重登），布局/传输/契约 -> 1（重跑可能自愈）
OracleError = _auth.OracleError if _auth else _StubOracleError


def _exit_for(exc):
    """异常 -> 退出码。

    2 只留给真正的登录态问题；布局/传输/契约错误走 1（重登无用，重跑可能
    自愈，调度层也会照常重试）。缺共享层同样按环境错误处理。
    """
    return _auth.exit_code_for(exc) if _auth else 1


def _retryable(exc):
    """可重试 = 传输层瞬态错误（子进程起不来/超时）。登录态/布局/契约重试无意义。"""
    return bool(_auth) and isinstance(exc, _auth.OracleTransportError)


def ensure_utf8_console():
    """把标准输出切到 UTF-8。

    Windows 控制台默认 GBK，本脚本输出含中文，重定向/管道下可能直接抛
    UnicodeEncodeError（表现为退出码 1 的假失败）。切不了就静默沿用（如
    已被替换成非 TextIOWrapper 的流）。
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


# 「今日已签」的文案线索：只在服务端没给业务码时才作为兜底判据。
# 「参数错误」「400 Bad Request」这类网关/校验文案不含这些词，因此不会被误判。
IDEMPOTENT_HINTS = ("已签", "already check", "already sign", "duplicate", "repeat")


def _msg_says_idempotent(msg):
    low = (msg or "").lower()
    return any(h in low for h in IDEMPOTENT_HINTS)


def already_checked(code, body):
    """判定响应是否属于「今日已签」这一幂等结果（不算失败）。

    - 业务码 10001：服务端标准重复签到码（唯一带业务码的幂等判据）
    - 无业务码时看 msg 文案：HTTP 非 2xx 且含「已签」类线索才算幂等
    - 2xx 不参与 msg 兜底，避免把正常报文误吞成幂等

    收紧点：以前「HTTP 400 且无业务码」无条件算幂等。网关回的 HTML 400 经
    parse_output 兜底成 {"msg": "<html>…"}，正好命中该分支 → 判成已签、退出码 0；
    而 wb-task 的静默日志又含「今日已签」——当天积分丢了却零告警。
    """
    if body.get("code") == 10001:
        return True
    if body.get("code") is not None:
        return False
    if not _msg_says_idempotent(body.get("msg")):
        return False
    return code != 200


def api(path):
    """经共享鉴权底层发起一次已鉴权 POST（body {}），返回 (http_code, json_body)。"""
    if _auth is None:
        raise OracleError("未找到 wb_oracle 目录（先安装 oracle 模块，或用 WB_ORACLE_DIR 指定）")
    return _auth.request("POST", path, {}, here=HERE)


def call(path):
    """带重试调用：只对传输层瞬态错误和 5xx 重试，其余立即上抛。

    历史实现里 `except OracleError: raise` 排在 `except RuntimeError` 之前，
    而 oracle 层的超时/网络失败全是 OracleError —— 那段「网络异常重试」从未
    执行过，文档承诺的重试是空头支票。
    """
    last = None
    for i in range(RETRIES + 1):
        try:
            code, body = api(path)
            if code >= 500 and i < RETRIES:
                last = "HTTP {}".format(code)
                time.sleep(RETRY_DELAYS[i])
                continue
            return code, body
        except OracleError as e:
            if not _retryable(e) or i >= RETRIES:
                raise
            last = str(e)
            time.sleep(RETRY_DELAYS[i])
    raise RuntimeError(last or "请求失败")


def main():
    ensure_utf8_console()
    parser = argparse.ArgumentParser(description="WorkBuddy 每日签到")
    parser.add_argument("--dry-run", action="store_true", help="只查询状态")
    parser.add_argument("--force", action="store_true",
                        help="今日已签也强制调签到接口")
    args = parser.parse_args()

    try:
        code, body = call(STATUS_PATH)
    except OracleError as e:
        print("查询签到状态失败: {}".format(e))
        sys.exit(_exit_for(e))
    except RuntimeError as e:      # 兜底：非 oracle 层的意外（如重试耗尽）
        print("查询签到状态失败: {}".format(e))
        sys.exit(1)
    if code == 401:
        print("登录态失效（401），请重新登录 WorkBuddy 客户端")
        sys.exit(2)
    data = body.get("data") or {}
    active = data.get("active", False)
    checked = data.get("today_checked_in", False)
    print("活动: {} | 今日已签: {} | 连续 {} 天 | 总积分 {}".format(
        "进行中" if active else "未激活",
        "是" if checked else "否",
        data.get("streak_days", 0), data.get("total_credits", 0)))

    if args.dry_run:
        return

    if checked and not args.force:
        print("今日已签到，无需重复")
        return

    try:
        code, body = call(CHECKIN_PATH)
    except OracleError as e:
        print("签到失败: {}".format(e))
        sys.exit(_exit_for(e))
    except RuntimeError as e:
        print("签到失败: {}".format(e))
        sys.exit(1)
    if code == 401:
        print("登录态失效（401），请重新登录 WorkBuddy 客户端")
        sys.exit(2)

    biz_code = body.get("code")
    msg = body.get("msg") or ""
    if biz_code == 0:
        d = body.get("data") or {}
        # 本地累加，省去签到后二次状态查询：
        # 总积分 = 签到前 total_credits + 本次 credit；连续天数取签到报文 streak_days（服务端权威值）。
        # 注：is_streak_day=true（连续奖励日）时服务端可能另有加成，具体以状态接口为准。
        total_after = data.get("total_credits", 0) + d.get("credit", 0)
        print("签到成功 本次 +{} 积分 | 连续 {} 天 | 总积分 {}".format(
            d.get("credit", 0), d.get("streak_days", 0), total_after))
        return
    if already_checked(code, body):
        print("今日已签到（接口确认），无需重复")
        return
    print("签到失败: HTTP {} code={} msg={}".format(code, biz_code, msg))
    sys.exit(1)


if __name__ == "__main__":
    main()
