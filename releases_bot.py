#!/usr/bin/env python3
"""English Curated AI/Dev Releases notifier via GitHub Atom + ETag (+ REST fallback)."""
import argparse
import html
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path

from common_tg import (
    TelegramAPIError, acquire_lock, alert_admin, get_json, http_get,
    load_state, make_tg_caller, normalize_alert_meta, safe_tg_call,
    safe_url, save_state, short_err,
)

BASE_DIR = Path(__file__).resolve().parent
STATE_PATH = BASE_DIR / "state_releases.json"
LOCK_PATH = BASE_DIR / "releases_bot.lock"
CHAT_ID = os.environ.get("RELEASES_CHAT_ID", "@ShipLogDev")
CONNECTOR = ""  # token comes from TELEGRAM_BOT_TOKEN
_ADMIN = os.environ.get("TELEGRAM_ADMIN_CHAT_ID", "")
ADMIN_ID = int(_ADMIN) if _ADMIN else None
POLL_INTERVAL_SEC = int(os.environ.get("RELEASES_POLL_SEC", "3300"))
MAX_RUN_SEC = 60  # wall-clock budget per run, under the hook timeout 90

REPOS = [
    # Existing 11
    "astral-sh/uv",
    "astral-sh/ruff",
    "python/cpython",
    "ollama/ollama",
    "anthropics/claude-code",
    "openai/codex",
    "pydantic/pydantic",
    "fastapi/fastapi",
    "huggingface/transformers",
    "vllm-project/vllm",
    "langchain-ai/langgraph",
    # New 12 (canonical org for whisper.cpp)
    "microsoft/vscode",
    "oven-sh/bun",
    "denoland/deno",
    "docker/compose",
    "microsoft/playwright",
    "django/django",
    "sqlalchemy/sqlalchemy",
    "rust-lang/rust",
    "huggingface/diffusers",
    "ggml-org/whisper.cpp",
    "facebook/react",
    "tailwindlabs/tailwindcss",
]

NS = {"a": "http://www.w3.org/2005/Atom"}
# Catches alpha/beta/preview/nightly/canary/snapshot words, -rc/-pre/-dev
# suffixes, and PEP 440 style a/b suffixes glued to a version (3.16.0a3,
# 1.0b2). A leading build tag like llama.cpp b13559 has no digit before the
# b, so it is not filtered.
PRERELEASE_RE = re.compile(
    r"(alpha|beta|preview|nightly|canary|snapshot"
    r"|[-._](rc|pre|dev)\d*\b"
    r"|\d(rc|dev)\d*\b"
    r"|\d[ab]\d*\b"
    r"|\bdev\b)",
    re.I,
)

# Per-repo tag allowlist: skip subpackage / non-release tags entirely.
REPO_TAG_RE = {
    "vllm-project/vllm": re.compile(r"^v\d+\.\d+"),
    "langchain-ai/langgraph": re.compile(r"^(langgraph==)?\d+\.\d+"),
    "openai/codex": re.compile(r"^rust-v\d+\.\d+\.\d+$"),
    "microsoft/vscode": re.compile(r"^\d+\.\d+\.\d+$"),
    "rust-lang/rust": re.compile(r"^\d+\.\d+\.\d+$"),
}

# Titles often contain model names (7b, 72B): only whole words count there.
TITLE_PRE_RE = re.compile(r"\b(alpha|beta|nightly|canary|rc\d*|pre-?release)\b", re.I)


def tag_of(entry_id: str) -> str:
    # atom id: tag:github.com,2008:Repository/<repo id>/<tag>
    return entry_id.split("/", 2)[-1] if entry_id.startswith("tag:github.com") else entry_id


def is_noise(repo: str, ent: dict) -> bool:
    tag, tag_re = tag_of(ent["id"]), REPO_TAG_RE.get(repo)
    return bool(PRERELEASE_RE.search(tag) or TITLE_PRE_RE.search(ent["title"])
                or (tag_re is not None and not tag_re.search(tag)))


