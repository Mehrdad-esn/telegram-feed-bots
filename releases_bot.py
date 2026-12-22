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
    safe_url, save_state, short_err, strip_html,
)

BASE_DIR = Path(__file__).resolve().parent
STATE_PATH = BASE_DIR / "state_releases.json"
LOCK_PATH = BASE_DIR / "releases_bot.lock"
CHAT_ID = os.environ.get("RELEASES_CHAT_ID", "@ShipLogDev")
CONNECTOR = ""  # token comes from TELEGRAM_BOT_TOKEN
_ADMIN = os.environ.get("TELEGRAM_ADMIN_CHAT_ID", "")
ADMIN_ID = int(_ADMIN) if _ADMIN else None
POLL_INTERVAL_SEC = int(os.environ.get("RELEASES_POLL_SEC", "3600"))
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
    "rust-lang/rust": re.compile(r"^Rust \d+\.\d+\.\d+$"),
}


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
        out.append({"id": eid, "title": title, "url": href, "notes": strip_html(content, 260)})
    return out


def fetch_repo(repo: str, meta: dict) -> tuple[bool, list[dict], dict]:
    """Return (changed, entries_newest_first, updated_meta)."""
    hdrs = {}
    if meta.get("etag"):
        hdrs["If-None-Match"] = meta["etag"]
    if meta.get("last_modified"):
        hdrs["If-Modified-Since"] = meta["last_modified"]
    try:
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
    except Exception as atom_exc:
        print(f"{repo} atom failed ({short_err(atom_exc)}); trying REST fallback", file=sys.stderr)
        _, rel, _ = get_json(
            f"https://api.github.com/repos/{repo}/releases/latest",
            extra_headers={"Accept": "application/vnd.github+json"},
            timeout=8, retries=1,
        )
        if not isinstance(rel, dict) or rel.get("prerelease") or rel.get("draft"):
            return True, [], meta
        tag = rel.get("tag_name") or rel.get("name") or ""
        if not tag:
            return True, [], meta
        entry = {
            "id": f"rest:{repo}:{rel.get('id') or tag}",
            "title": tag,
            "url": rel.get("html_url") or f"https://github.com/{repo}/releases",
            "notes": strip_html(rel.get("body") or "", 260),
        }
        return True, [entry], meta


def clean_title(title: str) -> str:
    """Drop trailing PR refs like ' (#37413)' from release titles."""
    return re.sub(r"\s*\(#\d+\)\s*$", "", title or "").strip()


def clean_notes(notes: str) -> str:
    """Drop PR numbers and commit-trailer noise from release notes.

    Covers Co-authored-by/Signed-off-by (and similar) trailers, parenthetical
    PR-ref lists like "( #123 , #456 )", "by @user in #123" attributions,
    owner/repo#123 cross-refs, and any remaining standalone #123 refs.
    """
    notes = notes or ""
    notes = re.sub(
        r"\s*\b(?:Co-authored-by|Signed-off-by|Reviewed-by|Acked-by|Tested-by):.*$",
        "", notes, flags=re.S | re.I,
    )
    notes = re.sub(
        r"\(\s*#\d+(?:\s*,\s*#\d+)*\s*"
        r"(?:by\s+@[\w-]+(?:\s+and\s+@[\w-]+)*)?\s*\)",
        "", notes,
    )
    notes = re.sub(r"\s+by\s+@[\w-]+(?:\s+and\s+@[\w-]+)*\s+in\s+#\d+", "", notes)
    notes = re.sub(r"\(?\s*[\w.-]+/[\w.-]+#\d+\s*\)?", " ", notes)
    notes = re.sub(r"(?<=\s)#\d+\b", "", notes)
    notes = re.sub(r"^#\d+\b\s*", "", notes)
    notes = re.sub(r"\s+by\s+@[\w-]+(?:\s+and\s+@[\w-]+)*", "", notes)
    notes = re.sub(r"\s+([.,;:!?])", r"\1", notes)
    notes = re.sub(r"\(\s*\)", "", notes)
    notes = re.sub(r"\s{2,}", " ", notes).strip()
    return "" if notes in {".", ""} else notes

def format_release(repo: str, ent: dict) -> str:
    lines = [f"📦 <b>{html.escape(repo)} — {html.escape(clean_title(ent['title']))}</b>"]
    notes = clean_notes(ent.get("notes", ""))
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
    for repo in REPOS:
        if not is_first and not args.dry_run and time.monotonic() - started > MAX_RUN_SEC:
            break  # leave remaining repos for the next 15-min hook tick
        is_new_repo = repo not in state["repos"]
        meta = state["repos"].get(repo) or {}
        if not is_first and not is_new_repo and not args.force \
                and now_ts - meta.get("last_check", 0) < POLL_INTERVAL_SEC:
            continue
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
            new_meta["seen"] = seen[-50:]
            state["repos"][repo] = new_meta
            if args.dry_run:
                tag_re = REPO_TAG_RE.get(repo)
                preview = next(
                    (e for e in entries
                     if not PRERELEASE_RE.search(e["title"])
                     and (tag_re is None or tag_re.search(e["title"]))),
                    None,
                )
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
            seen_set = set(seen)
            tag_re = REPO_TAG_RE.get(repo)
            for ent in reversed(entries):
                if (ent["id"] in seen_set or PRERELEASE_RE.search(ent["title"])
                        or (tag_re is not None and not tag_re.search(ent["title"]))):
                    seen.append(ent["id"])
                    seen_set.add(ent["id"])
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
                    seen_set.add(ent["id"])
                    new_meta["seen"] = seen[-50:]
                    state["repos"][repo] = new_meta
                    save_state(STATE_PATH, state)
                except TelegramAPIError as exc:
                    if isinstance(exc.code, int) and 400 <= exc.code < 500:
                        state["pending"].pop(key, None)
                        save_state(STATE_PATH, state)
                    print(f"send {key} failed: {short_err(exc)}", file=sys.stderr)
                except Exception as exc:
                    print(f"send {key} ambiguous: {short_err(exc)}", file=sys.stderr)

        new_meta["seen"] = seen[-50:]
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
    if errors == len(REPOS):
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