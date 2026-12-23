#!/usr/bin/env python3
"""English AI & Cloud Status Watcher via Atlassian Statuspage v2 JSON."""
import argparse
import html
import os
import sys
import time
from pathlib import Path

from common_tg import (
    TelegramAPIError, acquire_lock, alert_admin, get_json, load_state,
    make_tg_caller, normalize_alert_meta, safe_tg_call, safe_url,
    save_state, short_err, strip_html,
)

BASE_DIR = Path(__file__).resolve().parent
STATE_PATH = BASE_DIR / "state_status.json"
LOCK_PATH = BASE_DIR / "status_bot.lock"
CHAT_ID = os.environ.get("STATUS_CHAT_ID", "@IsItDownDev")
CONNECTOR = ""  # token comes from TELEGRAM_BOT_TOKEN
_ADMIN = os.environ.get("TELEGRAM_ADMIN_CHAT_ID", "")
ADMIN_ID = int(_ADMIN) if _ADMIN else None

SERVICES = [
    ("OpenAI", "https://status.openai.com", False),       # /unresolved.json returns 404
    ("Claude", "https://status.claude.com", True),
    ("GitHub", "https://www.githubstatus.com", True),
    ("Cloudflare", "https://www.cloudflarestatus.com", True),
    ("Vercel", "https://www.vercel-status.com", True),
    ("npm", "https://status.npmjs.org", True),
]
IMPACT_RANK = {"none": 0, "maintenance": 0, "minor": 1, "major": 2, "critical": 3}


def format_incident(service: str, inc: dict) -> str:
    status = (inc.get("status") or "unknown").replace("_", " ").title()
    impact = (inc.get("impact") or "minor").lower()
    if inc.get("status") in ("resolved", "postmortem"):
        dot = "🟢"
    elif impact in ("major", "critical"):
        dot = "🔴"
    else:
        dot = "🟡"
    name = html.escape(inc.get("name") or "Service Incident")
    updates = inc.get("incident_updates") or []
    body = strip_html(updates[0].get("body", "") if updates else "", 280)
    updated = html.escape((inc.get("updated_at") or inc.get("created_at") or "")[:19].replace("T", " "))
    lines = [
        f"{dot} <b>{html.escape(service)} — {name}</b>",
        f"<b>Status:</b> {html.escape(status)} ({html.escape(impact.title())})",
    ]
    if body:
        lines.append(html.escape(body))
    if updated:
        lines.append(f"<i>Updated: {updated} UTC</i>")
    link = safe_url(inc.get("shortlink") or "")
    if link:
        lines.append(f'<a href="{link}">Status Page</a>')
    return "\n".join(lines)


def latest_update_id(inc: dict) -> str:
    updates = inc.get("incident_updates") or []
    return str(updates[0].get("id")) if updates else str(inc.get("updated_at") or "")


