"""Chat-completions client for the tsuro loop. One persistent connection, one session id per run."""

import json
import os
import time
import uuid
from pathlib import Path

import httpx


def _load_env_file():
    """Load repo-root .env into the environment. Real env vars take precedence."""
    path = Path(__file__).resolve().parent.parent / ".env"
    if not path.exists():
        return
    if path.stat().st_mode & 0o077:
        path.chmod(0o600)  # key material must never be group/world-readable
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip("'\"")
        if key and key not in os.environ:
            os.environ[key] = value


API_BASE = "https://opencode.ai/inference/go/openai/v1"
# deepseek-v4.1-flash is the fast default; gpt-6-luna is the tool+vision
# alternative. Switch live with /model in the TUI, or per-run with TSURO_MODEL.
DEFAULT_MODEL = "gpt-6-luna"
MODELS = {  # /model aliases -> endpoint ids (luna: verified default, fastest tool calls)
    "luna": "gpt-6-luna",
    "haiku": "claude-haiku-5-5",
    "kimi": "kimi-k3.2-flash",
    "ds": "deepseek-v4.1-flash-fast",
}
REQUEST_TIMEOUT = 120.0


def _api_base():
    """Overridable for offline loop tests (tests/mock_llm.py) and future providers."""
    return os.environ.get("TSURO_API_BASE", API_BASE)


def _caps_path():
    """Where per-model capability probes are cached (vision etc.)."""
    base = os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local" / "share"))
    d = Path(base) / "tsuro"
    d.mkdir(parents=True, exist_ok=True)
    return d / "caps.json"

# 1x1 red PNG — used by the vision capability probe.
_RED_PNG = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


class ApiError(Exception):
    pass


class LLM:
    def __init__(self):
        _load_env_file()
        self.api_key = os.environ.get("TSURO_API_KEY", "")
        if not self.api_key:
            raise ApiError(
                "TSURO_API_KEY is not set. Export it first: export TSURO_API_KEY=oc_sk_..."
            )
        self.model = os.environ.get("TSURO_MODEL", DEFAULT_MODEL)
        self.session = uuid.uuid4().hex
        self.last_latency = None
        self._vision = None
        self._client = httpx.Client(
            base_url=_api_base(),
            # both headers below are required by the inference service's protocol
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "User-Agent": "tsuro/0.1",
                "x-opencode-session": self.session,
            },
            timeout=REQUEST_TIMEOUT,
        )

    def chat(self, messages, tools):
        """One non-streaming chat-completions turn. Returns the assistant message."""
        payload = {"model": self.model, "messages": messages, "tools": tools, "stream": False}
        started = time.monotonic()
        try:
            resp = self._client.post("/chat/completions", json=payload)
        except httpx.HTTPError as e:
            raise ApiError(f"network error calling the LLM endpoint: {e}") from e
        self.last_latency = round(time.monotonic() - started, 2)
        if resp.status_code != 200:
            raise ApiError(f"LLM endpoint returned {resp.status_code}: {resp.text[:300]}")
        try:
            return resp.json()["choices"][0]["message"]
        except (KeyError, IndexError, ValueError) as e:
            raise ApiError(f"unexpected response shape: {resp.text[:300]}") from e

    def set_model(self, name):
        """Swap the model at runtime; the vision probe reruns for the new id."""
        self.model = name
        self._vision = None

    def probe_vision(self):
        """True if this model accepts image blocks. Cached per run AND on disk
        (per model) so startup only pays the probe once ever.
        """
        if self._vision is not None:
            return self._vision
        cache_path = _caps_path()
        try:
            cache = json.loads(cache_path.read_text())
        except (OSError, ValueError):
            cache = {}
        if self.model in cache:
            self._vision = bool(cache[self.model])
            return self._vision

        content = [
            {"type": "text", "text": "What solid color fills this image? Answer with one word."},
            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{_RED_PNG}"}},
        ]
        try:
            resp = self._client.post(
                "/chat/completions",
                json={
                    "model": self.model,
                    "messages": [{"role": "user", "content": content}],
                    "stream": False,
                },
            )
            if resp.status_code == 200:
                # this gateway 400s text-only models on image content, so a 200
                # with any answer means images are accepted
                text = (resp.json().get("choices") or [{}])[0].get("message", {}).get("content") or ""
                self._vision = bool(str(text).strip())
            else:
                self._vision = False
        except httpx.HTTPError:
            self._vision = False

        cache[self.model] = self._vision
        try:
            cache_path.write_text(json.dumps(cache))
            os.chmod(cache_path, 0o600)
        except OSError:
            pass
        return self._vision
