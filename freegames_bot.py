#!/usr/bin/env python3
"""English 100% Off PC Free Games notifier (Epic official + GamerPower)."""
import argparse
import html
import os
import re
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
STATE_PATH = BASE_DIR / "state_freegames.json"
LOCK_PATH = BASE_DIR / "freegames_bot.lock"
CHAT_ID = os.environ.get("FREEGAMES_CHAT_ID", "@ClaimFreePC")
CONNECTOR = ""  # token comes from TELEGRAM_BOT_TOKEN
_ADMIN = os.environ.get("TELEGRAM_ADMIN_CHAT_ID", "")
ADMIN_ID = int(_ADMIN) if _ADMIN else None
POLL_INTERVAL_SEC = int(os.environ.get("FREEGAMES_POLL_SEC", "3300"))

EPIC_URL = (
    "https://store-site-backend-static.ak.epicgames.com/"
    "freeGamesPromotions?locale=en-US&country=US&allowCountries=US"
)
GP_URL = "https://www.gamerpower.com/api/giveaways?type=game&platform=pc"

REJECT_RE = re.compile(
    r"\b(dlc|demo|trial|beta|playtest|soundtrack|pack|skin|addon|add-on|"
    r"expansion|voucher|coupon|credits|pass|bundle|mystery game)\b",
    re.I,
)
GP_PLATFORMS_OK = ("steam", "epic", "gog")
GP_REJECT_SOURCE_RE = re.compile(r"indiegala|\bstove\b", re.I)
GP_REJECT_TEXT_RE = re.compile(
    r"\b(arp|alienware arena|points required|level \d+|gleam|raffle|contest|"
    r"sweepstakes|requires \d+ .*points)\b",
    re.I,
)
STRIP_NOISE_RE = re.compile(
    r"\b(giveaway|free|steam|epic games|epic|gog|itch\.io|pc|key|edition|game)\b",
    re.I,
)


def norm_title(title: str) -> str:
    s = re.sub(r"\([^)]*\)", " ", (title or "").lower())
    s = STRIP_NOISE_RE.sub(" ", s)
    s = re.sub(r"[^a-z0-9]+", " ", s).strip()
    return s


EPIC_IMAGE_PRIORITY = (
    "OfferImageWide",
    "DieselStoreFrontWide",
    "Thumbnail",
    "OfferImageTall",
)


def raw_http_url(url) -> str:
    if not isinstance(url, str):
        return ""
    u = url.strip()
    if u.startswith(("https://", "http://")) and not any(ch.isspace() for ch in u):
        return u
    return ""


def pick_epic_image(el: dict) -> str:
    imgs = el.get("keyImages") or []
    by_type = {}
    first_valid = ""
    for img in imgs:
        if not isinstance(img, dict):
            continue
        u = raw_http_url(img.get("url"))
        if not u:
            continue
        if not first_valid:
            first_valid = u
        t = img.get("type")
        if t and t not in by_type:
            by_type[t] = u
    for t in EPIC_IMAGE_PRIORITY:
        if t in by_type:
            return by_type[t]
    return first_valid


def plain_len(html_text: str) -> int:
    return len(html.unescape(re.sub(r"<[^>]+>", "", html_text or "")))


def parse_iso(s: str):
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except Exception:
        return None


def fetch_epic(now: datetime) -> list[dict]:
    _, data, _ = get_json(EPIC_URL, timeout=10, retries=2)
    elements = (
        (((data or {}).get("data") or {}).get("Catalog") or {})
        .get("searchStore", {})
        .get("elements")
        or []
    )
    out = []
    for el in elements:
        title = (el.get("title") or "").strip()
        if not title or REJECT_RE.search(title):
            continue
        # live freebies are "OTHERS", so exclude add-ons rather than require BASE_GAME
        if (el.get("offerType") or "").upper() in ("ADD_ON", "DLC"):
            continue
        total = (el.get("price") or {}).get("totalPrice") or {}
        orig_cents = total.get("originalPrice") or 0
        # Epic's US response reports originalPrice 0 during a 100% promo;
        # the active discountPercentage==0 offer below is the real gate.
        if total.get("discountPrice") != 0:
            continue
        promo_groups = (el.get("promotions") or {}).get("promotionalOffers") or []
        end_dt = None
        active = False
        for grp in promo_groups:
            for offer in grp.get("promotionalOffers") or []:
                if (offer.get("discountSetting") or {}).get("discountPercentage") != 0:
                    continue
                s_dt = parse_iso(offer.get("startDate") or "")
                e_dt = parse_iso(offer.get("endDate") or "")
                # a promo that runs for months is a free-to-play item, not a giveaway
                if s_dt and e_dt and s_dt <= now < e_dt and (e_dt - s_dt).days <= 31:
                    active, end_dt = True, e_dt
                    break
            if active:
                break
        if not active:
            continue
        mappings = (el.get("catalogNs") or {}).get("mappings") or []
        slug = (
            mappings[0].get("pageSlug")
            if mappings and isinstance(mappings[0], dict)
            else None
        ) or el.get("productSlug") or el.get("urlSlug")
        url = (
            f"https://store.epicgames.com/en-US/p/{slug.removesuffix('/home')}"
            if slug
            else "https://store.epicgames.com/en-US/free-games"
        )
        out.append({
            "id": f"epic:{el.get('id') or norm_title(title)}",
            "title": title,
            "norm": norm_title(title),
            "store": "Epic Games",
            "worth": f"${orig_cents / 100:.2f}" if orig_cents > 0 else "",
            "ends": end_dt.strftime("%b %d, %Y %H:%M UTC"),
            "desc": strip_html(el.get("description") or "", 180),
            "url": url,
            "attr": "",
            "image": pick_epic_image(el),
        })
    return out


