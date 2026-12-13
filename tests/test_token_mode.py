#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""token 模式离线测试：门禁矩阵 + WBCRED 信封契约 + profile 探测 + 退出码语义。

    python -m unittest discover -s tests -v

不访问网络、不需要登录态、不打印任何真实凭证：子进程用例一律指向空的
LOCALAPPDATA，即便门禁放行也会在取凭证阶段以退出码 3 失败。
契约用例用参考解析器固化 WBCRED schema=2（网关侧按同一规则实现）。
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ORACLE_DIR = os.path.join(ROOT, "oracle", "scripts", "wb_oracle")
MAIN_JS = os.path.join(ORACLE_DIR, "main.js")

NODE = shutil.which("node")

SCHEMA = 2  # 与 main.js 的 ENVELOPE_SCHEMA 保持一致


def parse_wbcred(text):
    """WBCRED 信封参考解析（网关侧同规则）：陌生 schema / 缺关键字段一律硬失败。"""
    line = next((l for l in text.splitlines() if l.startswith("WBCRED ")), None)
    if line is None:
        raise ValueError("stdout 中没有 WBCRED 行")
    d = json.loads(line[len("WBCRED "):])
    if d.get("schema") != SCHEMA:
        raise ValueError("陌生 schema: %r，必须硬失败" % d.get("schema"))
    if d.get("ok") is not True:
        raise ValueError("ok 必须为 true")
    if not isinstance(d.get("token"), str) or not d["token"]:
        raise ValueError("token 缺失或为空")
    if not isinstance(d.get("uid"), str):
        raise ValueError("uid 缺失")
    if not isinstance(d.get("profile"), dict):
        raise ValueError("profile 缺失")
    exp = d.get("expiresAt")
    if exp is not None and (isinstance(exp, bool) or not isinstance(exp, int)):
        raise ValueError("expiresAt 必须为 int 或 null")  # bool 是 int 子类，显式排除
    return d


@unittest.skipUnless(NODE, "未安装 node，跳过 JS 用例")
class TestGateMatrix(unittest.TestCase):
    """门禁矩阵：WB_ORACLE_ALLOW_TOKEN × 子命令。

    token 模式未显式声明门禁必须退出码 3 且 stdout 无凭证；
    check/request 任何情况下 stdout 不含 WBCRED。
    """

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.empty_localappdata = os.path.join(self._td.name, "no-client")

    def tearDown(self):
        self._td.cleanup()

    def _run(self, subcommand, allow=None):
        env = dict(os.environ, LOCALAPPDATA=self.empty_localappdata)
        env.pop("WB_ORACLE_ALLOW_TOKEN", None)
        if allow is not None:
            env["WB_ORACLE_ALLOW_TOKEN"] = allow
        return subprocess.run([NODE, MAIN_JS, subcommand],
                              capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, timeout=60)

    def test_token_gate_variants_denied(self):
        """除字面 "1" 外的一切值都必须拒绝（防 truthy 误放行）。"""
        for allow in (None, "0", "", "yes", "true", "1 ", " 1", "11"):
            with self.subTest(allow=allow):
                p = self._run("token", allow=allow)
                self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
                self.assertNotIn("WBCRED", p.stdout)
                self.assertIn("token 模式未开启", p.stderr)

    def test_token_allowed_fails_without_client_no_creds(self):
        """门禁放行但无客户端 → 仍在取凭证阶段失败（退出码 3），stdout 无凭证。"""
        p = self._run("token", allow="1")
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertNotIn("WBCRED", p.stdout)
        self.assertNotIn("Bearer", p.stdout)

    def test_check_request_never_emit_creds(self):
        """check/request 离线（无客户端）退出码 3，stdout 不含 WBCRED / Bearer。"""
        for sub in ("check", "request"):
            with self.subTest(sub=sub):
                p = self._run(sub)
                self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
                self.assertNotIn("WBCRED", p.stdout)
                self.assertNotIn("Bearer", p.stdout)

    def test_unknown_mode_exit_3(self):
        p = self._run("bogus")
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("未知模式", p.stderr)

    def test_wbcred_literal_appears_once(self):
        """WBCRED 输出点仅存在于 token 分支（防其他模式误带信封）。"""
        with open(MAIN_JS, encoding="utf-8") as f:
            src = f.read()
        self.assertEqual(src.count('"WBCRED "'), 1)
        self.assertIn('WB_ORACLE_ALLOW_TOKEN !== "1"', src)  # 严格字面判定


