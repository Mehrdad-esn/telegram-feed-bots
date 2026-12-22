# telegram-feed-bots

Three zero-LLM, stdlib-only Python bots that turn public feeds into clean
Telegram channel posts. No dependencies, no framework, no AI calls in the
loop — each bot is a plain script you run from cron or any scheduler.

## Live demos

- **[@ShipLogDev](https://t.me/ShipLogDev)** — stable releases of 23 popular
  open-source AI & dev tools (uv, ruff, CPython, Ollama, Claude Code, Codex,
  VS Code, Bun, Deno, Django, React, Tailwind…), pre-releases filtered out.
  Bluesky mirror: [@shiplogdev.bsky.social](https://bsky.app/profile/shiplogdev.bsky.social)
- **[@IsItDownDev](https://t.me/IsItDownDev)** — outage & recovery alerts for
  OpenAI, Claude, GitHub, Cloudflare, Vercel and npm; one message per
  incident, updates as replies to the original message.
- **[@ClaimFreePC](https://t.me/ClaimFreePC)** — 100%-off limited-time PC
  games from Epic Games, Steam and GOG, posted with cover art. No DLC spam,
  no demos, no raffles. Bluesky mirror: [@claimfreepc.bsky.social](https://bsky.app/profile/claimfreepc.bsky.social)

## The bots

| Script | Source | What it posts |
|---|---|---|
| `releases_bot.py` | GitHub Atom feeds | Stable releases only; prerelease regex + per-repo tag allowlists, per-repo silent seeding |
| `status_bot.py` | Statuspage v2 JSON | New incidents, updates as replies, recovery; seeds from both `incidents.json` and `unresolved.json` |
| `freegames_bot.py` | Epic Games + GamerPower APIs | Free-to-keep games with `sendPhoto` cover art and a quality gate |

Shared core in `common_tg.py`: HTTP with gzip/ETag handling, atomic JSON
state, file locking, Telegram caller with 429 handling, admin alerting.

Design rules that keep the feeds clean:

- **Seed silently first.** The first run records everything that already
  exists and posts nothing; only genuinely new items are posted. New
  sources added later seed themselves the same way.
- **Pending markers before sending**, so a lost response never duplicates
  a post.
- **Fail closed.** A bad fetch skips the run instead of posting wrong data.
- **Photo fallback only on HTTP 400** — never on 429/5xx/timeout, where the
  photo post may already have landed.

## Run it

Python 3.11+, standard library only.

```bash
export TELEGRAM_BOT_TOKEN="123456:your-bot-token"
export TELEGRAM_ADMIN_CHAT_ID="your-chat-id"   # optional, for failure alerts

python3 releases_bot.py --dry-run   # preview, posts nothing, writes no state
python3 releases_bot.py             # first run seeds silently
```

Each bot needs its own bot token and channel; set the chat id with
`STATUS_CHAT_ID`, `FREEGAMES_CHAT_ID` or `RELEASES_CHAT_ID`. Schedule each
script every 15 minutes; internal poll gates keep source requests polite
(status ~15 min, releases and free games effectively hourly).

## License

MIT

## Disclosure

These bots were built with heavy AI assistance (vibe-coded, then reviewed,
tested and iterated in production). The design decisions and failure modes
described above are real and came from running them live; the code is open
for anyone to inspect.