def fetch_gamerpower(now: datetime) -> list[dict]:
    _, data, _ = get_json(GP_URL, timeout=10, retries=2)
    if not isinstance(data, list):
        raise ValueError("gamerpower: expected list")
    out = []
    for item in data:
        if not isinstance(item, dict):
            continue
        if (item.get("status") or "").lower() != "active":
            continue
        if "game" not in (item.get("type") or "").lower():
            continue
        raw_title = (item.get("title") or "").strip()
        if not raw_title or REJECT_RE.search(raw_title):
            continue
        end_raw = (item.get("end_date") or "").strip()
        ends_str = ""
        if end_raw and end_raw.upper() != "N/A":
            try:
                end_dt = datetime.strptime(end_raw, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
                if end_dt <= now:
                    continue
                ends_str = end_dt.strftime("%b %d, %Y %H:%M UTC")
            except ValueError:
                ends_str = end_raw
        worth = (item.get("worth") or "").strip()
        if not worth or worth.upper() == "N/A":
            worth = ""
        platforms = (item.get("platforms") or "PC").strip()
        # Quality gate: real PC storefronts only, no IndieGala/Stove, no
        # points/level/raffle-gated giveaways.
        if not any(p in platforms.lower() for p in GP_PLATFORMS_OK):
            continue
        url = item.get("open_giveaway_url") or item.get("gamerpower_url") or ""
        gamerpower_url = item.get("gamerpower_url") or ""
        description = item.get("description") or ""
        instructions = item.get("instructions") or ""
        if GP_REJECT_SOURCE_RE.search(" ".join((url, gamerpower_url, platforms, raw_title))):
            continue
        if GP_REJECT_TEXT_RE.search(description) or GP_REJECT_TEXT_RE.search(instructions):
            continue
        out.append({
            "id": f"gp:{item.get('id')}",
            "title": raw_title,
            "norm": norm_title(raw_title),
            "store": platforms,
            "worth": worth,
            "ends": ends_str,
            "desc": strip_html(item.get("description") or "", 180),
            "url": item.get("open_giveaway_url") or item.get("gamerpower_url") or "",
            "attr": item.get("gamerpower_url") or "",
            "image": raw_http_url(item.get("image")) or raw_http_url(item.get("thumbnail")),
        })
    return out


def format_game(g: dict) -> str:
    lines = [
        f"🎮 <b>Free Game (100% Off) — {html.escape(g['store'])}</b>",
        f"<b>Title:</b> {html.escape(g['title'])}",
    ]
    if g["worth"]:
        lines.append(f"<b>Price:</b> {html.escape(g['worth'])} → <b>$0.00</b>")
    if g["ends"]:
        lines.append(f"<b>Ends:</b> {html.escape(g['ends'])}")
    if g["desc"] and g["desc"].strip().lower() != g["title"].strip().lower():
        lines.append(html.escape(g["desc"]))
    link = safe_url(g["url"])
    if link:
        lines.append(f'<a href="{link}">Claim Game</a>')
    attr = safe_url(g["attr"])
    if attr:
        lines.append(f'<i>Source: <a href="{attr}">GamerPower</a></i>')
    return "\n".join(lines)


def run(args):
    is_first = not STATE_PATH.exists()
    state = load_state(STATE_PATH)
    normalize_alert_meta(state)
    state.setdefault("posted_ids", [])
    state.setdefault("posted_titles", [])
    state.setdefault("pending", {})
    tg_call = make_tg_caller(CONNECTOR)
    now = datetime.now(timezone.utc)
    now_ts = int(now.timestamp())
    if (not args.dry_run and not args.post_initial
            and now_ts - state.get("last_poll_ts", 0) < POLL_INTERVAL_SEC):
        return 0
    state["last_poll_ts"] = now_ts

    # title dedupe expires, so a game given away again later is posted
    titles = state.get("posted_titles") or {}
    if isinstance(titles, list):
        titles = {t: now_ts for t in titles}
    state["posted_titles"] = {t: ts for t, ts in titles.items() if ts > now_ts - 45 * 86400}
    # per-source seeding; an existing state file counts as fully seeded
    state.setdefault("seeded_sources", [] if is_first else ["fetch_epic", "fetch_gamerpower"])

    games, errors = [], 0
    for fn in (fetch_epic, fetch_gamerpower):
        try:
            found = fn(now)
            if fn.__name__ not in state["seeded_sources"] and not (args.post_initial or args.dry_run):
                for g in found:
                    state["posted_ids"].append(g["id"])
                    if g["norm"]:
                        state["posted_titles"][g["norm"]] = now_ts
                state["seeded_sources"].append(fn.__name__)
                print(f"seeded {len(found)} from {fn.__name__} silently")
                continue
            games.extend(found)
        except Exception as exc:
            errors += 1
            print(f"{fn.__name__}: {short_err(exc)}", file=sys.stderr)

    if errors == 2:
        state["consecutive_failures"] += 1
        if state["consecutive_failures"] >= 2 and not args.dry_run:
            alert_admin(tg_call, state, ADMIN_ID, "⚠️ freegames_bot: Epic & GamerPower failed twice.")
        if not args.dry_run:
            save_state(STATE_PATH, state)
        return 1
    state["consecutive_failures"] = 0

    seen_ids = set(state["posted_ids"])
    seen_titles = set(state["posted_titles"])
    for g in games:
        if g["id"] in seen_ids or (g["norm"] and g["norm"] in seen_titles) or g["id"] in state["pending"]:
            continue
        text = format_game(g)
        if args.dry_run:
            print(f"[DRY] {g['id']} ({g['norm']}) image={g.get('image') or '-'} "
                  f"plain_len={plain_len(text)}\n{text}\n")
            seen_ids.add(g["id"])
            if g["norm"]:
                seen_titles.add(g["norm"])
            continue
        state["pending"][g["id"]] = int(time.time())
        save_state(STATE_PATH, state)
        try:
            photo_url = raw_http_url(g.get("image"))
            sent = False
            if photo_url and plain_len(text) <= 1024:
                try:
                    safe_tg_call(tg_call, "sendPhoto", {
                        "chat_id": CHAT_ID,
                        "photo": photo_url,
                        "caption": text,
                        "parse_mode": "HTML",
                    })
                    sent = True
                except TelegramAPIError as exc:
                    # Only fall back on HTTP 400 (definitive photo/URL/caption
                    # rejection). Never on 429, 403, 5xx or ambiguous errors.
                    if exc.code != 400:
                        raise
                    print(
                        f"sendPhoto {g['id']} rejected ({short_err(exc)}); "
                        f"falling back to sendMessage",
                        file=sys.stderr,
                    )
            if not sent:
                safe_tg_call(tg_call, "sendMessage", {
                    "chat_id": CHAT_ID, "text": text, "parse_mode": "HTML",
                    "link_preview_options": {"is_disabled": False},
                })
            state["pending"].pop(g["id"], None)
            state["posted_ids"].append(g["id"])
            seen_ids.add(g["id"])
            if g["norm"]:
                state["posted_titles"][g["norm"]] = now_ts
                seen_titles.add(g["norm"])
            save_state(STATE_PATH, state)
        except TelegramAPIError as exc:
            if isinstance(exc.code, int) and 400 <= exc.code < 500:
                state["pending"].pop(g["id"], None)
                save_state(STATE_PATH, state)
            print(f"send {g['id']} failed: {short_err(exc)}", file=sys.stderr)
        except Exception as exc:
            print(f"send {g['id']} ambiguous: {short_err(exc)}", file=sys.stderr)

    state["posted_ids"] = state["posted_ids"][-500:]
    if not args.dry_run:
        save_state(STATE_PATH, state)
    return 0


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--post-initial", action="store_true")
    args = parser.parse_args()
    lock = acquire_lock(LOCK_PATH)
    if not lock:
        return 0
    return run(args)


if __name__ == "__main__":
    sys.exit(main())