class TestWbcredContract(unittest.TestCase):
    """WBCRED schema=2 参考解析：契约面固化，网关侧按同一规则实现。"""

    VALID = {
        "schema": 2, "ok": True, "token": "MOCK-TOKEN-FOR-TEST",
        "expiresAt": 1765080000000, "uid": "u-123",
        "profile": {"appVersion": "5.12.3", "cliVersion": "2.181.0",
                    "deploymentType": "SaaS", "cliPkgDir": "C:/x/cli",
                    "exePath": "C:/x/WorkBuddy-app.exe"},
    }

    def _line(self, **over):
        d = dict(self.VALID)
        d.update(over)
        return "WBCRED " + json.dumps(d)

    def test_valid_parses(self):
        d = parse_wbcred(self._line())
        self.assertEqual(d["schema"], 2)
        self.assertEqual(d["token"], "MOCK-TOKEN-FOR-TEST")

    def test_unknown_schema_hard_fail(self):
        """未来 schema 数字必须硬失败，禁止静默沿用旧值。"""
        for bad in (1, 3, None, "2"):
            with self.subTest(schema=bad):
                with self.assertRaises(ValueError):
                    parse_wbcred(self._line(schema=bad))

    def test_missing_required_fields_hard_fail(self):
        for field in ("token", "uid", "profile", "ok"):
            with self.subTest(field=field):
                d = dict(self.VALID)
                d.pop(field)
                with self.assertRaises(ValueError):
                    parse_wbcred("WBCRED " + json.dumps(d))

    def test_expires_at_null_ok(self):
        d = parse_wbcred(self._line(expiresAt=None))
        self.assertIsNone(d["expiresAt"])

    def test_expires_at_bad_type_hard_fail(self):
        for bad in ("1765080000000", 1765080000000.5, True):
            with self.subTest(expiresAt=bad):
                with self.assertRaises(ValueError):
                    parse_wbcred(self._line(expiresAt=bad))

    def test_no_wbcred_line_hard_fail(self):
        with self.assertRaises(ValueError):
            parse_wbcred("activation-log launch version=5.12.3\nHTTP 200\n{}")

    def test_request_mode_noise_never_parses_as_envelope(self):
        """request 模式输出（HTTP 契约）不得被误当信封解析成功。"""
        text = 'HTTP 200\n{"token":"MOCK-TOKEN-FOR-TEST"}\n'
        with self.assertRaises(ValueError):
            parse_wbcred(text)


