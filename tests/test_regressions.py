#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""调度层回归测试（此前零覆盖的那 239 行 + 部署器）。

    python -m unittest discover -s tests -v

覆盖本轮两项修复：
- 修复 4：install-tasks.ps1 注册的计划任务必须执行运行时副本，不是仓库 clone
- 修复 5：oracle 层任何错误都不能把领奖任务留在已经触发过的过去时间

全部离线：set_claim_time 换成记录器，不会真的调用 PowerShell 改计划任务；
install-tasks 只做源码级契约断言，Linux CI 也跑得通。
"""

import importlib.util
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load(rel, name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, rel))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


AUTH = _load(os.path.join("oracle", "scripts", "wb_oracle", "wb_oracle_client.py"),
             name="wb_oracle_client_shared")
TRAVEL_AUTO = _load(os.path.join("deploy-win", "travel_auto.py"), name="wb_travel_auto_regression")


class _FakeTravel:
    """假 travel 模块：只提供 call() 与共享层错误类型。"""

    OracleError = AUTH.OracleError

    def __init__(self, exc=None, resp=None):
        self.exc = exc
        self.resp = resp or {}

    def call(self, method, path, body=None):
        if self.exc:
            raise self.exc
        return 200, self.resp


class TestInstallTasksRunnerPath(unittest.TestCase):
    """修复 4：注册的 -File 必须指向 $RuntimeRoot\\runner\\wb-task.ps1。

    历史实现把 -File 指向仓库 clone 里的执行器，而第 38 行又把执行器复制到运行时
    —— 副本成了死文件，clone 一移动/删除（换机迁移、临时目录 clone）任务就静默
    不跑，且 wb-task 根本没启动，logs 下零记录。
    """

    def setUp(self):
        with open(os.path.join(ROOT, "deploy-win", "install-tasks.ps1"),
                  encoding="utf-8-sig") as f:
            self.src = f.read()

    def test_runtime_copy_is_used(self):
        self.assertIn("$RunnerDst = Join-Path $RuntimeRoot 'runner\\wb-task.ps1'", self.src)
        self.assertIn('-File `"$RunnerDst`"', self.src)

    def test_registration_never_points_at_repo_clone(self):
        self.assertNotIn('-File `"$Runner`"', self.src)


class TestInstallTasksSyncsSharedLayer(unittest.TestCase):
    """部署器必须同步 oracle 共享层，否则「新业务脚本 + 旧共享层」在运行时抛 AttributeError。

    历史实现只同步 runner/travel_auto/travel/checkin 四项，漏了 wb_oracle 目录。
    checkin 与 travel 都依赖共享层符号（exit_code_for、OracleTransportError），
    这类错配不会在部署时暴露，只在计划任务真正跑起来的那一次炸，且当天积分静默丢失。
    """

    def setUp(self):
        with open(os.path.join(ROOT, "deploy-win", "install-tasks.ps1"),
                  encoding="utf-8-sig") as f:
            self.src = f.read()

    def test_oracle_files_are_in_sync_jobs(self):
        for name in ("wb_oracle_client.py", "main.js", "package.json"):
            with self.subTest(file=name):
                self.assertIn("'{0}')".format(name), self.src,
                              "oracle/{0} 未纳入同步清单".format(name))

    def test_oracle_sync_targets_runtime_root(self):
        self.assertIn("$OracleDst = Join-Path $RuntimeRoot 'wb_oracle'", self.src)

    def test_stale_bytecode_is_cleared(self):
        self.assertIn("__pycache__", self.src)


class TestClaimReschedulesOnOracleError(unittest.TestCase):
    """修复 5：领奖任务触发后遇 oracle 错误，必须重排，不能静默停在过去时间。"""

    def setUp(self):
        self._saved = (TRAVEL_AUTO.load_travel, TRAVEL_AUTO.set_claim_time)
        self.scheduled = []
        TRAVEL_AUTO.set_claim_time = lambda ts=None: (self.scheduled.append(ts), True)[1]

    def tearDown(self):
        TRAVEL_AUTO.load_travel, TRAVEL_AUTO.set_claim_time = self._saved

    def _run(self, action, exc):
        TRAVEL_AUTO.load_travel = lambda: _FakeTravel(exc=exc)
        saved_argv = sys.argv
        sys.argv = ["travel_auto.py", action]
        try:
            return TRAVEL_AUTO.main()
        finally:
            sys.argv = saved_argv

    def test_login_error_reschedules(self):
        code = self._run("claim", AUTH.OracleError("登录态不可用，请重新登录 WorkBuddy 客户端"))
        self.assertEqual(code, 2)
        self.assertEqual(len(self.scheduled), 1)
        self.assertIsNotNone(self.scheduled[0])      # 挪到 30 分钟后，不是推 2030 占位

    def test_layout_error_also_reschedules(self):
        """客户端升级换布局时报的是 LayoutError，同样不能让任务悬停。"""
        code = self._run("claim", AUTH.OracleLayoutError("客户端运行时未落地"))
        self.assertEqual(code, 2)
        self.assertEqual(len(self.scheduled), 1)
        self.assertIsNotNone(self.scheduled[0])

    def test_transport_error_also_reschedules(self):
        code = self._run("claim", AUTH.OracleTransportError("探测超时"))
        self.assertEqual(code, 2)
        self.assertEqual(len(self.scheduled), 1)

    def test_depart_returns_retryable_failure(self):
        """派出侧失败交给 wb-task 重试（返回 1），且不该去动领奖任务。"""
        code = self._run("depart", AUTH.OracleTransportError("探测超时"))
        self.assertEqual(code, 1)
        self.assertEqual(self.scheduled, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
