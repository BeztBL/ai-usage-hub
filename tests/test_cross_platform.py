import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import compat
import discovery
import engine
import gemini_usage


class CrossPlatformTests(unittest.TestCase):
    def test_default_data_dir_three_platforms(self):
        mac = compat.default_data_dir({}, home="/Users/alice", platform="darwin")
        self.assertEqual(mac, "/Users/alice/Library/Application Support/AIUsageHub")
        win = compat.default_data_dir({"LOCALAPPDATA": r"C:\Users\Alice\AppData\Local"}, platform="win32")
        self.assertEqual(win, r"C:\Users\Alice\AppData\Local\AIUsageHub")
        lin = compat.default_data_dir({"XDG_DATA_HOME": "/home/alice/.local/share"}, platform="linux")
        self.assertEqual(lin, "/home/alice/.local/share/AIUsageHub")

    def test_toml_fallback_and_email_masking(self):
        parsed = compat.loads_toml('model = "gpt-6.1-sol"\n[providers.custom]\nenabled = true\nretries = 3\n')
        self.assertEqual(parsed["model"], "gpt-6.1-sol")
        self.assertEqual(parsed["providers"]["custom"], {"enabled": True, "retries": 3})
        self.assertEqual(compat.mask_email("alice@example.com"), "al***@example.com")
        self.assertEqual(compat.mask_email("a@example.com"), "a***@example.com")
        self.assertEqual(compat.mask_email("not-an-email"), "")

    def test_windows_appdata_discovery(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            appdata = base / "AppData" / "Roaming"
            codex_dir = appdata / "Codex"
            codex_dir.mkdir(parents=True)
            (codex_dir / "config.toml").write_text('model_provider = "openai"\n', encoding="utf-8")
            claude_dir = appdata / "Claude"
            (claude_dir / "projects").mkdir(parents=True)
            env = {"APPDATA": str(appdata), "USERPROFILE": str(base)}
            codex_found = [os.path.normcase(str(p)) for p in discovery.codex_homes(env, base)]
            claude_found = [os.path.normcase(str(p)) for p in discovery.claude_homes(env, base)]
            self.assertIn(os.path.normcase(str(codex_dir.resolve())), codex_found)
            self.assertIn(os.path.normcase(str(claude_dir.resolve())), claude_found)

    def test_payload_omits_conversations_on_poll_and_redacts_in_privacy_mode(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            usage = {
                "agy:1": {
                    "id": "agy:1",
                    "app": "agy",
                    "title": "Sensitive private prompt text",
                    "mtime": 1764000000.0,
                    "steps": [{"k": "1", "m": "google/gemini-4-carbon", "t": 1764000000.0, "in": 1000, "cr": 500, "cw": 0, "out": 200}],
                }
            }
            with patch.multiple(
                engine,
                BASE_DIR=str(root),
                OR_CACHE_PATH=str(root / "or.json"),
                PRICE_HISTORY_PATH=str(root / "ph.sqlite3"),
                CODEX_PROFILE_PATH=str(root / "cp.json"),
                XAI_USAGE_PATH=str(root / "xai.sqlite3"),
                REPORT_HTML_PATH=str(root / "report.html"),
                OFFLINE=True,
                sync_all_sources=lambda: (dict(usage), {"agy:1"}),
                discover_sources=lambda: [],
                load_codex_switcher_metadata=lambda: {},
                load_local_overrides=lambda: {"privacyMode": True},
            ):
                poll_payload = engine.compute_payload()
                self.assertNotIn("conversations", poll_payload)
                self.assertTrue(poll_payload["privacyMode"])
                self.assertEqual(engine.APP_LABELS["xai"], "xAI")

                report_payload = engine.compute_payload(include_conversations=True)
                self.assertIn("conversations", report_payload)
                report_file = Path(engine.write_html_report(report_payload))
                html = report_file.read_text(encoding="utf-8")
                self.assertNotIn("Sensitive private prompt text", html)
                self.assertIn("Antigravity Session #1", html)

    def test_gemini_cli_parser_and_loopback_auth(self):
        import threading
        from urllib.error import HTTPError
        from urllib.request import Request, urlopen
        import desktop_app

        with tempfile.TemporaryDirectory() as td:
            gem_root = Path(td) / ".gemini"
            chats = gem_root / "tmp" / "proj1" / "chats"
            chats.mkdir(parents=True)
            rec = {
                "sessionId": "sess-123456",
                "startTime": "2026-12-01T10:00:00Z",
                "messages": [
                    {
                        "id": "msg-1",
                        "type": "gemini",
                        "model": "google/gemini-2.5-pro",
                        "tokens": {"input": 1000, "cached": 400, "tool": 50, "output": 200, "thoughts": 100},
                    }
                ],
            }
            (chats / "session-1.jsonl").write_text(json.dumps(rec) + "\n", encoding="utf-8")
            convs, live = {}, set()
            with patch.dict(os.environ, {"GEMINI_HOME": str(gem_root)}):
                gemini_usage._file_cache.clear()
                self.assertTrue(gemini_usage.sync_gemini_entries(convs, live))
            self.assertEqual(len(convs), 1)
            step = next(iter(convs.values()))["steps"][0]
            self.assertEqual((step["in"], step["cr"], step["out"]), (650, 400, 300))

            with desktop_app.Dashboard() as srv:
                t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
                t.start()
                base = f"http://127.0.0.1:{srv.server_port}"
                try:
                    with self.assertRaises(HTTPError) as ctx:
                        desktop_app.OPENER.open(f"{base}/api/health", timeout=2)
                    self.assertEqual(ctx.exception.code, 403)

                    authed = Request(f"{base}/api/health", headers={"Authorization": f"Bearer {srv.token}"})
                    with desktop_app.OPENER.open(authed, timeout=2) as resp:
                        self.assertEqual(resp.read(), b"ok")
                finally:
                    srv.shutdown()


if __name__ == "__main__":
    unittest.main()
