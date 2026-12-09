"""Unit checks for the pure logic in cerekit.py and the bundled starter agents. Synthetic data only."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import cerekit  # noqa: E402

BASE = {"schema": "cere.agent/v1", "name": "t", "model": {
    "base_url": "https://inference-gateway.compute.dev.ddcdragon.com/anthropic",
    "model": "gemma4_31b", "credential": "ddc-inference"}}


class FakeSecret:
    def __init__(self, kind, name, value, hosts, header=None):
        self.kind, self.name, self.value, self.hosts, self.header = kind, name, value, hosts, header

    @classmethod
    def bearer(cls, name, value, hosts):
        return cls("bearer", name, value, hosts)

    @classmethod
    def from_value(cls, name, value, hosts, header):
        return cls("raw", name, value, hosts, header)


class FakeCere:
    Secret = FakeSecret


class Cerekit(unittest.TestCase):
    def test_normalize_tools(self):
        self.assertEqual(cerekit.normalize_tools("bash, webfetch"), ["Bash", "WebFetch"])
        with self.assertRaises(ValueError):
            cerekit.normalize_tools(["Nope"])

    def test_overrides_do_not_touch_input(self):
        d, files = cerekit.apply_overrides(BASE, tools=[], model="qwen38_27b",
                                           skills=[{"name": "My Skill.md", "content": "x"}])
        self.assertEqual(BASE["model"]["model"], "gemma4_31b")
        self.assertEqual(d["model"]["model"], "qwen38_27b")
        self.assertEqual(d["tools"], [])
        self.assertIn(".claude/skills/my-skill/SKILL.md", files)
        self.assertIn("my-skill", d["system_prompt"])

    def test_mcp_placeholder_and_targets(self):
        d = cerekit.add_mcp_server(BASE, "docs", "https://mcp.example.com/mcp", "Authorization", "docs-key")
        self.assertEqual(d["mcp_servers"][0]["headers"], {"Authorization": "Bearer cere:docs-key"})
        t = cerekit.secret_targets(d)
        self.assertEqual(t["docs-key"], {"hosts": ["mcp.example.com"], "use": "placeholder", "header": "Authorization"})
        self.assertEqual(t["ddc-inference"]["use"], "model")
        with self.assertRaises(ValueError):
            cerekit.add_mcp_server(BASE, "x", "http://insecure.example.com", None, None)

    def test_run_secret_shapes(self):
        s = cerekit.run_secret(FakeCere, "k", " tok ", {"use": "egress", "hosts": ["a.example"], "header": "Authorization"})
        self.assertEqual((s.kind, s.value), ("bearer", "tok"))
        s = cerekit.run_secret(FakeCere, "k", "tok", {"use": "placeholder", "hosts": ["a.example"], "header": "X-Key"})
        self.assertEqual((s.kind, s.header), ("raw", "X-Key"))

    def test_login_model_secret(self):
        s = cerekit.login_model_secret(FakeCere, BASE, "login-token")
        self.assertEqual((s.name, s.hosts), ("ddc-inference", ["inference-gateway.compute.dev.ddcdragon.com"]))
        other = {**BASE, "model": {**BASE["model"], "base_url": "https://api.example.com"}}
        self.assertIsNone(cerekit.login_model_secret(FakeCere, other, "login-token"))


class TestModel(unittest.TestCase):
    def _call(self, fake):
        from unittest import mock
        with mock.patch("urllib.request.urlopen", fake):
            return cerekit.test_model("tok", "gemma4_31b")

    def test_ok_reply(self):
        import io

        class Resp(io.BytesIO):
            def __enter__(self): return self
            def __exit__(self, *a): pass

        def fake(req, timeout):
            body = json.loads(req.data)
            self.assertEqual((body["model"], body["max_tokens"]), ("gemma4_31b", 8))
            self.assertEqual(req.headers["X-api-key"], "tok")
            return Resp(json.dumps({"content": [{"type": "text", "text": " ok "}]}).encode())
        r = self._call(fake)
        self.assertEqual((r["ok"], r["reply"]), (True, "ok"))

    def test_http_error_is_reported_not_raised(self):
        import io
        import urllib.error

        def fake(req, timeout):
            raise urllib.error.HTTPError(req.full_url, 404, "nf", {}, io.BytesIO(b'{"error": {"message": "model not found"}}'))
        r = self._call(fake)
        self.assertEqual((r["ok"], r["error"]), (False, "HTTP 404: model not found"))


class Starters(unittest.TestCase):
    def test_starters_validate_and_are_listed(self):
        try:
            import cere
        except ImportError:
            self.skipTest("cere not installed")
        os.environ["DATA_DIR"] = tempfile.mkdtemp()
        os.environ["AGENTS_DIR"] = tempfile.mkdtemp()
        import app
        found = app.local_agents()
        self.assertIn("hello", found)
        for path in found.values():
            cere.Agent.from_dict(json.loads(path.read_text()))


if __name__ == "__main__":
    unittest.main()
