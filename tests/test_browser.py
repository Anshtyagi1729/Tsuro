"""Tests for the DevTools browser tool (agent/browser.py).

Offline by default: pure helpers + fake-client action routing.
Live protocol tests (headless Zen + Chrome) run when TSURO_LIVE_BROWSER_TESTS=1:

    TSURO_LIVE_BROWSER_TESTS=1 uv run python -m unittest tests.test_browser -v
"""

import base64
import hashlib
import http.server
import json
import os
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "agent"))

import browser  # noqa: E402


class HelpersTest(unittest.TestCase):
    def test_normalize_url_adds_scheme(self):
        self.assertEqual(browser._normalize_url("youtube.com/watch?v=1"), "https://youtube.com/watch?v=1")
        self.assertEqual(browser._normalize_url("http://x.test/a"), "http://x.test/a")
        self.assertEqual(browser._normalize_url("about:blank"), "about:blank")
        with self.assertRaises(browser.BrowserError):
            browser._normalize_url("  ")

    def test_parse_combo(self):
        self.assertEqual(browser._parse_combo("Enter"), ([], "Enter"))
        self.assertEqual(browser._parse_combo("ctrl+a"), (["ctrl"], "a"))
        self.assertEqual(browser._parse_combo("ctrl+shift+Tab"), (["ctrl", "shift"], "Tab"))
        with self.assertRaises(browser.BrowserError):
            browser._parse_combo("")
        with self.assertRaises(browser.BrowserError):
            browser._parse_combo("hyper+a")

    def test_key_char_resolves_aliases(self):
        self.assertEqual(browser._key_char("space"), "\ue00d")
        self.assertEqual(browser._key_char("Return"), "\ue007")
        self.assertEqual(browser._key_char("esc"), "\ue00c")
        self.assertEqual(browser._key_char("x"), "x")
        with self.assertRaises(browser.BrowserError):
            browser._key_char("Nonsense")

    def test_cdp_key_event_shapes(self):
        enter = browser._cdp_key_event([], "Enter", down=True)
        self.assertEqual(enter["type"], "keyDown")
        self.assertEqual(enter["key"], "Enter")
        self.assertEqual(enter["code"], "Enter")
        self.assertEqual(enter["windowsVirtualKeyCode"], 13)
        self.assertEqual(enter["text"], "\r")
        self.assertEqual(browser._cdp_key_event([], "Enter", down=False)["type"], "keyUp")

        ctrl_a = browser._cdp_key_event(["ctrl"], "a", down=True)
        self.assertEqual(ctrl_a["modifiers"], 2)
        self.assertEqual(ctrl_a["code"], "KeyA")
        self.assertEqual(ctrl_a["type"], "rawKeyDown")  # modifiers don't type text
        self.assertNotIn("text", ctrl_a)

    def test_content_ready(self):
        self.assertTrue(browser._content_ready({"url": "about:blank", "ready": "complete"}))
        self.assertTrue(browser._content_ready(
            {"url": "https://x.test", "ready": "complete", "title": "T", "textlen": 9}))
        self.assertFalse(browser._content_ready({"url": "https://x.test", "ready": "loading"}))
        self.assertFalse(browser._content_ready(
            {"url": "https://x.test", "ready": "complete", "title": "", "textlen": 0}))

    def test_poll_page_waits_then_accepts_bare_load(self):
        states = [
            {"url": "https://x.test", "ready": "loading"},
            {"url": "https://x.test", "ready": "complete", "title": "T", "textlen": 5},
        ]
        calls = []

        def evaluate(expr):
            calls.append(expr)
            self.assertEqual(expr, browser._READY_INFO_JS)
            return states[min(len(calls) - 1, len(states) - 1)]

        info = browser._poll_page(evaluate, timeout=2.0)
        self.assertEqual(info["title"], "T")
        self.assertEqual(len(calls), 2)

        # complete but never hydrated: accepted after the grace period
        with mock.patch.object(browser, "CONTENT_GRACE_S", 0.3):
            bare = browser._poll_page(lambda _e: {"url": "https://x.test", "ready": "complete"},
                                      timeout=2.0)
        self.assertEqual(bare["url"], "https://x.test")


    def test_js_result_error_becomes_exception(self):
        payload = json.dumps({"__tsuro_error": "ReferenceError: nope"})
        with self.assertRaises(browser.BrowserError) as cm:
            browser._decode_js_result(payload)
        self.assertEqual(cm.exception.code, "js_error")
        self.assertEqual(browser._decode_js_result('{"a":1}'), {"a": 1})

    def test_cap_value(self):
        self.assertEqual(browser._cap_value("x"), "x")
        big = "y" * (browser.EVAL_CAP + 10)
        capped = browser._cap_value(big)
        self.assertTrue(capped["truncated"])
        self.assertGreater(capped["length"], browser.EVAL_CAP)