def _parse_atom(raw: bytes) -> list[dict]:
    upper = raw.upper()
    if b"<!DOCTYPE" in upper or b"<!ENTITY" in upper:
        raise ValueError("DTD/ENTITY forbidden in XML")
    root = ET.fromstring(raw)
    out = []
    for entry in root.findall("a:entry", NS):
        eid = (entry.findtext("a:id", "", NS) or "").strip()
        title = (entry.findtext("a:title", "", NS) or "").strip()
        link_el = entry.find("a:link[@rel='alternate']", NS)
        if link_el is None:
            link_el = entry.find("a:link", NS)
        href = link_el.attrib.get("href", "") if link_el is not None else ""
        content = entry.findtext("a:content", "", NS) or ""
        if not eid or not title:
            continue
        out.append({"id": eid, "title": title, "url": href, "notes": release_excerpt(content)})
    return out


def fetch_repo(repo: str, meta: dict) -> tuple[bool, list[dict], dict]:
    """Return (changed, entries_newest_first, updated_meta)."""
    hdrs = {}
    if meta.get("etag"):
        hdrs["If-None-Match"] = meta["etag"]
    if meta.get("last_modified"):
        hdrs["If-Modified-Since"] = meta["last_modified"]
    status, raw, resp_hdrs = http_get(
        f"https://github.com/{repo}/releases.atom",
        extra_headers=hdrs, timeout=10, retries=2, validator=_parse_atom,
    )
    if status == 304:
        return False, [], meta
    new_meta = {
        **meta,
        "etag": resp_hdrs.get("etag") or meta.get("etag"),
        "last_modified": resp_hdrs.get("last-modified") or meta.get("last_modified"),
    }
    return True, _parse_atom(raw), new_meta


def clean_title(title: str) -> str:
    """Drop trailing PR refs like ' (#37413)' from release titles."""
    return re.sub(r"(?:\s*\(\s*#\d+(?:\s*,\s*#\d+)*\s*\))+\s*$", "", title or "").strip()


_REF = r"(?:[\w.-]+/[\w.-]+)?#\d+"
_AT = r"@[\w-]+(?:\[bot\])?"
_BY = rf"by\s+{_AT}(?:\s*(?:,|and)\s*{_AT})*"


def clean_notes(text: str) -> str:
    """Drop trailers, GitHub boilerplate and PR attributions. Only text that a
    PR number proves to be attribution is removed. Safe to run twice."""
    text = text or ""
    text = re.sub(r"(?im)^[ \t]*(?:co-authored|signed-off|reviewed|acked|tested)-by:.*$", "", text)
    text = re.sub(r"(?im)^[ \t]*(?:what's changed|new contributors|full changelog\s*:.*|.*made their first contribution in.*)[ \t]*$", "", text)
    text = re.sub(rf"\s+{_BY}\s+in\s+{_REF}", "", text)
    text = re.sub(rf"\s*\(\s*{_REF}(?:\s*,\s*{_REF})*(?:\s+{_BY})?\s*\)", "", text)
    return re.sub(r"\s+", " ", text).strip()


def release_excerpt(content: str, max_chars: int = 260) -> str:
    # keep block breaks until trailers are gone, so one trailer cannot eat the rest
    text = re.sub(r"(?i)<br\s*/?>|</(?:p|li|div|pre|h[1-6])>", "\n", content or "")
    text = clean_notes(html.unescape(re.sub(r"<[^>]+>", " ", text)))
    if len(text) > max_chars:  # cut AFTER cleaning: no half references
        cut = text[:max_chars].rsplit(" ", 1)[0]
        text = (cut or text[:max_chars]).rstrip(".,;:") + "..."
    return text


def format_release(repo: str, ent: dict) -> str:
    lines = [f"📦 <b>{html.escape(repo)} — {html.escape(clean_title(ent['title']))}</b>"]
    notes = ent.get("notes", "")
    if notes:
        lines.append(html.escape(notes))
    link = safe_url(ent["url"])
    if link:
        lines.append(f'<a href="{link}">Full Release Notes</a>')
    return "\n".join(lines)


