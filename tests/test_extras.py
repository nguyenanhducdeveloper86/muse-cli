import json
import os
import tempfile
import unittest
from unittest.mock import patch

from muse_cli import cli as C
from muse_cli import extras as X

ANSWER = """Here you go:
```json
{"findings": [
  {"url": "https://www.tiktok.com/@a/video/1", "platform": "tiktok", "excerpt": "ly giữ lạnh", "metrics": {"views": "12,000", "likes": -3, "bogus": 1}, "trend": "Sippy"},
  {"url": "https://www.tiktok.com/@a/video/1", "platform": "tiktok"},
  {"url": "javascript:alert(1)"},
  {"url": "not a url"},
  "junk"
], "summary": "rising", "not_covered": ["facebook: login wall"]}
```"""


class ParseListenTest(unittest.TestCase):
    def test_cleans_findings(self):
        d = X.parse_listen(ANSWER)
        self.assertEqual(len(d["findings"]), 1)
        f = d["findings"][0]
        self.assertEqual(f["url"], "https://www.tiktok.com/@a/video/1")
        self.assertEqual(f["metrics"], {"views": 12000})  # negative and unknown metrics dropped
        self.assertEqual(d["not_covered"], ["facebook: login wall"])

    def test_bare_json_and_absent_answer(self):
        self.assertEqual(X.parse_listen('ok {"findings": [], "summary": "none"} done')["findings"], [])
        self.assertIsNone(X.parse_listen("I'm looking into it now"))
        self.assertIsNone(X.parse_listen('{"other": 1}'))


class FakeGw:
    vm_id = "vm1"

    def __init__(self):
        self.sent = []

    def close(self):
        pass

    def call_json(self, method, body=None, **_):
        return {"chat_events": [], "session_id": "s1"}


class ListenTest(unittest.TestCase):
    def test_new_side_chat_and_answer_predicate(self):
        gw = FakeGw()
        seen = {}

        def send(gw_, cfg, text, thread, wait, accept):
            seen.update(text=text, thread=thread, accept=accept)
            return {"reply": {"text": ANSWER}}
        with patch.object(C, "load_config", return_value={"node_id": "n"}), patch.object(C, "connect", return_value=gw), \
                patch.object(C, "start_session", return_value={"session_id": "s1"}), patch.object(C, "send_message", side_effect=send):
            r = X.listen("Sippy", ("tiktok",), 3, 5, wait=10)
        self.assertTrue(r["ok"])
        self.assertEqual(r["thread"], "s1")
        self.assertIn("Topic: Sippy", seen["text"])
        self.assertIn("Never invent a URL", seen["text"])
        self.assertNotIn("Team feedback", seen["text"])
        ev = lambda text, status="completed", seq=9: {"event_name": "message.assistant", "seq": seq, "payload": {"display_text": text, "status": status}}
        self.assertTrue(seen["accept"](ev(ANSWER), 1))
        self.assertFalse(seen["accept"](ev("on it, checking TikTok"), 1))
        self.assertFalse(seen["accept"](ev(ANSWER, status=None), 1))  # still being written
        self.assertFalse(seen["accept"](ev(ANSWER, seq=1), 1))  # older than the brief

    def test_no_answer_hands_back_last_text(self):
        with patch.object(C, "load_config", return_value={}), patch.object(C, "connect", return_value=FakeGw()), \
                patch.object(C, "send_message", return_value={"note": "no reply"}):
            r = X.listen("x", thread="t9", wait=1)
        self.assertFalse(r["ok"])
        self.assertIn("history --thread t9", r["error"])


class GenerateTest(unittest.TestCase):
    def test_keeps_the_media_file_of_the_kind(self):
        out = os.path.join(tempfile.mkdtemp(), "o", "pic.png")

        def send(gw, cfg, text, thread, wait, download):
            for name in ("a.mp4", "b.png"):
                with open(os.path.join(download, name), "wb") as fh:
                    fh.write(b"x")
            return {"reply": {"text": "done"}, "downloads": [{"file": os.path.join(download, n)} for n in ("a.mp4", "b.png")]}
        with patch.object(C, "load_config", return_value={}), patch.object(C, "connect", return_value=FakeGw()), \
                patch.object(C, "send_message", side_effect=send):
            r = X.generate("image", "a cup", out)
            self.assertTrue(r["ok"])
            self.assertEqual(r["path"], os.path.abspath(out))
            self.assertTrue(os.path.exists(out))
            none = X.generate("video", "a cup", None)
        self.assertTrue(none["ok"])  # the mp4 is picked for a video
        os.remove(none["path"])


class NotesTest(unittest.TestCase):
    def test_notes_reach_the_brief(self):
        seen = {}
        with patch.object(C, "load_config", return_value={}), patch.object(C, "connect", return_value=FakeGw()), \
                patch.object(C, "send_message", side_effect=lambda gw, cfg, text, *a, **k: seen.update(text=text) or {"reply": {"text": ANSWER}}):
            X.listen("x", thread="t", wait=1, notes="Avoid: shop ads")
        self.assertIn("Team feedback on earlier findings (follow it):\nAvoid: shop ads", seen["text"])


class WakeTest(unittest.TestCase):
    def test_sleeping_vm_is_woken_then_retried(self):
        calls = []

        def gw(*a, **kw):
            calls.append(1)
            if len(calls) < 3:
                raise RuntimeError("curl: (22) Refused WebSocket upgrade: 502")
            return "gw"
        with patch.object(C, "Gateway", side_effect=gw), patch.object(C, "_wake") as wake, patch.object(C.time, "sleep"):
            self.assertEqual(C._open_waking("c", "vm", "at", "ht"), "gw")
        wake.assert_called_once_with("c", "at", "vm")
        self.assertEqual(len(calls), 3)

    def test_other_errors_are_not_woken(self):
        with patch.object(C, "Gateway", side_effect=RuntimeError("403")), patch.object(C, "_wake") as wake:
            self.assertRaises(RuntimeError, C._open_waking, "c", "vm", "at", "ht")
        wake.assert_not_called()


class McpTest(unittest.TestCase):
    def test_handshake_list_and_errors(self):
        init = X.mcp_handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}})
        self.assertEqual(init["result"]["serverInfo"]["name"], "muse-cli")
        self.assertIsNone(X.mcp_handle({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        names = [t["name"] for t in X.mcp_handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})["result"]["tools"]]
        self.assertIn("muse_listen", names)
        self.assertEqual(X.mcp_handle({"jsonrpc": "2.0", "id": 3, "method": "nope"})["error"]["code"], -32601)
        with patch.object(X, "status", side_effect=C.AuthError("expired")):
            r = X.mcp_handle({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "muse_status"}})
        self.assertTrue(r["result"]["isError"])
        self.assertIn("expired", json.loads(r["result"]["content"][0]["text"])["error"])


if __name__ == "__main__":
    unittest.main()