class _WSFakeServer(threading.Thread):
    """One-shot RFC6455 echo server: upgrade, echo one text frame, respond to ping."""

    def __init__(self):
        super().__init__(daemon=True)
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(1)
        self.port = self.sock.getsockname()[1]
        self.error = None

    def run(self):
        try:
            conn, _ = self.sock.accept()
            with conn:
                data = b""
                while b"\r\n\r\n" not in data:
                    data += conn.recv(4096)
                key = ""
                for line in data.decode().split("\r\n"):
                    if line.lower().startswith("sec-websocket-key:"):
                        key = line.split(":", 1)[1].strip()
                accept = base64.b64encode(
                    hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()
                ).decode()
                conn.sendall(
                    (
                        "HTTP/1.1 101 Switching Protocols\r\n"
                        "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                        f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                    ).encode()
                )
                # Read a masked client text frame.
                hdr = conn.recv(2)
                n = hdr[1] & 0x7F
                if n == 126:
                    n = struct.unpack(">H", conn.recv(2))[0]
                mask = conn.recv(4)
                payload = conn.recv(n)
                clear = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
                # Send a ping then an unmasked echo frame.
                conn.sendall(bytes([0x89, 2]) + b"hi")
                conn.sendall(bytes([0x81, len(clear)]) + clear)
                # Consume pong.
                pong = conn.recv(2)
                if not (pong and pong[0] & 0x0F == 0xA):
                    raise AssertionError("expected pong")
        except Exception as e:  # pragma: no cover - surfaced in test
            self.error = e
        finally:
            try:
                self.sock.close()
            except OSError:
                pass


class WebSocketTest(unittest.TestCase):
    def test_handshake_masking_ping_and_echo(self):
        srv = _WSFakeServer()
        srv.start()
        ws = browser._WS(f"ws://127.0.0.1:{srv.port}/session", timeout=3)
        try:
            ws.send_text("hello")
            self.assertEqual(ws.recv(timeout=3), "hello")
        finally:
            ws.close()
        srv.join(timeout=2)
        self.assertIsNone(srv.error)


class FakeClient:
    port = 9999

    def __init__(self):
        self.pages = [
            {"id": "t1", "url": "https://example.test/", "title": "Example"},
        ]
        self.calls = []
        self.eval_result = {"url": "https://example.test/", "title": "Example", "elements": [], "text": "hello"}
        self.closed = []

    def tabs(self, titles=False):
        return [dict(t) for t in self.pages]

    def create_tab(self, url=None):
        self.calls.append(("create_tab", url))
        tid = f"t{len(self.pages) + 1}"
        self.pages.append({"id": tid, "url": url or "about:blank", "title": "New"})
        return tid

    def navigate(self, tab, url):
        self.calls.append(("navigate", tab, url))
        for t in self.pages:
            if t["id"] == tab:
                t["url"] = url
                t["title"] = "Navigated"
                return {"url": url, "title": "Navigated", "ready": "complete"}
        raise browser.BrowserError("tab_not_found", tab)

    def wait_ready(self, tab, timeout=8.0, settle=0.0, until=None):
        for t in self.pages:
            if t["id"] == tab:
                return {"url": t["url"], "title": t["title"], "ready": "complete"}
        return {"url": "", "title": "", "ready": "complete"}

    def evaluate(self, tab, expr):
        self.calls.append(("evaluate", tab, expr))
        if "const text =" in expr:
            return {"ok": True, "typed": {"ref": "@e1", "value": "hi", "submitted": False}, "before_url": "https://example.test/"}
        if "el.click()" in expr:
            return {"ok": True, "clicked": {"ref": "@e1", "name": "Go"}, "before_url": "https://example.test/"}
        return dict(self.eval_result)

    def close_tab(self, tab):
        self.closed.append(tab)
        self.pages = [t for t in self.pages if t["id"] != tab]


class ActionTest(unittest.TestCase):
    def setUp(self):
        self.client = FakeClient()
        self.port = 9999
        browser._CURRENT.clear()
        self.patches = [
            mock.patch.object(browser, "_client", return_value=self.client),
            mock.patch.object(browser, "_port", return_value=self.port),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        browser._CURRENT.clear()

    def test_tabs_and_open_navigate_current(self):
        r = browser.run({"action": "tabs"})
        self.assertTrue(r["ok"])
        self.assertEqual(r["data"]["current"], "t1")
        r = browser.run({"action": "open", "url": "https://other.test"})
        self.assertTrue(r["ok"])
        self.assertEqual(r["data"]["tab"], "t1")
        self.assertFalse(r["data"]["created"])
        self.assertEqual(r["data"]["title"], "Navigated")

    def test_open_new_tab(self):
        r = browser.run({"action": "open", "url": "https://new.test", "new_tab": True})
        self.assertTrue(r["ok"])
        self.assertTrue(r["data"]["created"])
        self.assertEqual(r["data"]["tab"], "t2")
        self.assertEqual(browser._CURRENT[self.port], "t2")

    def test_snapshot_returns_tab_and_caps_elements(self):
        self.client.eval_result["elements"] = [{"ref": f"@e{i}"} for i in range(1, 120)]
        r = browser.run({"action": "snapshot"})
        self.assertTrue(r["ok"])
        self.assertEqual(r["data"]["tab"], "t1")
        self.assertEqual(len(r["data"]["elements"]), browser.MAX_ELEMENTS)

    def test_click_stale_ref_is_error(self):
        orig = self.client.evaluate

        def eval_stale(tab, expr):
            if "el.click()" in expr:  # the click expression
                return {"ok": False, "error": "stale or unknown ref; call snapshot again"}
            return orig(tab, expr)

        self.client.evaluate = eval_stale
        r = browser.run({"action": "click", "ref": "@e9"})
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "bad_ref")

    def test_type_requires_ref_and_text(self):
        r = browser.run({"action": "type", "ref": "@e1"})
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "bad_request")
        r = browser.run({"action": "type", "ref": "@e1", "text": "hi"})
        self.assertTrue(r["ok"])
        self.assertEqual(r["data"]["typed"]["value"], "hi")

    def test_close_current_switches_current(self):
        self.client.pages.append({"id": "t2", "url": "https://two.test", "title": "Two"})
        browser._CURRENT[self.port] = "t2"
        r = browser.run({"action": "close"})
        self.assertTrue(r["ok"])
        self.assertEqual(r["data"]["closed"], "t2")
        self.assertEqual(r["data"]["current"], "t1")

    def test_unknown_action_and_missing_tab(self):
        r = browser.run({"action": "dance"})
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "bad_request")
        r = browser.run({"action": "snapshot", "tab": "nope"})
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "tab_not_found")


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


