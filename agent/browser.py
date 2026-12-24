"""Browser control over the browser's own DevTools protocol — no screenshots.

Two transports behind one tool:
  * Firefox/Zen: WebDriver BiDi over ws://127.0.0.1:<port>/session.
  * Chrome/Chromium: DevTools Protocol (CDP), targets from HTTP /json/list.

The browser must be running with `--remote-debugging-port=<port>` (`launch`
starts one). All DOM work is JavaScript evaluated in the page: `snapshot`
returns visible text plus interactive elements as `@eN` refs; `click`/`type`
act on those refs. Refs are per-snapshot, like `ui`. Screenshots (`see`)
stay the fallback for canvas/video, captchas and sites that reject
synthetic clicks.

No third-party dependencies: ships a small RFC6455 websocket client.
"""

import base64
import atexit
import json
import os
import shutil
import socket
import struct
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

DEFAULT_PORT = 9222
HTTP_TIMEOUT = 1.2
WS_TIMEOUT = 15.0
READY_TIMEOUT = 8.0  # wait for a page to load and hydrate
CONTENT_GRACE_S = 2.0  # loaded but no title/text: accept it after this
LAUNCH_TIMEOUT = 10.0
EVAL_CAP = 6000  # eval results larger than this are truncated
MAX_ELEMENTS = 80  # refs per snapshot
MAX_TEXT = 1500  # visible text per snapshot


