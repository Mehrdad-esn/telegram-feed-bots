#!/usr/bin/env python3
"""Shared stdlib-only core for isolated Telegram feed bots (zero LLM calls)."""
import fcntl
import gzip
import html
import http.client
import json
import math
import os
import random
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (feed-bot/1.0)",
    "Accept-Encoding": "gzip",
}


class TelegramAPIError(RuntimeError):
    def __init__(self, code, description):
        super().__init__(f"Telegram API {code}: {description}")
        self.code = code
        self.description = description or ""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise RuntimeError("redirect refused, verify the endpoint")


def make_tg_caller(connector_name: str = ""):
    """Build a Telegram Bot API caller from the TELEGRAM_BOT_TOKEN env var.

    connector_name is accepted for compatibility and ignored; each bot
    process should be started with its own token in the environment.
    """
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN env var is not set")
    def _call(method: str, payload: dict | None = None) -> dict:
        url = f"https://api.telegram.org/bot{token}/{method}"
        data = json.dumps(payload or {}).encode("utf-8")
        req = urllib.request.Request(
            url, data=data, headers={"Content-Type": "application/json"}
        )
        try:
            with urllib.request.build_opener(_NoRedirect()).open(req, timeout=60) as resp:
                raw = resp.read()
                if resp.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
                return json.loads(raw.decode("utf-8", "replace"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")
            try:
                return json.loads(body)
            except json.JSONDecodeError:
                return {"ok": False, "error_code": exc.code, "description": body[:300]}
    return _call


def safe_tg_call(tg_call, method: str, payload: dict, retries: int = 2):
    for attempt in range(retries + 1):
        res = tg_call(method, payload)
        if res.get("ok"):
            return res["result"]
        code = res.get("error_code")
        desc = res.get("description") or "unknown"
        if code == 429 and attempt < retries:
            wait = int((res.get("parameters") or {}).get("retry_after", 5)) + 1
            if wait > 30:
                raise TelegramAPIError(code, desc)
            time.sleep(wait)
            continue
        if "message is not modified" in desc:
            return None
        raise TelegramAPIError(code, desc)


def _maybe_gunzip(raw: bytes) -> bytes:
    if raw.startswith(b"\x1f\x8b"):
        return gzip.decompress(raw)
    return raw


def http_get(url: str, extra_headers=None, timeout=12, retries=2, validator=None):
    """Return (status_code, body_bytes, lower_headers). Supports 304 & IncompleteRead recovery."""
    headers = {**DEFAULT_HEADERS, **(extra_headers or {})}
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = _maybe_gunzip(resp.read())
                hdrs = {k.lower(): v for k, v in resp.headers.items()}
                if validator is not None:
                    validator(raw)
                return resp.status, raw, hdrs
        except urllib.error.HTTPError as exc:
            if exc.code == 304:
                hdrs = {k.lower(): v for k, v in exc.headers.items()}
                return 304, b"", hdrs
            last = exc
            if attempt < retries - 1 and exc.code in (429, 500, 502, 503, 504):
                time.sleep(2 * (attempt + 1) + random.uniform(0, 1))
                continue
            raise
        except http.client.IncompleteRead as exc:
            raw = exc.partial or b""
            try:
                raw = _maybe_gunzip(raw)
                if validator is not None:
                    validator(raw)
                return 200, raw, {}
            except Exception:
                last = exc
        except Exception as exc:  # noqa: BLE001
            last = exc
        if attempt < retries - 1:
            time.sleep(2 * (attempt + 1) + random.uniform(0, 1))
    raise last


def get_json(url: str, extra_headers=None, timeout=12, retries=2):
    status, raw, hdrs = http_get(
        url,
        extra_headers=extra_headers,
        timeout=timeout,
        retries=retries,
        validator=lambda b: json.loads(b),
    )
    if status == 304:
        return 304, None, hdrs
    return status, json.loads(raw), hdrs


def load_state(path: Path) -> dict:
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(state, dict):
        raise ValueError(f"{path.name} must contain a JSON object")
    return state


def save_state(path: Path, state: dict):
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    dfd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


def acquire_lock(lock_path: Path):
    fh = open(lock_path, "a")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fh.close()
        return None
    return fh


def short_err(exc) -> str:
    return re.sub(r"[\x00-\x1f\x7f]+", " ", f"{type(exc).__name__}: {exc}").strip()[:120]


def valid_pos(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v > 0


def strip_html(raw: str, max_chars: int = 260) -> str:
    text = re.sub(r"<[^>]+>", " ", raw or "")
    text = html.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > max_chars:
        cut = text[:max_chars].rsplit(" ", 1)[0]
        text = (cut or text[:max_chars]).rstrip(".,;:") + "..."
    return text


def safe_url(url: str) -> str:
    u = (url or "").strip()
    if u.startswith(("https://", "http://")):
        return html.escape(u, quote=True)
    return ""


def normalize_alert_meta(state: dict):
    f = state.get("consecutive_failures", 0)
    # always set the key: the bots do state["consecutive_failures"] += 1
    state["consecutive_failures"] = f if type(f) is int and f >= 0 else 0
    if not valid_pos(state.get("last_alert_ts", 0)):
        state["last_alert_ts"] = 0


def alert_admin(tg_call, state: dict, admin_chat_id: int | None, message: str, force: bool = False):
    if not admin_chat_id:
        return
    now_ts = time.time()
    if not force and now_ts - state.get("last_alert_ts", 0) < 6 * 3600:
        return
    try:
        safe_tg_call(tg_call, "sendMessage", {"chat_id": admin_chat_id, "text": message})
        state["last_alert_ts"] = now_ts
    except Exception as exc:
        print(f"admin alert failed: {exc}", file=sys.stderr)