def run(args):
    is_first = not STATE_PATH.exists()
    state = load_state(STATE_PATH)
    normalize_alert_meta(state)
    state.setdefault("repos", {})
    state.setdefault("pending", {})
    tg_call = make_tg_caller(CONNECTOR)
    now_ts = int(time.time())
    errors = 0

    started = time.monotonic()
    attempted = 0
    for repo in REPOS:
        if not is_first and not args.dry_run and time.monotonic() - started > MAX_RUN_SEC:
            break  # leave remaining repos for the next 15-min hook tick
        is_new_repo = repo not in state["repos"]
        meta = state["repos"].get(repo) or {}
        if not is_first and not is_new_repo and not args.force \
                and now_ts - meta.get("last_check", 0) < POLL_INTERVAL_SEC:
            continue
        attempted += 1
        try:
            changed, entries, new_meta = fetch_repo(repo, meta)
        except Exception as exc:
            errors += 1
            if not is_new_repo:
                # 15-min retry backoff; a new repo stays unseeded so it seeds
                # cleanly on its first successful fetch.
                meta["last_check"] = now_ts - POLL_INTERVAL_SEC + 900
                state["repos"][repo] = meta
                if not args.dry_run:
                    save_state(STATE_PATH, state)
            print(f"{repo}: {short_err(exc)}", file=sys.stderr)
            continue

        new_meta["last_check"] = now_ts
        seen = list(new_meta.get("seen") or [])
        if is_first or is_new_repo:
            for ent in entries:
                if ent["id"] not in seen:
                    seen.append(ent["id"])
            new_meta["seen"] = seen[-200:]
            state["repos"][repo] = new_meta
            if args.dry_run:
                preview = next((e for e in entries if not is_noise(repo, e)), None)
                if preview:
                    print(f"[DRY SEED LATEST - remembered silently, not posted] "
                          f"{repo}:{preview['id']}\n{format_release(repo, preview)}\n")
                print(f"[DRY SEED] {repo}: {len(entries)} releases remembered, "
                      f"nothing posted, state not saved\n")
            else:
                save_state(STATE_PATH, state)
                print(f"seeded {repo} silently ({len(entries)} entries)")
            continue

        if changed and entries:
            seen_tags = {tag_of(x) for x in seen}
            for ent in reversed(entries):
                if tag_of(ent["id"]) in seen_tags:
                    continue
                if is_noise(repo, ent):
                    seen.append(ent["id"])
                    seen_tags.add(tag_of(ent["id"]))
                    continue
                key = f"{repo}:{ent['id']}"
                if key in state["pending"]:
                    continue
                text = format_release(repo, ent)
                if args.dry_run:
                    print(f"[DRY] {key}\n{text}\n")
                    continue
                state["pending"][key] = now_ts
                save_state(STATE_PATH, state)
                try:
                    safe_tg_call(tg_call, "sendMessage", {
                        "chat_id": CHAT_ID, "text": text, "parse_mode": "HTML",
                        "link_preview_options": {"is_disabled": True},
                    })
                    state["pending"].pop(key, None)
                    seen.append(ent["id"])
                    seen_tags.add(tag_of(ent["id"]))
                    new_meta["seen"] = seen[-200:]
                    state["repos"][repo] = new_meta
                    save_state(STATE_PATH, state)
                except TelegramAPIError as exc:
                    if isinstance(exc.code, int) and 400 <= exc.code < 500:
                        state["pending"].pop(key, None)
                        save_state(STATE_PATH, state)
                    if exc.code == 429:  # or the saved ETag hides it until the feed changes
                        new_meta.pop("etag", None)
                        new_meta.pop("last_modified", None)
                    print(f"send {key} failed: {short_err(exc)}", file=sys.stderr)
                except Exception as exc:
                    print(f"send {key} ambiguous: {short_err(exc)}", file=sys.stderr)

        new_meta["seen"] = seen[-200:]
        state["repos"][repo] = new_meta
        if not args.dry_run:
            save_state(STATE_PATH, state)

    if is_first and not args.dry_run:
        save_state(STATE_PATH, state)
        print(f"seeded {len(state['repos'])} repos silently")
        return 0
    if is_first and args.dry_run:
        print(f"[DRY SEED SUMMARY] would seed {len(state['repos'])} repos silently; "
              f"nothing posted, state not saved")
        return 0
    if attempted >= 2 and errors == attempted:
        state["consecutive_failures"] += 1
        if state["consecutive_failures"] >= 2 and not args.dry_run:
            alert_admin(tg_call, state, ADMIN_ID, "⚠️ releases_bot: all repos failed twice.")
        if not args.dry_run:
            save_state(STATE_PATH, state)
        return 1
    state["consecutive_failures"] = 0
    if not args.dry_run:
        save_state(STATE_PATH, state)
    return 0


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()
    lock = acquire_lock(LOCK_PATH)
    if not lock:
        return 0
    return run(args)


if __name__ == "__main__":
    sys.exit(main())