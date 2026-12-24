#!/usr/bin/env python3
"""English AI & Cloud Status Watcher via Atlassian Statuspage v2 JSON."""
import argparse
import errno
import html
import os
import socket
import sys
import time
from datetime import datetime, timezone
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
    raw = inc.get("updated_at") or inc.get("created_at") or ""
    try:
        updated = datetime.fromisoformat(raw.replace("Z", "+00:00")).astimezone(
            timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        updated = ""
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


def never_sent(exc):
    """True when the request cannot have reached Telegram, so a resend is safe."""
    reason = getattr(exc, "reason", None)
    return (isinstance(reason, (socket.gaierror, ConnectionRefusedError))
            or getattr(reason, "errno", None) in (errno.ENETUNREACH, errno.EHOSTUNREACH))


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

    # per-service seeding; an existing state file counts as fully seeded
    state.setdefault("seeded", [] if is_first else [s for s, _, _ in SERVICES])
    for service, base, has_unresolved in SERVICES:
        first = service not in state["seeded"]
        new_etag, retry = None, False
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
            if not first and indicator == "none" and not tracked_open:
                continue

            if not first and has_unresolved:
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
                    new_etag = resp_hdrs["etag"]
                incidents = (data or {}).get("incidents") or []
            if first and has_unresolved:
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

        if first:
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
            state["seeded"].append(service)
            continue

        window = incidents[:15] + [
            i for i in incidents[15:] if f"{service}:{i.get('id')}" in state["incidents"]]
        for inc in reversed(window):  # oldest first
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
                if status in ("resolved", "postmortem"):
                    state["resolved_keys"].append(key)
                    continue
                if IMPACT_RANK.get(impact, 0) < 1:
                    continue  # not blacklisted: impact is often raised later
                if key in state["pending"]:
                    continue
                text = format_incident(service, inc)
                if args.dry_run:
                    print(f"[DRY NEW] {key}\n{text}\n")
                    continue
                # Tracked BEFORE the send: if the outcome is unknown (timeout, kill)
                # the opening is never re-posted, but updates and the resolve still
                # go out (standalone, because msg_id is unknown).
                entry = state["incidents"][key] = {
                    "service": service, "msg_id": None, "status": status,
                    "last_update_id": upd_id, "sent": [upd_id],
                }
                save_state(STATE_PATH, state)
                try:
                    opening = {
                        "chat_id": CHAT_ID, "text": text, "parse_mode": "HTML",
                        "link_preview_options": {"is_disabled": True},
                    }
                    # Minor incidents open silently; major/critical ring.
                    opening["disable_notification"] = impact == "minor"
                    entry["msg_id"] = safe_tg_call(
                        tg_call, "sendMessage", opening)["message_id"]
                except Exception as exc:
                    code = getattr(exc, "code", None)
                    if (isinstance(code, int) and 400 <= code < 500) or never_sent(exc):
                        del state["incidents"][key]  # certainly not posted: retry
                        retry = True
                    print(f"send {key}: {short_err(exc)}", file=sys.stderr)
                save_state(STATE_PATH, state)
            else:
                if tracked.get("status") == status and tracked.get("last_update_id") == upd_id:
                    continue
                if upd_id in tracked.get("sent", []) and status not in ("resolved", "postmortem"):
                    continue  # status page withdrew a newer update: do not repeat an old one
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
                payload = {
                    "chat_id": CHAT_ID, "text": text, "parse_mode": "HTML",
                    "link_preview_options": {"is_disabled": True},
                }
                # Intermediate updates silent; resolved rings.
                payload["disable_notification"] = status not in ("resolved", "postmortem")
                if msg_id:
                    payload["reply_parameters"] = {
                        "message_id": msg_id,
                        # If the original was deleted, still send the update
                        # standalone instead of failing every poll.
                        "allow_sending_without_reply": True,
                    }
                if pend_key not in state["pending"]:  # else: tried before a crash
                    state["pending"][pend_key] = int(time.time())
                    save_state(STATE_PATH, state)
                    try:
                        safe_tg_call(tg_call, "sendMessage", payload)
                    except Exception as exc:
                        print(f"update send {key}: {short_err(exc)}", file=sys.stderr)
                        code = getattr(exc, "code", None)
                        if (isinstance(code, int) and 400 <= code < 500) or never_sent(exc):
                            state["pending"].pop(pend_key, None)
                            save_state(STATE_PATH, state)
                            retry = True
                            continue
                        # may have landed: never resend, but let the incident advance
                        alert_admin(tg_call, state, ADMIN_ID,
                                    f"status_bot: check the channel, update for {key} may be missing")
                state["pending"].pop(pend_key, None)
                if status in ("resolved", "postmortem"):
                    state["incidents"].pop(key, None)
                    state["resolved_keys"].append(key)
                else:
                    tracked["status"] = status
                    tracked["last_update_id"] = upd_id
                    tracked.setdefault("sent", []).append(upd_id)
                save_state(STATE_PATH, state)

        if new_etag and not retry:
            state["etags"][service] = new_etag

    state["resolved_keys"] = state["resolved_keys"][-1500:]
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