@unittest.skipUnless(NODE, "未安装 node，跳过 JS 用例")
class TestProfileDetection(unittest.TestCase):
    """cli 包两个落点的探测逻辑（mock 文件树）+ appVersion 双来源。"""

    def _node_json(self, js_expr, *args):
        """node -e 求值 main.js 导出的纯函数，返回 JSON。"""
        p = subprocess.run(
            [NODE, "-e",
             'const m=require(process.argv[1]); console.log(JSON.stringify(' + js_expr + '))',
             MAIN_JS.replace(os.sep, "/"), *args],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout.strip())

    def _mk(self, root, rel, content=None):
        p = os.path.join(root, *rel.split("/"))
        if content is None:
            os.makedirs(p, exist_ok=True)
        else:
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w", encoding="utf-8") as f:
                f.write(content)
        return p

    def _mk_file(self, abs_path, content):
        os.makedirs(os.path.dirname(abs_path), exist_ok=True)
        with open(abs_path, "w", encoding="utf-8") as f:
            f.write(content)
        return abs_path

    def _mk_cli_pkg(self, cli_dir, version="2.181.0", deployment="SaaS"):
        self._mk_file(os.path.join(cli_dir, "package.json"),
                      json.dumps({"name": "@genie/agent-cli", "version": version}))
        self._mk_file(os.path.join(cli_dir, "product.json"),
                      json.dumps({"deploymentType": deployment}))

    def test_primary_cli_location(self):
        """落点 1：<exeDir>/resources/app.asar.unpacked/cli（版本化布局）；
        install-manifest.json 在 resources/ 下（网关实测订正）。"""
        with tempfile.TemporaryDirectory() as tmp:
            exe = self._mk(tmp, "WorkBuddy-app.exe", "")
            self._mk_cli_pkg(os.path.join(tmp, "resources", "app.asar.unpacked", "cli"))
            self._mk_file(os.path.join(tmp, "resources", "install-manifest.json"),
                          json.dumps({"appVersion": "5.12.3"}))
            got = self._node_json("m.detectProfile(process.argv[2])", exe)
            self.assertEqual(got["appVersion"], "5.12.3")
            self.assertEqual(got["cliVersion"], "2.181.0")
            self.assertEqual(got["deploymentType"], "SaaS")
            self.assertEqual(os.path.normpath(got["cliPkgDir"]),
                             os.path.normpath(os.path.join(
                                 tmp, "resources", "app.asar.unpacked", "cli")))
            self.assertEqual(os.path.normpath(got["exePath"]), os.path.normpath(exe))

    def test_fallback_cli_location_exe_sibling(self):
        """落点 2：exe 同级 package.json（快照/开发布局）。"""
        with tempfile.TemporaryDirectory() as tmp:
            exe = self._mk(tmp, "WorkBuddy-app.exe", "")
            self._mk_cli_pkg(tmp, version="2.9.9", deployment="Private")
            got = self._node_json("m.detectProfile(process.argv[2])", exe)
            self.assertEqual(got["cliVersion"], "2.9.9")
            self.assertEqual(got["deploymentType"], "Private")
            self.assertEqual(os.path.normpath(got["cliPkgDir"]), os.path.normpath(tmp))

    def test_app_version_from_versions_dir_name(self):
        """无 install-manifest.json 时回退 versions/<x.y.z> 目录名。"""
        with tempfile.TemporaryDirectory() as tmp:
            exe = self._mk(tmp, "versions/5.13.0/WorkBuddy-app.exe", "")
            self._mk_cli_pkg(os.path.join(tmp, "versions", "5.13.0",
                                          "resources", "app.asar.unpacked", "cli"))
            got = self._node_json("m.detectProfile(process.argv[2])", exe)
            self.assertEqual(got["appVersion"], "5.13.0")

    def test_bare_install_all_null_no_crash(self):
        """什么包都没有：全 null 但不抛（探测不致命）。"""
        with tempfile.TemporaryDirectory() as tmp:
            exe = self._mk(tmp, "naked/WorkBuddy-app.exe", "")
            got = self._node_json("m.detectProfile(process.argv[2])", exe)
            self.assertIsNone(got["appVersion"])
            self.assertIsNone(got["cliVersion"])
            self.assertIsNone(got["deploymentType"])
            self.assertIsNone(got["cliPkgDir"])

    def test_build_envelope_schema_and_null_norm(self):
        """信封构造：schema 固定 2，expiresAt 缺失/None 归一为 null。"""
        cred = {"token": "MOCK-TOKEN-FOR-TEST", "uid": "u-1", "profile": {"a": 1}}
        out = self._node_json(
            'JSON.parse(m.buildEnvelope({token:process.argv[2],uid:process.argv[3],'
            'profile:{a:1},expiresAt:undefined}))',
            "MOCK-TOKEN-FOR-TEST", "u-1")
        self.assertEqual(out["schema"], SCHEMA)
        self.assertTrue(out["ok"])
        self.assertIn("MOCK-TOKEN-FOR-TEST", json.dumps(out))
        self.assertIsNone(out["expiresAt"])
        self.assertEqual(out["schema"], 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