@unittest.skipUnless(os.environ.get("TSURO_LIVE_BROWSER_TESTS") == "1", "set TSURO_LIVE_BROWSER_TESTS=1")
class LiveBrowserTest(unittest.TestCase):
    """End-to-end DOM actions against headless Zen (BiDi) and Chrome (CDP)."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name) / "www"
        root.mkdir()
        (root / "index.html").write_text(
            "<!doctype html><html><head><title>Tsuro Home</title></head><body>"
            "<h1>Welcome</h1><a href='/page2.html'>Go to page two</a>"
            "<form action='/page2.html' method='get'>"
            "<input name='q' placeholder='Search here'><button type='submit'>Search</button></form>"
            "<label for='cb'>Accept</label><input id='cb' type='checkbox'>"
            "<select id='sel'><option value='a'>Alpha</option><option value='b'>Beta</option></select>"
            "<script>document.getElementById('cb').addEventListener('change',()=>{"
            "document.title='Checked '+document.getElementById('cb').checked});</script>"
            "</body></html>"
        )
        (root / "page2.html").write_text(
            "<!doctype html><html><head><title>Page Two</title></head><body>"
            "<h1>Second page</h1><p id='q'></p><script>"
            "document.getElementById('q').textContent=location.search;</script></body></html>"
        )
        handler = lambda *a, **kw: _QuietHandler(*a, directory=str(root), **kw)  # noqa: E731
        cls.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        cls.http_port = cls.httpd.server_address[1]
        cls.http_thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.http_thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.tmp.cleanup()

    def _start(self, kind, port):
        profile = tempfile.mkdtemp(prefix=f"tsuro-browser-{kind}-")
        if kind == "zen":
            cmd = [
                "zen", "--headless", "--no-remote", "--profile", profile,
                "--remote-debugging-port", str(port), "about:blank",
            ]
        else:
            cmd = [
                "google-chrome", "--headless=new", "--no-sandbox", "--disable-gpu",
                "--no-first-run", f"--user-data-dir={profile}",
                f"--remote-debugging-port={port}", "about:blank",
            ]
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if browser._port_open(port):
                return proc
            time.sleep(0.1)
        proc.kill()
        self.skipTest(f"{kind} did not open DevTools port {port}")

    def _flow(self, kind, port):
        browser._drop_clients()
        proc = self._start(kind, port)
        old_port = os.environ.get("TSURO_BROWSER_PORT")
        os.environ["TSURO_BROWSER_PORT"] = str(port)
        try:
            time.sleep(0.5)
            base = f"http://127.0.0.1:{self.http_port}"
            r = browser.run({"action": "open", "url": f"{base}/index.html"})
            self.assertTrue(r["ok"], r)
            self.assertEqual(r["data"]["title"], "Tsuro Home")

            snap = browser.run({"action": "snapshot"})
            self.assertTrue(snap["ok"], snap)
            els = snap["data"]["elements"]
            by_name = {e["name"]: e for e in els}
            self.assertIn("Go to page two", by_name)
            self.assertIn("Search here", by_name)
            self.assertEqual(by_name["Accept"]["type"], "checkbox")
            self.assertIn("Welcome", snap["data"]["text"])

            r = browser.run({
                "action": "type", "ref": by_name["Search here"]["ref"],
                "text": "hello world", "submit": True,
            })
            self.assertTrue(r["ok"], r)
            self.assertEqual(r["data"]["title"], "Page Two")
            r = browser.run({"action": "eval", "script": "location.search"})
            self.assertEqual(r["data"]["value"], "?q=hello+world")

            r = browser.run({"action": "back"})
            self.assertTrue(r["ok"], r)
            self.assertEqual(r["data"]["title"], "Tsuro Home")
            snap = browser.run({"action": "snapshot"})
            by_name = {e["name"]: e for e in snap["data"]["elements"]}
            r = browser.run({"action": "click", "ref": by_name["Accept"]["ref"]})
            self.assertTrue(r["ok"], r)
            self.assertEqual(r["data"]["title"], "Checked true")

            r = browser.run({"action": "type", "ref": by_name["sel"]["ref"], "text": "Beta"})
            self.assertTrue(r["ok"], r)
            r = browser.run({"action": "eval", "script": "document.getElementById('sel').value"})
            self.assertEqual(r["data"]["value"], "b")

            r = browser.run({"action": "open", "url": f"{base}/page2.html", "new_tab": True})
            self.assertTrue(r["ok"], r)
            self.assertTrue(r["data"]["created"])
            tabs = browser.run({"action": "tabs"})
            self.assertTrue(any(t["title"] == "Page Two" for t in tabs["data"]["tabs"]))
            r = browser.run({"action": "close"})
            self.assertTrue(r["ok"], r)
        finally:
            if old_port is None:
                os.environ.pop("TSURO_BROWSER_PORT", None)
            else:
                os.environ["TSURO_BROWSER_PORT"] = old_port
            browser._drop_clients()
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()

    def test_zen_bidi(self):
        if not (Path.home() / ".local/bin/zen").exists() and not any(
            (Path(p) / "zen").exists() for p in os.environ.get("PATH", "").split(os.pathsep)
        ):
            self.skipTest("zen not installed")
        self._flow("zen", 9351)

    def test_chrome_cdp(self):
        import shutil
        if not shutil.which("google-chrome"):
            self.skipTest("google-chrome not installed")
        self._flow("chrome", 9352)


if __name__ == "__main__":
    unittest.main()