def run(args):
    is_first = not STATE_PATH.exists()
    state = load_state(STATE_PATH)
    normalize_alert_meta(state)
    state.setdefault("incidents", {})      # key -> {msg_id, status, last_update_id, service}
    state.setdefault("resolved_keys", [])
    state.setdefault("pending", {})
    state.setdefault("etags", {})
    tg_call = make_tg_caller(CONNECTOR)
    errors = 0

    for service, base, has_unresolved in SERVICES:
        try:
            # Tiny 201-235B poll first; only fetch incidents when degraded or tracking an open one.
            _, st, _ = get_json(f"{base}/api/v2/status.json", timeout=8, retries=2)
            indicator = ((st or {}).get("status") or {}).get("indicator", "none")
            tracked_open = {
                k.split(":", 1)[1]
                for k, v in state["incidents"].items()
                if isinstance(v, dict) and v.get("service") == service
                and v.get("status") not in ("resolved", "postmortem")
            }
            if not is_first and indicator == "none" and not tracked_open:
                continue

            if not is_first and has_unresolved:
                _, unres_data, _ = get_json(
                    f"{base}/api/v2/incidents/unresolved.json", timeout=8, retries=2
                )
                incidents = (unres_data or {}).get("incidents") or []
                unres_ids = {inc.get("id") for inc in incidents if inc.get("id")}
                need_full = bool(tracked_open - unres_ids)  # a tracked incident just resolved
            else:
                need_full = True

            if need_full:
                hdrs = {"If-None-Match": state["etags"][service]} if state["etags"].get(service) else None
                code, data, resp_hdrs = get_json(
                    f"{base}/api/v2/incidents.json", extra_headers=hdrs, timeout=10, retries=2
                )
                if code == 304:
                    continue
                if resp_hdrs.get("etag"):
                    state["etags"][service] = resp_hdrs["etag"]
                incidents = (data or {}).get("incidents") or []
            if is_first and has_unresolved:
                # incidents.json holds only the latest 50; an old incident
                # that is still open may be missing from it yet present in
                # unresolved.json, where normal runs would post it as new.
                # Merge unresolved into the seed set so nothing open is missed.
                _, unres_data, _ = get_json(
                    f"{base}/api/v2/incidents/unresolved.json", timeout=8, retries=2
                )
                seen_ids = {inc.get("id") for inc in incidents if inc.get("id")}
                for inc in (unres_data or {}).get("incidents") or []:
                    if inc.get("id") and inc["id"] not in seen_ids:
                        incidents.append(inc)
                        seen_ids.add(inc["id"])
        except Exception as exc:
            errors += 1
            print(f"{service}: {short_err(exc)}", file=sys.stderr)
            continue

        if is_first:
            # Seed ALL existing incidents (resolved and currently open, any
            # impact) into resolved_keys. Only incidents opened after launch
            # are tracked, posted and updated.
            n_open = n_resolved = 0
            for inc in incidents:
                inc_id = inc.get("id")
                if not inc_id:
                    continue
                key = f"{service}:{inc_id}"
                state["resolved_keys"].append(key)
                if inc.get("status") in ("resolved", "postmortem"):
                    n_resolved += 1
                else:
                    n_open += 1
                    if args.dry_run:
                        print(f"[DRY SEED OPEN - remembered in resolved_keys, not tracked, not posted] {key}\n"
                              f"{format_incident(service, inc)}\n")
            if args.dry_run:
                print(f"[DRY SEED] {service}: 0 active seeded, {n_open} open + "
                      f"{n_resolved} resolved all in resolved_keys, nothing posted, state not saved\n")
            continue

        for inc in reversed(incidents[:15]):  # oldest first
            inc_id = inc.get("id")
            if not inc_id:
                continue
            key = f"{service}:{inc_id}"
            status = inc.get("status") or ""
            impact = (inc.get("impact") or "none").lower()
            upd_id = latest_update_id(inc)

            if key in state["resolved_keys"]:
                continue
            tracked = state["incidents"].get(key)
            if not tracked:
                if status in ("resolved", "postmortem") or IMPACT_RANK.get(impact, 0) < 1:
                    state["resolved_keys"].append(key)
                    continue
                if key in state["pending"]:
                    continue
                text = format_incident(service, inc)
                if args.dry_run:
                    print(f"[DRY NEW] {key}\n{text}\n")
                    continue
                state["pending"][key] = int(time.time())
                save_state(STATE_PATH, state)
                try:
                    sent = safe_tg_call(tg_call, "sendMessage", {
                        "chat_id": CHAT_ID, "text": text, "parse_mode": "HTML",
                        "link_preview_options": {"is_disabled": True},
                    })
                    state["pending"].pop(key, None)
                    state["incidents"][key] = {
                        "service": service, "msg_id": sent["message_id"],
                        "status": status, "last_update_id": upd_id,
                    }
                    save_state(STATE_PATH, state)
                except TelegramAPIError as exc:
                    if isinstance(exc.code, int) and 400 <= exc.code < 500:
                        state["pending"].pop(key, None)
                        save_state(STATE_PATH, state)
                    print(f"send {key} failed: {short_err(exc)}", file=sys.stderr)
                except Exception as exc:
                    print(f"send {key} ambiguous: {short_err(exc)}", file=sys.stderr)
            else:
                if tracked.get("status") == status and tracked.get("last_update_id") == upd_id:
                    continue
                text = format_incident(service, inc)
                if args.dry_run:
                    print(f"[DRY UPDATE] {key}\n{text}\n")
                    continue
                msg_id = tracked.get("msg_id")
                # Never edit the original incident message (Mehrdad, 23 Dec
                # 2026): every update, including resolved, is a NEW message
                # replying to the original, so subscribers get notified and
                # the thread stays readable.
                pend_key = f"{key}:upd:{upd_id}:{status}"
                if pend_key in state["pending"]:
                    continue
                state["pending"][pend_key] = int(time.time())
                save_state(STATE_PATH, state)
                payload = {
                    "chat_id": CHAT_ID, "text": text, "parse_mode": "HTML",
                    "link_preview_options": {"is_disabled": True},
                }
                if msg_id:
                    payload["reply_parameters"] = {
                        "message_id": msg_id,
                        # If the original was deleted, still send the update
                        # standalone instead of failing every poll.
                        "allow_sending_without_reply": True,
                    }
                try:
                    safe_tg_call(tg_call, "sendMessage", payload)
                    updated_ok = True
                except TelegramAPIError as exc:
                    if isinstance(exc.code, int) and 400 <= exc.code < 500:
                        state["pending"].pop(pend_key, None)
                        save_state(STATE_PATH, state)
                    print(f"update send {key}: {short_err(exc)}", file=sys.stderr)
                    continue
                except Exception as exc:
                    print(f"update send {key} ambiguous: {short_err(exc)}", file=sys.stderr)
                    continue
                state["pending"].pop(pend_key, None)
                if updated_ok:
                    if status in ("resolved", "postmortem"):
                        state["incidents"].pop(key, None)
                        state["resolved_keys"].append(key)
                    else:
                        tracked["status"] = status
                        tracked["last_update_id"] = upd_id
                    save_state(STATE_PATH, state)

    state["resolved_keys"] = state["resolved_keys"][-300:]
    if is_first and not args.dry_run:
        save_state(STATE_PATH, state)
        print(f"seeded {len(state['resolved_keys'])} resolved, {len(state['incidents'])} active")
        return 0
    if is_first and args.dry_run:
        print(f"[DRY SEED SUMMARY] would seed {len(state['resolved_keys'])} resolved, "
              f"{len(state['incidents'])} active; nothing posted, state not saved")
        return 0
    if errors == len(SERVICES):
        state["consecutive_failures"] += 1
        if state["consecutive_failures"] >= 2 and not args.dry_run:
            alert_admin(tg_call, state, ADMIN_ID, "⚠️ status_bot: all 6 status feeds failed twice.")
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
    args = parser.parse_args()
    lock = acquire_lock(LOCK_PATH)
    if not lock:
        return 0
    return run(args)


if __name__ == "__main__":
    sys.exit(main())