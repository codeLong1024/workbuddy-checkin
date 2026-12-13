#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""离线测试：oracle 输出解析契约 + 退出码语义 + 幂等判定 + 控制台编码 + 客户端定位。

    python -m unittest discover -s tests -v

不访问网络、不需要登录态。需要真实 WorkBuddy 客户端的端到端用例会自动跳过。
鉴权底层已收敛为 oracle/scripts/wb_oracle/wb_oracle_client.py（travel/checkin 共用），
契约用例直接测共享层。
"""

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ORACLE_DIR = os.path.join(ROOT, "oracle", "scripts", "wb_oracle")


def _load(rel, name=None):
    """按路径加载脚本（各模块都不在包内）。"""
    name = name or rel.replace("/", "_")[:-3]
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, rel))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


AUTH = _load(os.path.join("oracle", "scripts", "wb_oracle", "wb_oracle_client.py").replace(os.sep, "/"),
             name="wb_oracle_client")
TRAVEL = _load("travel/scripts/travel.py")
CHECKIN = _load("checkin/scripts/checkin.py")


class TestParseOracleOutput(unittest.TestCase):
    """stdout 契约：按 `HTTP <3位数字>` 定位，该行之后全部内容为 body。"""

    def test_clean(self):
        self.assertEqual(AUTH.parse_output('HTTP 200\n{"code":0}'),
                         (200, {"code": 0}))

    def test_leading_noise(self):
        """客户端可能往 stdout 打噪音（如 activation-log），首行不一定是状态。"""
        text = 'activation-log launch version=5.12.3\nHTTP 200\n{"code":0,"msg":"OK"}\n'
        self.assertEqual(AUTH.parse_output(text), (200, {"code": 0, "msg": "OK"}))

    def test_multiline_body(self):
        text = 'HTTP 200\n{\n "a": 1,\n "b": [1, 2]\n}\n'
        self.assertEqual(AUTH.parse_output(text), (200, {"a": 1, "b": [1, 2]}))

    def test_error_status_html_body(self):
        """401 时网关回 HTML：状态码必须保留，原文收进 msg。"""
        text = "HTTP 401\n<html><title>401 Authorization Required</title></html>\n"
        code, body = AUTH.parse_output(text)
        self.assertEqual(code, 401)
        self.assertIn("401", body["msg"])

    def test_empty_body(self):
        self.assertEqual(AUTH.parse_output("HTTP 204\n"), (204, {}))

    def test_status_line_without_body(self):
        self.assertEqual(AUTH.parse_output("HTTP 500"), (500, {}))

    def test_no_status_line(self):
        self.assertIsNone(AUTH.parse_output("boom\nnothing here"))

    def test_status_word_inside_body_not_confused(self):
        """body 里出现 "HTTP 200" 字样时，应以第一处可解析行为准。"""
        text = 'HTTP 200\n{"msg":"upstream said HTTP 500"}\n'
        self.assertEqual(AUTH.parse_output(text),
                         (200, {"msg": "upstream said HTTP 500"}))


class TestFindOracleDir(unittest.TestCase):
    """定位规则：WB_ORACLE_DIR > 脚本同级（单模块安装）> 上一级（共享安装）> here 自身。"""

    def setUp(self):
        self._saved = os.environ.pop("WB_ORACLE_DIR", None)

    def tearDown(self):
        if self._saved is not None:
            os.environ["WB_ORACLE_DIR"] = self._saved

    @staticmethod
    def _mk(root, rel):
        d = os.path.join(root, rel)
        os.makedirs(d, exist_ok=True)
        open(os.path.join(d, "main.js"), "w").close()
        return d

    def test_env_override_wins(self):
        with tempfile.TemporaryDirectory() as tmp:
            exp = self._mk(tmp, "wb_oracle")
            os.environ["WB_ORACLE_DIR"] = exp
            self.assertEqual(AUTH.find_dir(os.path.join(tmp, "elsewhere")),
                             os.path.abspath(exp))

    def test_env_override_invalid_returns_none(self):
        """指定了但目录里没有 main.js —— 明确失败，不静默回退到其它位置。"""
        with tempfile.TemporaryDirectory() as tmp:
            self._mk(tmp, "wb_oracle")
            os.environ["WB_ORACLE_DIR"] = os.path.join(tmp, "nope")
            self.assertIsNone(AUTH.find_dir(tmp))

    def test_same_level(self):
        with tempfile.TemporaryDirectory() as tmp:
            exp = self._mk(tmp, "wb_oracle")
            self.assertEqual(AUTH.find_dir(tmp), os.path.abspath(exp))

    def test_parent_level(self):
        with tempfile.TemporaryDirectory() as tmp:
            exp = self._mk(tmp, "wb_oracle")
            scripts = os.path.join(tmp, "checkin")
            os.makedirs(scripts, exist_ok=True)
            self.assertEqual(AUTH.find_dir(scripts), os.path.abspath(exp))

    def test_self_dir(self):
        """client 与 main.js 同目录（仓库内 oracle/scripts/wb_oracle 的情形）。"""
        with tempfile.TemporaryDirectory() as tmp:
            self._mk(tmp, "x")            # 保证 tmp 里有 main.js（_mk 会建子目录，忽略）
            open(os.path.join(tmp, "main.js"), "w").close()
            self.assertEqual(AUTH.find_dir(tmp), os.path.abspath(tmp))

    def test_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(AUTH.find_dir(tmp))

    def test_dir_without_main_js_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "wb_oracle"), exist_ok=True)
            self.assertIsNone(AUTH.find_dir(tmp))


class TestFindExe(unittest.TestCase):
    """真身定位：先按资源落地排除启动器/stub，再能力探测验真。

    5.13.1 升级期 stub / gc-deleting 目录也带同名 exe 且版本号相同，按名字猜
    会误选启动器并弹「WorkBuddy 无法启动」GUI 框。现在两道关卡：
      - _has_runtime(): 候选旁必须有 resources/app.asar.unpacked
      - _probe_exe():   能当 node 跑出探针标记的才是真身
    全部失败立即抛 OracleLayoutError，不空等超时。
    """

    def _mk_exe(self, *parts, runtime=True):
        p = os.path.join(self.tmp, *parts)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        open(p, "w").close()
        if runtime:
            os.makedirs(os.path.join(os.path.dirname(p), "resources", "app.asar.unpacked"),
                        exist_ok=True)
        return p

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.tmp = self._td.name
        # 用假 exe 做路径判据测试，能力探测一律 mock 成通过（测的是枚举/筛选逻辑）。
        self._orig_probe = AUTH._probe_exe
        AUTH._probe_exe = lambda exe: (True, "")
        AUTH._exe_cache.clear()

    def tearDown(self):
        AUTH._probe_exe = self._orig_probe
        AUTH._exe_cache.clear()
        self._td.cleanup()

    def test_versions_layout_picks_max(self):
        self._mk_exe("versions", "5.12.3", "WorkBuddy-app.exe")
        self._mk_exe("versions", "5.9.0", "WorkBuddy-app.exe")
        self._mk_exe("WorkBuddy.exe")
        got = AUTH.find_exe(self.tmp)
        self.assertEqual(got, os.path.join(self.tmp, "versions", "5.12.3", "WorkBuddy-app.exe"))

    def test_version_numeric_not_lexicographic(self):
        """5.9.0 版本号大于 5.12.3？不——按数值段比较：5.12.3 胜。防 lexicographic 误排。"""
        self._mk_exe("versions", "5.9.0", "WorkBuddy-app.exe")
        self._mk_exe("versions", "5.12.3", "WorkBuddy-app.exe")
        got = AUTH.find_exe(self.tmp)
        self.assertIn(os.path.join("5.12.3"), got)

    def test_fallback_legacy(self):
        self._mk_exe("WorkBuddy.exe")
        self.assertEqual(AUTH.find_exe(self.tmp),
                         os.path.join(self.tmp, "WorkBuddy.exe"))

    def test_stub_and_launcher_excluded(self):
        """stub / 根目录 launcher 没有 unpacked 资源，必须在枚举阶段就被排除。"""
        stub = self._mk_exe("versions", ".5.13.1.stub", "WorkBuddy.exe", runtime=False)
        launcher = self._mk_exe("WorkBuddy.exe", runtime=False)
        real = self._mk_exe("versions", "5.13.1", "WorkBuddy-app.exe")
        got = AUTH.find_exe(self.tmp)
        self.assertEqual(got, real)
        self.assertNotIn(stub, AUTH._exe_candidates(self.tmp))
        self.assertNotIn(launcher, AUTH._exe_candidates(self.tmp))

    def test_nothing_installed_raises_fast(self):
        """无候选立即抛错并列出原因，不返回 None 让调用方空等后续超时。"""
        with self.assertRaises(AUTH.OracleLayoutError) as ctx:
            AUTH.find_exe(os.path.join(self.tmp, "nope"))
        self.assertIn("未落地", str(ctx.exception))

    def test_probe_failure_raises_with_reasons(self):
        """候选存在但探测失败时，立即抛错并逐条列出失败原因。"""
        self._mk_exe("versions", "5.13.1", "WorkBuddy-app.exe")
        AUTH._probe_exe = lambda exe: (False, "退出码 2")
        with self.assertRaises(AUTH.OracleLayoutError) as ctx:
            AUTH.find_exe(self.tmp)
        self.assertIn("探测失败", str(ctx.exception))
        self.assertIn("退出码 2", str(ctx.exception))

    def test_missing_exe_raises_not_crash(self):
        """客户端不存在时 request() 抛 OracleError（调用方映射退出码 2）。"""
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(AUTH.OracleError):
                AUTH.request("GET", "/x", here=tmp)


class TestRequestEncoding(unittest.TestCase):
    """request() 必须显式 encoding="utf-8", errors="replace"：
    中文 Windows locale 是 GBK，裸 text=True 会在 oracle 输出含非 ASCII 时
    抛 UnicodeDecodeError（12-03 事故形态）。"""

    def test_subprocess_kwargs_and_passthrough(self):
        saved_env = os.environ.pop("WB_ORACLE_DIR", None)   # find_dir 对无效 env 明确失败，先清掉
        try:
            self._run_request()
        finally:
            if saved_env is not None:
                os.environ["WB_ORACLE_DIR"] = saved_env

    def _run_request(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "wb_oracle"), exist_ok=True)
            open(os.path.join(tmp, "wb_oracle", "main.js"), "w").close()
            orig_run, orig_exe = AUTH.subprocess.run, AUTH.find_exe
            captured = {}

            def fake_run(args, **kw):
                captured.update(kw)
                return subprocess.CompletedProcess(args, 0,
                                                   stdout="HTTP 200\n{}", stderr="")

            AUTH.subprocess.run = fake_run
            AUTH.find_exe = lambda base=None: "fake-exe"
            try:
                code, body = AUTH.request("GET", "/x", here=tmp)
            finally:
                AUTH.subprocess.run, AUTH.find_exe = orig_run, orig_exe
        self.assertEqual((code, body), (200, {}))
        self.assertEqual(captured.get("encoding"), "utf-8")
        self.assertEqual(captured.get("errors"), "replace")
        self.assertEqual(captured.get("env", {}).get("ELECTRON_RUN_AS_NODE"), "1")


class TestCliGuards(unittest.TestCase):
    """缺客户端/缺共享层属环境错误：退出码 1（可重试、不误导重登），
    且必须打印明确原因、不得抛 traceback。

    为什么不是 2：2 只表示登录态缺失/失效（提示重登、调度层不重试），
    把布局问题映射成 2 会让当天任务被直接放弃且排障方向被带偏。
    """

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.empty_localappdata = os.path.join(self._td.name, "no-client")

    def tearDown(self):
        self._td.cleanup()

    def _run(self, script, *args, oracle=None):
        env = dict(os.environ, LOCALAPPDATA=self.empty_localappdata)
        if oracle is None:
            env["WB_ORACLE_DIR"] = ORACLE_DIR   # 只测「缺客户端」，共享层就位
        else:
            env["WB_ORACLE_DIR"] = oracle       # 测「缺共享层」
        return subprocess.run([sys.executable, os.path.join(ROOT, script), *args],
                              capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, timeout=120)

    def test_travel_no_client(self):
        p = self._run("travel/scripts/travel.py", "status")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("客户端运行时未落地", p.stdout)
        self.assertNotIn("Traceback", p.stderr)

    def test_checkin_no_client(self):
        p = self._run("checkin/scripts/checkin.py", "--dry-run")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("客户端运行时未落地", p.stdout)
        self.assertNotIn("Traceback", p.stderr)

    def test_travel_no_shared_module(self):
        """WB_ORACLE_DIR 指向空目录（无 wb_oracle_client.py）→ 退出码 1 + 指引，不崩。"""
        with tempfile.TemporaryDirectory() as tmp:
            p = self._run("travel/scripts/travel.py", "status", oracle=tmp)
            self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
            self.assertIn("未找到 wb_oracle 目录", p.stdout)
            self.assertNotIn("Traceback", p.stderr)

    def test_checkin_no_shared_module(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = self._run("checkin/scripts/checkin.py", "--dry-run", oracle=tmp)
            self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
            self.assertNotIn("Traceback", p.stderr)

    def test_travel_unknown_command(self):
        env = dict(os.environ, WB_ORACLE_DIR=ORACLE_DIR)
        p = subprocess.run([sys.executable, os.path.join(ROOT, "travel/scripts/travel.py"), "bogus"],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, timeout=60)
        self.assertEqual(p.returncode, 1)
        self.assertIn("未知命令", p.stdout)

    def test_travel_no_args_prints_usage(self):
        env = dict(os.environ, WB_ORACLE_DIR=ORACLE_DIR)
        p = subprocess.run([sys.executable, os.path.join(ROOT, "travel/scripts/travel.py")],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, timeout=60)
        self.assertEqual(p.returncode, 1)
        self.assertIn("用法", p.stdout)

    def test_checkin_bad_flag(self):
        env = dict(os.environ, WB_ORACLE_DIR=ORACLE_DIR)
        p = subprocess.run([sys.executable, os.path.join(ROOT, "checkin/scripts/checkin.py"), "--nope"],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, timeout=60)
        self.assertEqual(p.returncode, 2)          # argparse 用法错误
        self.assertIn("usage", p.stderr.lower())


class TestAlreadyChecked(unittest.TestCase):
    """幂等判定表：只有明确属于「今日已签」的响应才算成功，真失败不得被吞成 exit 0。

    只测 checkin —— travel 没有这层语义。
    实测来源：重复签到时服务端可能回业务码 10001，也可能回 HTTP 400 附带「已签」文案。
    收紧点：400 但无任何线索（空 body、网关 HTML 400、参数错误）不再算幂等。
    """

    CASES = (
        (200, {"code": 10001}, True),                          # 标准重复签到码
        (200, {"code": 0, "data": {"credit": 100}}, False),     # 正常签到成功
        (400, {}, False),                                      # 400 无业务码无文案 = 真失败
        (400, {"msg": "already checked in"}, True),
        (400, {"msg": "今日已签到，请勿重复"}, True),
        (400, {"msg": "<html>400 Bad Request</html>"}, False),  # 网关 HTML 400 不再判「已签」
        (400, {"code": 40001, "msg": "参数错误"}, False),        # 400 但带业务码 = 真失败
        (200, {"msg": "已签到"}, False),                         # 2xx 不参与 msg 兜底
        (500, {"msg": "当日已签，请勿重复"}, True),
        (500, {"msg": "internal error"}, False),
        (500, {"code": 50001, "msg": "当日已签"}, False),        # 带业务码却不认识 → 不猜
    )

    def test_cases(self):
        for code, body, expected in self.CASES:
            with self.subTest(code=code, body=body):
                self.assertEqual(CHECKIN.already_checked(code, body), expected)

    def test_returns_bool(self):
        for code, body, _ in self.CASES:
            with self.subTest(code=code, body=body):
                self.assertIsInstance(CHECKIN.already_checked(code, body), bool)


class TestConsoleEncoding(unittest.TestCase):
    """Windows 窄编码控制台（GBK/ascii）下中文输出不得抛 UnicodeEncodeError。"""

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.no_client = os.path.join(self._td.name, "no-client")

    def tearDown(self):
        self._td.cleanup()

    def test_callable_and_idempotent(self):
        for name, mod in (("travel", TRAVEL), ("checkin", CHECKIN)):
            with self.subTest(mod=name):
                mod.ensure_utf8_console()
                mod.ensure_utf8_console()               # 重复调用不应抛
                self.assertEqual(sys.stdout.encoding, "utf-8")

    def test_ascii_console_no_crash(self):
        """PYTHONIOENCODING=ascii 模拟窄编码：应正常落到退出码 1（环境错误），而不是编码异常。"""
        for script, args in (("checkin/scripts/checkin.py", ["--dry-run"]),
                             ("travel/scripts/travel.py", ["status"])):
            with self.subTest(script=script):
                env = dict(os.environ, LOCALAPPDATA=self.no_client,
                           PYTHONIOENCODING="ascii", WB_ORACLE_DIR=ORACLE_DIR)
                p = subprocess.run([sys.executable, os.path.join(ROOT, script), *args],
                                   capture_output=True, env=env, timeout=120)
                self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
                self.assertNotIn(b"UnicodeEncodeError", p.stderr)
                self.assertNotIn(b"Traceback", p.stderr)


class TestOracleAssets(unittest.TestCase):
    def test_package_json_entry(self):
        path = os.path.join(ORACLE_DIR, "package.json")
        with open(path, encoding="utf-8") as f:
            self.assertEqual(json.load(f)["main"], "main.js")

    def test_client_module_ships_with_oracle(self):
        """共享层必须与 main.js 同目录分发（安装手册是整目录 cp）。"""
        self.assertTrue(os.path.isfile(os.path.join(ORACLE_DIR, "wb_oracle_client.py")))

    @unittest.skipUnless(shutil.which("node"), "未安装 node，跳过 JS 语法检查")
    def test_main_js_syntax(self):
        path = os.path.join(ORACLE_DIR, "main.js")
        p = subprocess.run([shutil.which("node"), "--check", path],
                           capture_output=True, text=True, encoding="utf-8", errors="replace")
        self.assertEqual(p.returncode, 0, p.stderr)


def _client_exe():
    """用共享层定位（与脚本运行时同一套规则）。"""
    return AUTH.find_exe()


class TestOracleIntegration(unittest.TestCase):
    """端到端：用真实客户端跑 oracle。只读（check / status），不签到、不派出。"""

    ORACLE = ORACLE_DIR

    def setUp(self):
        # find_exe 在无客户端环境下抛 OracleLayoutError（08b7ccf 起不再返回
        # None）：CI/无客户端机器属预期场景，跳过而非报错
        try:
            exe = _client_exe()
        except AUTH.OracleLayoutError as e:
            self.skipTest("未安装/未定位到 WorkBuddy 客户端: {}".format(str(e)[:160]))
        if not exe:
            self.skipTest("未安装 WorkBuddy 客户端")
        self.exe = exe

    def _oracle(self, *args):
        env = dict(os.environ, ELECTRON_RUN_AS_NODE="1")
        return subprocess.run([self.exe, self.ORACLE, *args],
                              capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=180, env=env)

    def test_check(self):
        p = self._oracle("check")
        if p.returncode != 0:
            self.skipTest("登录态不可用（未登录客户端？）: {}".format(p.stderr.strip()[:200]))
        # check 模式直接输出 JSON（无 HTTP 契约行，那是 request 模式的）
        d = json.loads(p.stdout.strip().splitlines()[-1])
        self.assertTrue(d["ok"])
        for k in ("protectorKeyId", "tokenLength", "tokenFingerprint", "uidTail"):
            self.assertIn(k, d)
        self.assertNotIn("atRestSecretKey", p.stdout)          # 不得泄漏保护钥
        self.assertGreater(d["tokenLength"], 100)

    def test_find_exe_is_versions_runtime(self):
        """装了 5.12.3+ 的机器上，定位结果不能是顶层启动器（否则 oracle 必挂）。"""
        root = os.path.dirname(os.path.dirname(os.path.dirname(self.exe)))  # <root>/versions/<x.y.z>/exe → <root>
        if not os.path.isdir(os.path.join(root, "versions")):
            self.skipTest("旧布局（无 versions/），跳过")
        self.assertNotEqual(os.path.basename(self.exe), "WorkBuddy.exe")

    def test_travel_status_end_to_end(self):
        """travel.py 走共享层拿 status，必须是退出码 0 + 可读输出。

        从仓库目录直接跑（未安装到 ~/.workbuddy）时用 WB_ORACLE_DIR 指向仓库内的 oracle。
        """
        env = dict(os.environ, WB_ORACLE_DIR=self.ORACLE)
        p = subprocess.run([sys.executable, os.path.join(ROOT, "travel/scripts/travel.py"), "status"],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, timeout=180)
        if p.returncode == 2:
            self.skipTest("登录态不可用（未登录客户端？）: {}".format((p.stdout + p.stderr).strip()[:200]))
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("状态:", p.stdout)
        self.assertNotIn("Traceback", p.stderr)


class TestExitCodeFor(unittest.TestCase):
    """退出码口径单点：环境类错误归 1（重登无用、可重试），只有登录态错误归 2。"""

    def test_env_errors_map_to_1(self):
        for exc in (AUTH.OracleLayoutError("x"), AUTH.OracleTransportError("x"),
                    AUTH.OracleOutputError("x")):
            with self.subTest(exc=type(exc).__name__):
                self.assertEqual(AUTH.exit_code_for(exc), 1)

    def test_login_error_maps_to_2(self):
        self.assertEqual(AUTH.exit_code_for(AUTH.OracleError("登录态失效")), 2)

    def test_subclasses_stay_oracle_errors(self):
        """子类必须仍是 OracleError 子类：调用方的 except OracleError 才兜得住。"""
        for cls in (AUTH.OracleLayoutError, AUTH.OracleTransportError, AUTH.OracleOutputError):
            with self.subTest(cls=cls.__name__):
                self.assertTrue(issubclass(cls, AUTH.OracleError))

    def test_transport_exit_code_matches_main_js(self):
        """oracle 进程退出码 4 = 传输层失败，JS 侧与 Python 侧口径必须一致。"""
        with open(os.path.join(ORACLE_DIR, "main.js"), encoding="utf-8") as f:
            src = f.read()
        self.assertIn("const EXIT_NET = %d" % AUTH.EXIT_TRANSPORT, src)
        self.assertIn('die("请求失败: " + e.message, EXIT_NET)', src)


class TestCallRetry(unittest.TestCase):
    """修复 2：重试只发生在传输层错误与 5xx 上；登录态/布局错误必须立刻上抛。

    历史实现 `except OracleError: raise` 在 `except RuntimeError` 之前，而 oracle
    层的超时/网络失败全是 OracleError —— 「网络异常重试」从未执行过。
    """

    def setUp(self):
        self._orig_api = CHECKIN.api
        self._orig_sleep = time.sleep
        CHECKIN.time.sleep = lambda s: None          # 不真睡

    def tearDown(self):
        CHECKIN.api = self._orig_api
        CHECKIN.time.sleep = self._orig_sleep

    def _scripted(self, items):
        seq = list(items)
        seen = []

        def fake(path):
            item = seq.pop(0)
            seen.append(item)
            if isinstance(item, Exception):
                raise item
            return item

        CHECKIN.api = fake
        return seen

    def test_transport_error_is_retried(self):
        seen = self._scripted([AUTH.OracleTransportError("探测超时"), (200, {"code": 0})])
        self.assertEqual(CHECKIN.call("/x"), (200, {"code": 0}))
        self.assertEqual(len(seen), 2)

    def test_transport_error_gives_up_after_retries(self):
        self._scripted([AUTH.OracleTransportError("超时")] * (CHECKIN.RETRIES + 1))
        with self.assertRaises(AUTH.OracleTransportError):
            CHECKIN.call("/x")

    def test_login_error_not_retried(self):
        seen = self._scripted([AUTH.OracleError("登录态不可用")] * 2)
        with self.assertRaises(AUTH.OracleError):
            CHECKIN.call("/x")
        self.assertEqual(len(seen), 1)

    def test_layout_error_not_retried(self):
        seen = self._scripted([AUTH.OracleLayoutError("运行时未落地")] * 2)
        with self.assertRaises(AUTH.OracleLayoutError):
            CHECKIN.call("/x")
        self.assertEqual(len(seen), 1)

    def test_5xx_is_retried(self):
        seen = self._scripted([(503, {}), (200, {"code": 0})])
        self.assertEqual(CHECKIN.call("/x"), (200, {"code": 0}))
        self.assertEqual(len(seen), 2)


class TestTravelCallRaisesInsteadOfExit(unittest.TestCase):
    """修复 5：travel.call() 只抛异常，不得 sys.exit。

    importlib 复用它的 travel_auto 需要靠异常类型判断「是否要重排领奖任务」，
    sys.exit 会被 `except SystemExit` 吞成普通返回码，绕过重排分支。
    """

    class _FakeAuth:
        OracleError = AUTH.OracleError
        OracleOutputError = AUTH.OracleOutputError
        OracleLayoutError = AUTH.OracleLayoutError
        OracleTransportError = AUTH.OracleTransportError

        @staticmethod
        def request(*a, **k):
            raise AUTH.OracleError("登录态不可用，请重新登录 WorkBuddy 客户端")

        @staticmethod
        def exit_code_for(exc):
            return AUTH.exit_code_for(exc)

    def setUp(self):
        self._orig = TRAVEL._auth
        TRAVEL._auth = self._FakeAuth

    def tearDown(self):
        TRAVEL._auth = self._orig

    def test_call_propagates(self):
        with self.assertRaises(AUTH.OracleError):
            TRAVEL.call("GET", "/x")

    def test_main_maps_login_error_to_2(self):
        saved = sys.argv
        sys.argv = ["travel.py", "status"]
        try:
            self.assertEqual(TRAVEL.main(), 2)
        finally:
            sys.argv = saved


if __name__ == "__main__":
    unittest.main(verbosity=2)