class BrowserError(Exception):
    def __init__(self, code, message, hint=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint

    def as_json(self):
        out = {"code": self.code, "message": self.message}
        if self.hint:
            out["hint"] = self.hint
        return out


def _err(code, message, hint=None):
    return {"ok": False, "error": BrowserError(code, message, hint).as_json()}


# ---- minimal RFC6455 websocket client (text frames, ping/pong, fragmentation) ----


class _WS:
    def __init__(self, url, timeout=5.0):
        u = urllib.parse.urlparse(url)
        if u.scheme != "ws":
            raise BrowserError("browser_bad_url", f"unsupported websocket url: {url}")
        self.sock = socket.create_connection((u.hostname, u.port), timeout=timeout)
        try:
            key = base64.b64encode(os.urandom(16)).decode()
            path = u.path or "/"
            if u.query:
                path += "?" + u.query
            req = (
                f"GET {path} HTTP/1.1\r\n"
                f"Host: {u.hostname}:{u.port}\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\n"
                "Sec-WebSocket-Version: 13\r\n\r\n"
            )
            self.sock.sendall(req.encode())
            buf = b""
            while b"\r\n\r\n" not in buf:
                chunk = self.sock.recv(4096)
                if not chunk:
                    raise BrowserError("browser_handshake_failed", "websocket closed during handshake")
                buf += chunk
            head, self._buf = buf.split(b"\r\n\r\n", 1)
            first = head.split(b"\r\n", 1)[0]
            if b" 101 " not in first:
                raise BrowserError(
                    "browser_handshake_failed",
                    f"websocket upgrade rejected: {first.decode('latin1', 'replace')}",
                )
        except Exception:
            try:
                self.sock.close()
            except OSError:
                pass
            raise

    def _send_frame(self, opcode, payload):
        mask = os.urandom(4)
        n = len(payload)
        hdr = bytearray([0x80 | opcode])
        if n < 126:
            hdr.append(0x80 | n)
        elif n < 65536:
            hdr.append(0x80 | 126)
            hdr += struct.pack(">H", n)
        else:
            hdr.append(0x80 | 127)
            hdr += struct.pack(">Q", n)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        self.sock.sendall(bytes(hdr) + mask + masked)

    def send_text(self, text):
        self._send_frame(0x1, text.encode("utf-8"))

    def _read_exact(self, n):
        while len(self._buf) < n:
            chunk = self.sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise ConnectionError("websocket closed")
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def recv(self, timeout=WS_TIMEOUT):
        self.sock.settimeout(timeout)
        chunks = []
        msg_op = None
        while True:
            h = self._read_exact(2)
            fin = bool(h[0] & 0x80)
            op = h[0] & 0x0F
            masked = bool(h[1] & 0x80)
            n = h[1] & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._read_exact(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._read_exact(8))[0]
            mask = self._read_exact(4) if masked else None
            payload = self._read_exact(n)
            if mask:
                payload = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
            if op == 0x9:  # ping
                self._send_frame(0xA, payload)
                continue
            if op == 0xA:  # pong
                continue
            if op == 0x8:  # close
                raise ConnectionError("websocket closed by peer")
            if op in (0x1, 0x2):
                msg_op = op
                chunks = [payload]
            elif op == 0x0:
                if msg_op is None:
                    raise ConnectionError("unexpected websocket continuation")
                chunks.append(payload)
            else:
                continue
            if fin:
                data = b"".join(chunks)
                if msg_op == 0x1:
                    return data.decode("utf-8", "replace")
                return data

    def close(self):
        try:
            self._send_frame(0x8, b"")
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


# ---- shared helpers ----


def _opener():
    # Never send localhost devtools requests through an HTTP proxy.
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _http_json(port, path, timeout=HTTP_TIMEOUT):
    with _opener().open(f"http://127.0.0.1:{port}{path}", timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _port_open(port, timeout=0.25):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


def _js_wrap(expr):
    """Run a JS expression/statement string, return its value as a JSON string."""
    return (
        "(async () => { try {"
        f" const __v = await eval({json.dumps(expr)});"
        " return JSON.stringify(__v === undefined ? null : __v);"
        " } catch (e) {"
        " return JSON.stringify({__tsuro_error: String((e && e.stack) || e).slice(0, 2000)});"
        " } })()"
    )


def _decode_js_result(text):
    if not isinstance(text, str):
        return text
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        return text
    if isinstance(value, dict) and "__tsuro_error" in value:
        raise BrowserError("js_error", str(value["__tsuro_error"])[:500])
    return value


def _cap_value(value):
    try:
        encoded = json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        encoded = json.dumps(str(value))
    if len(encoded) <= EVAL_CAP:
        return value
    return {"truncated": True, "length": len(encoded), "preview": encoded[:EVAL_CAP] + "…"}


# ---- page readiness: one poll loop for both clients ----

_READY_INFO_JS = (
    "({url: location.href, title: document.title, ready: document.readyState,"
    " textlen: document.body ? (document.body.innerText || '').trim().length : 0})"
)


def _content_ready(info):
    """Loaded and hydrated: title + visible text (internal pages exempt)."""
    if not isinstance(info, dict) or info.get("ready") != "complete":
        return False
    if str(info.get("url") or "").startswith(("about:", "data:", "view-source:", "chrome://", "edge://")):
        return True
    return bool(str(info.get("title") or "").strip()) and int(info.get("textlen") or 0) > 0


def _poll_page(evaluate, timeout, until=None, settle=0.0):
    """Poll _READY_INFO_JS through `evaluate(expr)` until `until(info)` passes.

    `until` defaults to `_content_ready`: readyState complete AND hydrated, so
    client-rendered pages (SPA results) are not reported half-built. A page
    that is complete but never satisfies `until` (no title/text at all) is
    accepted after CONTENT_GRACE_S instead of blocking the full timeout.
    """
    if settle:
        time.sleep(settle)
    until = until or _content_ready
    deadline = time.monotonic() + timeout
    loaded_at = None
    info = None
    while True:
        try:
            info = evaluate(_READY_INFO_JS)
        except BrowserError:
            info, loaded_at = None, None
        if isinstance(info, dict):
            if until(info):
                return info
            if info.get("ready") == "complete":
                if loaded_at is None:
                    loaded_at = time.monotonic()
                elif time.monotonic() - loaded_at >= CONTENT_GRACE_S:
                    return info
            else:
                loaded_at = None
        if time.monotonic() >= deadline:
            return info if isinstance(info, dict) else {"url": "", "title": "", "ready": "?"}
        time.sleep(0.12)


# ---- keys: one table for both protocols ----
# name -> (cdp key, cdp code, virtual-key code, WebDriver raw char)

_KEYS = {
    "enter": ("Enter", "Enter", 13, "\ue007"), "return": ("Enter", "Enter", 13, "\ue007"),
    "tab": ("Tab", "Tab", 9, "\ue004"), "backspace": ("Backspace", "Backspace", 8, "\ue003"),
    "escape": ("Escape", "Escape", 27, "\ue00c"), "esc": ("Escape", "Escape", 27, "\ue00c"),
    "delete": ("Delete", "Delete", 46, "\ue017"),
    " ": (" ", "Space", 32, "\ue00d"), "space": (" ", "Space", 32, "\ue00d"),
    "arrowleft": ("ArrowLeft", "ArrowLeft", 37, "\ue012"), "arrowup": ("ArrowUp", "ArrowUp", 38, "\ue013"),
    "arrowright": ("ArrowRight", "ArrowRight", 39, "\ue014"), "arrowdown": ("ArrowDown", "ArrowDown", 40, "\ue015"),
    "pageup": ("PageUp", "PageUp", 33, "\ue00e"), "pagedown": ("PageDown", "PageDown", 34, "\ue00f"),
    "home": ("Home", "Home", 36, "\ue011"), "end": ("End", "End", 35, "\ue010"),
    "insert": ("Insert", "Insert", 45, "\ue016"),
}
_MODS = {  # modifier -> (CDP modifier bit, WebDriver raw char)
    "ctrl": (2, "\ue009"), "control": (2, "\ue009"), "alt": (1, "\ue00a"),
    "shift": (8, "\ue008"), "meta": (4, "\ue03d"), "cmd": (4, "\ue03d"),
    "command": (4, "\ue03d"), "super": (4, "\ue03d"),
}


def _parse_combo(keys):
    """'ctrl+shift+Tab' -> (['ctrl', 'shift'], 'Tab')."""
    parts = [p.strip() for p in str(keys or "").split("+") if p.strip()]
    if not parts:
        raise BrowserError("bad_request", "keys is required (e.g. Enter, ctrl+a)")
    mods = [p.lower() for p in parts[:-1]]
    bad = [m for m in mods if m not in _MODS]
    if bad:
        raise BrowserError("bad_request", f"unknown modifier(s): {', '.join(bad)}")
    return mods, parts[-1]


def _key_char(key):
    """One key name/char to its WebDriver raw-key code (chars pass through)."""
    entry = _KEYS.get(key.lower())
    if entry:
        return entry[3]
    if len(key) != 1:
        raise BrowserError("bad_request", f"unsupported key: {key!r}")
    return key


def _cdp_key_event(mods, key, down):
    bits = 0
    for m in mods:
        bits |= _MODS[m][0]
    params = {"modifiers": bits}
    entry = _KEYS.get(key.lower())
    if entry:
        name, code, vk, _ = entry
        params.update({"key": name, "code": code,
                       "windowsVirtualKeyCode": vk, "nativeVirtualKeyCode": vk})
        if down and name == "Enter":
            params["text"] = "\r"
        elif down and name == " ":
            params["text"] = " "
    elif len(key) == 1:
        params["key"] = key
        if key.isalnum():
            params["code"] = ("Key" if key.isalpha() else "Digit") + key.upper()
            params["windowsVirtualKeyCode"] = params["nativeVirtualKeyCode"] = ord(key.upper())
        if down and not bits & (1 | 2 | 4):  # plain and shifted keys type text
            params["text"] = key.upper() if key.isalpha() and bits & 8 else key
    else:
        raise BrowserError("bad_request", f"unsupported key: {key!r}")
    if down:
        params["type"] = "keyDown" if "text" in params else "rawKeyDown"
    else:
        params.pop("text", None)
        params["type"] = "keyUp"
    return params


# ---- page JS ----

_JS_SNAPSHOT = r"""
(() => {
  const isVisible = (el) => {
    const cs = getComputedStyle(el);
    if (cs.display === 'none' || cs.visibility === 'hidden' || cs.opacity === '0') return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  const sel = 'a[href],button,input:not([type="hidden"]),textarea,select,summary,'
    + '[role="button"],[role="link"],[role="textbox"],[role="combobox"],[role="checkbox"],'
    + '[role="radio"],[role="tab"],[role="menuitem"],[contenteditable=""],[contenteditable="true"],[onclick]';
  document.querySelectorAll('[data-tsuro-ref]').forEach((e) => e.removeAttribute('data-tsuro-ref'));
  const all = Array.from(document.querySelectorAll(sel)).filter((el) => {
    if (el.disabled) return false;
    if (el.closest('[aria-hidden="true"]')) return false;
    return isVisible(el);
  });
  const vw = window.innerWidth || 0, vh = window.innerHeight || 0;
  const inView = (el) => {
    const r = el.getBoundingClientRect();
    return r.bottom > 0 && r.top < vh && r.right > 0 && r.left < vw;
  };
  const ordered = all.filter(inView).concat(all.filter((el) => !inView(el)));
  const seen = new Set();
  const elements = [];
  for (const el of ordered) {
    if (seen.has(el)) continue;
    seen.add(el);
    if (elements.length >= __MAX_EL__) break;
    const tag = el.tagName.toLowerCase();
    let role = el.getAttribute('role');
    if (!role) {
      const typeRole = (tag === 'input')
        ? ((el.type === 'checkbox' || el.type === 'radio') ? el.type
           : ((el.type === 'submit' || el.type === 'button' || el.type === 'reset') ? 'button' : 'textbox'))
        : null;
      role = ({a: 'link', button: 'button', input: typeRole, textarea: 'textbox', select: 'combobox', summary: 'button'})[tag]
        || (el.isContentEditable ? 'textbox' : tag);
    }
    let name = el.getAttribute('aria-label') || el.getAttribute('placeholder')
      || el.getAttribute('title') || el.getAttribute('alt') || '';
    if (!name) {
      let label = el.closest('label');
      if (!label && el.id) {
        try { label = document.querySelector('label[for="' + CSS.escape(el.id) + '"]'); } catch (e) {}
      }
      if (label) name = (label.innerText || label.textContent || '').replace(/\s+/g, ' ').trim();
    }
    if (!name && (tag === 'input' || tag === 'textarea' || tag === 'select'))
      name = el.getAttribute('name') || el.id || '';
    if (!name && tag === 'input' && (el.type === 'submit' || el.type === 'button' || el.type === 'reset'))
      name = el.value || '';
    if (!name) name = (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
    if (!name && tag === 'input') name = el.type || 'input';
    name = name.replace(/\s+/g, ' ').trim().slice(0, 80);
    if (!name && tag === 'a') continue;
    const ref = '@e' + (elements.length + 1);
    el.setAttribute('data-tsuro-ref', ref);
    const item = {ref, role, name, tag};
    if (tag === 'input' || tag === 'textarea' || tag === 'select') {
      if (tag === 'input' && el.type) item.type = el.type;
      const isToggle = tag === 'input' && (el.type === 'checkbox' || el.type === 'radio');
      if (isToggle) item.checked = !!el.checked;
      if (el.value && !isToggle && !['button', 'submit', 'reset', 'file'].includes(el.type))
        item.value = el.type === 'password' ? '•••' : String(el.value).slice(0, 60);
    }
    if (tag === 'a') {
      const href = el.getAttribute('href');
      if (href) {
        try { item.href = new URL(href, location.href).href.slice(0, 140); } catch (e) {}
      }
    }
    elements.push(item);
  }
  let text = document.body ? (document.body.innerText || '') : '';
  text = text.replace(/\n{3,}/g, '\n\n').replace(/[ \t]{2,}/g, ' ').trim();
  let truncatedText = false;
  if (text.length > __MAX_TEXT__) { text = text.slice(0, __MAX_TEXT__) + '…'; truncatedText = true; }
  return {url: location.href, title: document.title, elements, text,
          truncated: elements.length >= __MAX_EL__ || truncatedText};
})()
""".replace("__MAX_EL__", str(MAX_ELEMENTS)).replace("__MAX_TEXT__", str(MAX_TEXT))

# Click/type report the element they hit; names here are best-effort —
# snapshot is the source of truth for finding elements.

_JS_CLICK = r"""
(() => {
  const el = document.querySelector('[data-tsuro-ref="' + __REF__ + '"]');
  if (!el) return {ok: false, error: 'stale or unknown ref; call snapshot again'};
  const tag = el.tagName.toLowerCase();
  const name = (el.getAttribute('aria-label') || el.getAttribute('title')
    || el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 80);
  const before = location.href;
  try { el.scrollIntoView({block: 'center', inline: 'center'}); } catch (e) {}
  try { el.focus({preventScroll: true}); } catch (e) {}
  const r = el.getBoundingClientRect();
  const base = {bubbles: true, cancelable: true, view: window,
    clientX: r.left + r.width / 2, clientY: r.top + r.height / 2, button: 0};
  try { el.dispatchEvent(new PointerEvent('pointerdown', Object.assign({pointerId: 1, pointerType: 'mouse'}, base))); } catch (e) {}
  el.dispatchEvent(new MouseEvent('mousedown', base));
  try { el.dispatchEvent(new PointerEvent('pointerup', Object.assign({pointerId: 1, pointerType: 'mouse'}, base))); } catch (e) {}
  el.dispatchEvent(new MouseEvent('mouseup', base));
  if (tag !== 'select') el.click(); else el.focus();
  return {ok: true, clicked: {ref: __REF__, role: el.getAttribute('role') || tag, name, tag}, before_url: before};
})()
"""

_JS_TYPE = r"""
(() => {
  const el = document.querySelector('[data-tsuro-ref="' + __REF__ + '"]');
  if (!el) return {ok: false, error: 'stale or unknown ref; call snapshot again'};
  const tag = el.tagName.toLowerCase();
  const text = __TEXT__;
  const name = (el.getAttribute('aria-label') || el.getAttribute('placeholder')
    || el.getAttribute('title') || el.innerText || el.textContent || '')
    .replace(/\s+/g, ' ').trim().slice(0, 80);
  const out = {ref: __REF__, tag, name};
  try { el.scrollIntoView({block: 'center', inline: 'center'}); } catch (e) {}
  try { el.focus({preventScroll: true}); } catch (e) {}
  if (tag === 'select') {
    const opts = Array.from(el.options || []);
    const target = opts.find((o) => o.value === text)
      || opts.find((o) => (o.textContent || '').trim().toLowerCase() === String(text).trim().toLowerCase())
      || opts.find((o) => (o.textContent || '').toLowerCase().includes(String(text).toLowerCase()));
    if (!target) {
      return {ok: false, error: 'no option matching "' + String(text).slice(0, 60) + '"',
        options: opts.slice(0, 12).map((o) => ({value: o.value, text: (o.textContent || '').trim().slice(0, 60)}))};
    }
    const setter = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value')?.set;
    if (setter) setter.call(el, target.value); else el.value = target.value;
  } else if (el.isContentEditable) {
    el.textContent = text;
    out.editable = true;
  } else if (tag === 'input' || tag === 'textarea') {
    const proto = tag === 'textarea' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
    const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
    if (setter) setter.call(el, text); else el.value = text;
  } else {
    return {ok: false, error: 'element is not typeable; use click instead'};
  }
  el.dispatchEvent(new Event('input', {bubbles: true}));
  el.dispatchEvent(new Event('change', {bubbles: true}));
  out.value = (tag === 'input' && el.type === 'password') ? '•••' : String(text).slice(0, 80);
  let submitted = false;
  if (__SUBMIT__) {
    if (el.form) {
      if (typeof el.form.requestSubmit === 'function') el.form.requestSubmit();
      else el.form.submit();
      submitted = true;
    } else if (tag === 'input' || tag === 'textarea') {
      el.dispatchEvent(new KeyboardEvent('keydown', {key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true, cancelable: true}));
      el.dispatchEvent(new KeyboardEvent('keyup', {key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true, cancelable: true}));
      submitted = true;
    }
  }
  out.submitted = submitted;
  return {ok: true, typed: out, before_url: location.href};
})()
"""


def _click_expr(ref):
    return _JS_CLICK.replace("__REF__", json.dumps(str(ref)))


def _type_expr(ref, text, submit):
    return (
        _JS_TYPE.replace("__REF__", json.dumps(str(ref)))
        .replace("__TEXT__", json.dumps(str(text)))
        .replace("__SUBMIT__", "true" if submit else "false")
    )


def _normalize_url(url):
    s = str(url or "").strip()
    if not s:
        raise BrowserError("bad_request", "url is required")
    if "://" not in s and not s.startswith(("about:", "data:", "file:", "chrome:", "view-source:")):
        s = "https://" + s
    return s


# ---- WebDriver BiDi client (Firefox / Zen) ----


class _BiDiClient:
    def __init__(self, port):
        self.port = port
        self.ws = _WS(f"ws://127.0.0.1:{port}/session", timeout=5.0)
        self._id = 0
        self._call_raw("session.new", {"capabilities": {}})

    def _call_raw(self, method, params, timeout=WS_TIMEOUT):
        deadline = time.monotonic() + timeout
        try:
            self._id += 1
            mid = self._id
            self.ws.send_text(json.dumps({"id": mid, "method": method, "params": params}))
            while True:
                left = max(0.05, deadline - time.monotonic())
                raw = self.ws.recv(timeout=left)
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if msg.get("id") != mid:
                    continue  # events interleave with command responses
                if msg.get("type") == "error":
                    err = msg.get("error") or {}
                    raise BrowserError(
                        "browser_protocol_error",
                        f"{err.get('error', 'error')}: {err.get('message', '')}"[:500],
                    )
                return msg.get("result") or {}
        except (ConnectionError, socket.timeout, TimeoutError, OSError) as e:
            raise BrowserError(
                "browser_connection_error",
                f"BiDi {method} failed: {type(e).__name__}: {e}",
                "relaunch the browser with --remote-debugging-port or fall back to see",
            ) from e

    def close(self):
        try:
            self.ws.close()
        except OSError:
            pass

    def tabs(self, titles=False):
        contexts = self._call_raw("browsingContext.getTree", {}).get("contexts", [])
        tabs = [{"id": c.get("context"), "url": c.get("url") or "", "title": ""}
                for c in contexts if not c.get("parent")]
        if titles:
            for t in tabs:
                try:
                    info = self.evaluate(t["id"], _READY_INFO_JS)
                except BrowserError:
                    continue
                if isinstance(info, dict):
                    t["url"] = info.get("url") or t["url"]
                    t["title"] = info.get("title") or ""
        return tabs

    def evaluate(self, tab, expr):
        r = self._call_raw(
            "script.evaluate",
            {
                "expression": _js_wrap(expr),
                "target": {"context": tab},
                "awaitPromise": True,
                "resultOwnership": "none",
            },
        )
        if r.get("type") == "exception":
            raise BrowserError("js_error", str(r.get("exceptionDetails") or r)[:500])
        remote = r.get("result") or {}
        return _decode_js_result(remote.get("value")) if remote.get("type") == "string" else remote.get("value")

    def wait_ready(self, tab, timeout=READY_TIMEOUT, settle=0.0, until=None):
        return _poll_page(lambda expr: self.evaluate(tab, expr), timeout, until, settle)

    def create_tab(self, url=None):
        tab = self._call_raw("browsingContext.create", {"type": "tab"}).get("context")
        if url:
            self.navigate(tab, url)
        return tab

    def navigate(self, tab, url):
        # "interactive" returns at dom-ready; our poll handles the rest.
        self._call_raw(
            "browsingContext.navigate",
            {"context": tab, "url": url, "wait": "interactive"},
            timeout=READY_TIMEOUT + 5.0,
        )
        return self.wait_ready(tab, timeout=READY_TIMEOUT)

    def close_tab(self, tab):
        self._call_raw("browsingContext.close", {"context": tab})

    def _history(self, tab, delta):
        old = self.evaluate(tab, "location.href")
        self._call_raw("browsingContext.traverseHistory", {"context": tab, "delta": delta})
        # Wait for the URL to actually change; a no-op back/forward falls
        # through via the loaded-grace in _poll_page.
        return self.wait_ready(
            tab, timeout=4.0, settle=0.2,
            until=lambda i: _content_ready(i) and i.get("url") != old,
        )

    def back(self, tab):
        return self._history(tab, -1)

    def forward(self, tab):
        return self._history(tab, 1)

    def reload(self, tab):
        self._call_raw(
            "browsingContext.reload", {"context": tab, "wait": "interactive"},
            timeout=READY_TIMEOUT + 5.0,
        )
        return self.wait_ready(tab, timeout=READY_TIMEOUT, settle=0.2)

    def press(self, tab, keys):
        mods, key = _parse_combo(keys)
        char = _key_char(key)
        actions = [{"type": "keyDown", "value": _MODS[m][1]} for m in mods]
        actions += [{"type": "keyDown", "value": char}, {"type": "keyUp", "value": char}]
        actions += [{"type": "keyUp", "value": _MODS[m][1]} for m in reversed(mods)]
        self._call_raw(
            "input.performActions",
            {"context": tab, "actions": [{"type": "key", "id": "tsuro-keyboard", "actions": actions}]},
        )
        try:
            self._call_raw("input.releaseActions", {"context": tab})
        except BrowserError:
            pass


# ---- Chrome DevTools Protocol client ----


class _CDPConn:
    """One websocket to one CDP target; `call` matches responses by id."""

    def __init__(self, url):
        self.ws = _WS(url)
        self._id = 0

    def call(self, method, params=None, timeout=WS_TIMEOUT):
        self._id += 1
        mid = self._id
        self.ws.send_text(json.dumps({"id": mid, "method": method, "params": params or {}}))
        try:
            while True:
                msg = json.loads(self.ws.recv(timeout=timeout))
                if msg.get("id") != mid:
                    continue
                if "error" in msg:
                    err = msg["error"]
                    raise BrowserError(
                        "browser_protocol_error",
                        f"{err.get('code', '?')}: {err.get('message', '')}"[:500],
                    )
                return msg.get("result") or {}
        except (ConnectionError, socket.timeout, TimeoutError, OSError) as e:
            raise BrowserError(
                "browser_connection_error",
                f"CDP {method} failed: {type(e).__name__}: {e}",
                "relaunch the browser with --remote-debugging-port or fall back to see",
            ) from e

    def eval(self, expr):
        r = self.call(
            "Runtime.evaluate",
            {"expression": _js_wrap(expr), "awaitPromise": True, "returnByValue": True},
        )
        if r.get("exceptionDetails"):
            raise BrowserError("js_error", str(r["exceptionDetails"].get("text") or r["exceptionDetails"])[:500])
        res = r.get("result") or {}
        if res.get("subtype") == "error":
            raise BrowserError("js_error", str(res.get("description") or "JS error")[:500])
        return _decode_js_result(res.get("value"))

    def close(self):
        try:
            self.ws.close()
        except OSError:
            pass


class _CDPClient:
    def __init__(self, port):
        self.port = port
        ws_url = _http_json(port, "/json/version").get("webSocketDebuggerUrl")
        if not ws_url:
            raise BrowserError("browser_handshake_failed", "no webSocketDebuggerUrl in /json/version")
        self.conn = _CDPConn(ws_url)

    def close(self):
        self.conn.close()

    def tabs(self, titles=False):
        pages = _http_json(self.port, "/json/list")
        return [{"id": t.get("id"), "url": t.get("url") or "", "title": t.get("title") or ""}
                for t in pages if t.get("type") == "page"]

    def _page_conn(self, tab):
        for t in _http_json(self.port, "/json/list"):
            if t.get("id") == tab and t.get("webSocketDebuggerUrl"):
                return _CDPConn(t["webSocketDebuggerUrl"])
        raise BrowserError("tab_not_found", f"no page target {tab}", "call browser tabs")

    def evaluate(self, tab, expr):
        conn = self._page_conn(tab)
        try:
            return conn.eval(expr)
        finally:
            conn.close()

    def wait_ready(self, tab, timeout=READY_TIMEOUT, settle=0.0, until=None):
        conn = self._page_conn(tab)
        try:
            return _poll_page(conn.eval, timeout, until, settle)
        finally:
            conn.close()

    def create_tab(self, url=None):
        r = self.conn.call("Target.createTarget", {"url": url or "about:blank", "background": False})
        return r.get("targetId")

    def navigate(self, tab, url):
        conn = self._page_conn(tab)
        try:
            old = conn.eval("location.href")
            r = conn.call("Page.navigate", {"url": url})
            if r.get("errorText"):
                raise BrowserError("navigation_failed", f"{url}: {r['errorText']}")
            return _poll_page(
                conn.eval, timeout=READY_TIMEOUT, settle=0.15,
                until=lambda i: _content_ready(i) and i.get("url") != old,
            )
        finally:
            conn.close()

    def close_tab(self, tab):
        self.conn.call("Target.closeTarget", {"targetId": tab})

    def _history(self, tab, delta):
        conn = self._page_conn(tab)
        try:
            hist = conn.call("Page.getNavigationHistory")
            entries, idx = hist.get("entries") or [], hist.get("currentIndex", 0)
            target = idx + delta
            if not 0 <= target < len(entries):
                return conn.eval(_READY_INFO_JS)
            old = conn.eval("location.href")
            conn.call("Page.navigateToHistoryEntry", {"entryId": entries[target]["id"]})
            return _poll_page(
                conn.eval, timeout=4.0, settle=0.15,
                until=lambda i: _content_ready(i) and i.get("url") != old,
            )
        finally:
            conn.close()

    def back(self, tab):
        return self._history(tab, -1)

    def forward(self, tab):
        return self._history(tab, 1)

    def reload(self, tab):
        conn = self._page_conn(tab)
        try:
            conn.call("Page.reload", {})
            return _poll_page(conn.eval, timeout=READY_TIMEOUT, settle=0.2)
        finally:
            conn.close()

    def press(self, tab, keys):
        mods, key = _parse_combo(keys)
        conn = self._page_conn(tab)
        try:
            conn.call("Input.dispatchKeyEvent", _cdp_key_event(mods, key, down=True))
            conn.call("Input.dispatchKeyEvent", _cdp_key_event(mods, key, down=False))
        finally:
            conn.close()


# ---- client registry and tab state ----

_LOCK = threading.RLock()
_CLIENTS = {}
_CURRENT = {}


def _port():
    try:
        return int(os.environ.get("TSURO_BROWSER_PORT", str(DEFAULT_PORT)))
    except ValueError:
        return DEFAULT_PORT


def _drop_clients():
    with _LOCK:
        for c in list(_CLIENTS.values()):
            try:
                c.close()
            except Exception:
                pass
        _CLIENTS.clear()
        _CURRENT.clear()


atexit.register(_drop_clients)


def _client(port=None):
    port = int(port or _port())
    with _LOCK:
        if port in _CLIENTS:
            return _CLIENTS[port]
        # BiDi first: only Firefox-family serves /session. Chrome rejects the
        # handshake instantly. (Firefox also serves CDP-ish HTTP endpoints on
        # some versions, and its CDP is a deprecated partial shim — never
        # let it win the probe.)
        err = None
        for make in (_BiDiClient, _CDPClient):
            try:
                c = make(port)
                _CLIENTS[port] = c
                return c
            except Exception as e:
                err = e
        raise BrowserError(
            "browser_unavailable",
            f"no browser DevTools endpoint on 127.0.0.1:{port}: {err}",
            "launch a browser with --remote-debugging-port or fall back to see",
        )


def available():
    if _port_open(_port()):
        return True
    return any(shutil.which(b) for b in ("zen", "google-chrome", "chromium", "chromium-browser", "firefox"))


def _choose_binary(kind):
    names = {
        "zen": ["zen"],
        "chrome": ["google-chrome", "chromium", "chromium-browser"],
        "firefox": ["firefox"],
    }
    order = [kind] if kind and kind != "auto" else ["zen", "chrome", "firefox"]
    for k in order:
        for name in names.get(k, []):
            path = shutil.which(name)
            if path:
                return k, path
    raise BrowserError(
        "browser_missing",
        f"no browser binary found for {kind or 'auto'}",
        "install zen/google-chrome/firefox or use see",
    )


# ---- actions ----


def _pick_tab(tabs):
    """Last non-blank tab, else the last tab."""
    for t in reversed(tabs):
        u = t.get("url") or ""
        if u and not u.startswith(("about:blank", "about:newtab", "chrome://newtab", "edge://newtab")):
            return t["id"]
    return tabs[-1]["id"] if tabs else None


def _current_tab(client, tab_arg=None, tabs=None):
    """Resolve which tab an action targets: explicit arg > last used > best."""
    tabs = client.tabs() if tabs is None else tabs
    ids = [t["id"] for t in tabs]
    if tab_arg:
        if tab_arg not in ids:
            raise BrowserError("tab_not_found", f"no tab {tab_arg!r} is open", "call browser tabs")
        _CURRENT[client.port] = tab_arg
        return tab_arg
    if _CURRENT.get(client.port) in ids:
        return _CURRENT[client.port]
    if not tabs:
        raise BrowserError("no_tabs", "no open browser tabs", "use browser action=open url=...")
    pick = _pick_tab(tabs)
    _CURRENT[client.port] = pick
    return pick


def _page_result(tab, info, **extra):
    out = {"tab": tab, "url": (info or {}).get("url") or "", "title": (info or {}).get("title") or ""}
    out.update(extra)
    return out


def _launch(args):
    port = _port()
    url = _normalize_url(args["url"]) if args.get("url") else None
    if _port_open(port):
        # Already a debugging browser on this port: attach, don't launch.
        client = _client(port)
        if url:  # new tab: never hijack whatever the user is looking at
            return {"already_running": True, "port": port,
                    **_open(client, {"url": url, "new_tab": True})}
        tabs = client.tabs(titles=True)
        return {"already_running": True, "port": port, "tabs": tabs,
                "current": _current_tab(client, tabs=tabs)}

    kind, binary = _choose_binary(str(args.get("browser") or "auto").lower())
    cmd = [binary, f"--remote-debugging-port={port}"]
    if kind == "chrome":
        # Chrome refuses remote debugging on the default profile; use a
        # dedicated one (TSURO_CHROME_PROFILE overrides).
        profile = os.environ.get(
            "TSURO_CHROME_PROFILE",
            str(Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local" / "share"))) / "tsuro" / "chrome-profile"),
        )
        Path(profile).mkdir(parents=True, exist_ok=True)
        cmd += [f"--user-data-dir={profile}", "--no-first-run", "--no-default-browser-check"]
    else:  # zen / firefox
        # A second invocation with the default profile delegates to the
        # already-running instance and exits — nothing ever listens on the
        # port ("launcher exited 0"). A dedicated profile + --new-instance
        # starts a real second instance alongside the user's daily browser
        # (TSURO_ZEN_PROFILE / TSURO_FIREFOX_PROFILE override).
        env_key = f"TSURO_{kind.upper()}_PROFILE"
        profile = os.environ.get(
            env_key,
            str(Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local" / "share"))) / "tsuro" / f"{kind}-profile"),
        )
        Path(profile).mkdir(parents=True, exist_ok=True)
        cmd += ["--profile", profile, "--new-instance", "--no-remote"]
    proc = subprocess.Popen(
        cmd + [url or "about:blank"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    deadline = time.monotonic() + LAUNCH_TIMEOUT
    while not _port_open(port):
        if time.monotonic() >= deadline:
            code = proc.poll()
            raise BrowserError(
                "browser_debug_unavailable",
                f"launched {kind} but nothing listens on 127.0.0.1:{port}"
                + (f" (launcher exited {code})" if code is not None else ""),
                "tsuro launches its own profile, so your daily browser should not "
                "interfere; check the binary launches at all (run it manually), "
                "or fall back to see",
            )
        time.sleep(0.15)

    client = _client(port)
    tabs = []
    for _ in range(30):  # the first page can take a moment
        tabs = client.tabs()
        if tabs:
            break
        time.sleep(0.1)
    current = _pick_tab(tabs)
    info = {}
    if current:
        _CURRENT[port] = current
        info = client.wait_ready(current, timeout=3.0)
    return {
        "launched": kind,
        "port": port,
        "current": current,
        "url": info.get("url") or url or "",
        "title": info.get("title") or "",
        "tabs": client.tabs(titles=True) if current else [],
    }


def _open(client, args):
    url = _normalize_url(args.get("url"))
    tabs = client.tabs()
    ids = [t["id"] for t in tabs]
    explicit = args.get("tab")
    if explicit:
        if explicit not in ids:
            raise BrowserError("tab_not_found", f"no tab {explicit!r} is open", "call browser tabs")
        tab, created = explicit, False
    elif args.get("new_tab") or not ids:
        tab, created = client.create_tab(url), True
    else:
        cur = _CURRENT.get(client.port)
        tab, created = (cur if cur in ids else _pick_tab(tabs)), False
    _CURRENT[client.port] = tab
    info = client.wait_ready(tab, timeout=READY_TIMEOUT) if created else client.navigate(tab, url)
    return {"tab": tab, "created": created,
            "url": info.get("url") or url, "title": info.get("title") or ""}


def _run(args):
    action = args.get("action")
    if action == "launch":
        return _launch(args)
    client = _client()

    if action == "tabs":
        tabs = client.tabs(titles=True)
        return {"tabs": tabs, "current": _current_tab(client, tabs=tabs)}

    if action == "open":
        return _open(client, args)

    if action == "snapshot":
        tab = _current_tab(client, args.get("tab"))
        data = client.evaluate(tab, _JS_SNAPSHOT)
        if not isinstance(data, dict):
            data = {"text": str(data)[:MAX_TEXT]}
        data["elements"] = (data.get("elements") or [])[:MAX_ELEMENTS]
        data["text"] = str(data.get("text") or "")[:MAX_TEXT]
        data["url"] = data.get("url") or ""
        data["title"] = data.get("title") or ""
        data["tab"] = tab
        return data

    if action == "click":
        before = client.tabs()
        tab = _current_tab(client, args.get("tab"), tabs=before)
        ref = args.get("ref")
        if not ref:
            raise BrowserError("bad_request", "ref is required (from snapshot)")
        res = client.evaluate(tab, _click_expr(ref))
        if not (isinstance(res, dict) and res.get("ok")):
            err = res.get("error") if isinstance(res, dict) else res
            raise BrowserError("bad_ref", str(err) or "click failed",
                               "call browser action=snapshot for fresh refs")
        time.sleep(0.25)  # let link/form handlers start any navigation
        new = [t for t in client.tabs() if t["id"] not in {b["id"] for b in before}]
        if new:  # target=_blank: follow the opened tab
            tab = new[-1]["id"]
            _CURRENT[client.port] = tab
            return _page_result(tab, client.wait_ready(tab, timeout=4.0),
                                new_tab=True, clicked=res.get("clicked"))
        return _page_result(tab, client.wait_ready(tab, timeout=3.0), clicked=res.get("clicked"))

    if action == "type":
        tab = _current_tab(client, args.get("tab"))
        ref = args.get("ref")
        if not ref:
            raise BrowserError("bad_request", "ref is required (from snapshot)")
        if "text" not in args:
            raise BrowserError("bad_request", "text is required")
        res = client.evaluate(tab, _type_expr(ref, args["text"], bool(args.get("submit"))))
        if not (isinstance(res, dict) and res.get("ok")):
            hint = "call browser action=snapshot for fresh refs"
            if isinstance(res, dict) and res.get("options"):
                hint = "available options: " + json.dumps(res["options"], ensure_ascii=False)[:400]
            err = res.get("error") if isinstance(res, dict) else res
            raise BrowserError("bad_ref", str(err) or "type failed", hint)
        submitted = bool((res.get("typed") or {}).get("submitted"))
        info = client.wait_ready(
            tab, timeout=4.0 if submitted else 1.5, settle=0.25 if submitted else 0.0)
        return _page_result(tab, info, typed=res.get("typed"))

    if action == "press":
        tab = _current_tab(client, args.get("tab"))
        if not args.get("keys"):
            raise BrowserError("bad_request", "keys is required (e.g. Enter, ctrl+a)")
        client.press(tab, args["keys"])
        return _page_result(tab, client.wait_ready(tab, timeout=2.5, settle=0.15),
                            pressed=args["keys"])

    if action == "eval":
        tab = _current_tab(client, args.get("tab"))
        if args.get("script") is None:
            raise BrowserError("bad_request", "script is required")
        return {"tab": tab, "value": _cap_value(client.evaluate(tab, str(args["script"])))}

    if action in ("back", "forward"):
        tab = _current_tab(client, args.get("tab"))
        return _page_result(tab, getattr(client, action)(tab))

    if action == "reload":
        tab = _current_tab(client, args.get("tab"))
        return _page_result(tab, client.reload(tab))

    if action == "close":
        tab = args.get("tab") or _CURRENT.get(client.port) or _current_tab(client)
        client.close_tab(tab)
        if _CURRENT.get(client.port) == tab:
            _CURRENT.pop(client.port, None)
        remaining = client.tabs()
        if remaining:
            _CURRENT[client.port] = _pick_tab(remaining)
        return {"closed": tab, "current": _CURRENT.get(client.port),
                "tabs": [{"id": t["id"], "url": t.get("url") or ""} for t in remaining]}

    raise BrowserError(
        "bad_request",
        f"unknown browser action: {action!r}",
        "use launch|tabs|open|snapshot|click|type|press|eval|back|forward|reload|close",
    )


def run(args):
    """Tool entry point: always returns the harness result dict."""
    try:
        with _LOCK:
            return {"ok": True, "data": _run(args or {})}
    except BrowserError as e:
        if e.code in ("browser_connection_error", "browser_protocol_error", "browser_unavailable"):
            _drop_clients()
        return {"ok": False, "error": e.as_json()}
    except (ConnectionError, OSError, TimeoutError) as e:
        _drop_clients()
        return _err("browser_connection_error", f"{type(e).__name__}: {e}",
                    "relaunch the browser with --remote-debugging-port or fall back to see")
    except Exception as e:
        return _err("browser_failed", f"{type(e).__name__}: {e}", "fall back to see")
