# aba-lookup-bot

A small Discord bot that looks up an *ABA* player's in-game data through a
WebSocket bridge running inside a Roblox client — plus an owner-managed
**whitelist** to control who can use it.

## Requirements

- Python 3.11+
- A Discord bot application
- A Roblox executor to run `utils/aba-lookup.luau`

## Setup

1. **Create the bot application**

   - https://discord.com/developers/applications → *New Application* → *Bot*
   - Copy the **bot token**.
   - No privileged intents are required.
   - Invite it with the `bot` and `applications.commands` scopes.

2. **Configure `.env`**

   Copy `.env.example` to `.env` (one is created for you, empty) and fill it in:

   | Variable | Required | Description |
   | --- | --- | --- |
   | `DISCORD_TOKEN` | yes | Bot token. |
   | `OWNER_IDS` | yes | Comma-separated user IDs with permanent full access. |
   | `DEBUG_GUILDS` | no | Guild ID(s) for instant command sync while testing. Blank = global. |
   | `ADMIN_IDS` | no | Seed admin IDs (first run only). |
   | `WHITELIST_ENABLED` | no | `true`/`false`, default `true`. |
   | `ABA_WS_HOST` | no | Gateway bind address, default `0.0.0.0`. |
   | `ABA_WS_PORT` | no | Gateway port, default `8765`. |
   | `ABA_WS_TOKEN` | no | Shared secret for the Roblox client. Blank = no auth (local only). |
   | `GEMINI_API_KEY` | no | Gemini API key. Enables the Verity-style `/ask` answers. Blank = plain answers. |
   | `GEMINI_MODEL` | no | Gemini model for `/ask`, default `gemini-3.1-flash-lite-preview`. |

3. **Install and run**

   ```powershell
   pip install -r requirements.txt
   python main.py
   ```

## Releasing / security

`.env`, `data/`, and logs are gitignored and must never be committed. To build
a clean archive containing only tracked files:

```powershell
git archive --format=zip --output=aba-lookup-bot.zip HEAD
```

Rotate `DISCORD_TOKEN` and `GEMINI_API_KEY` if they were ever shared outside
`.env`.

## Commands

| Command | Who | Description |
| --- | --- | --- |
| `/aba-lookup user:<name or id> [type:<view>] [buttons:<true\|false>]` | admin / owner | Look up a player. Views: `general`, `transactions`, `purchases`, `match_logs`, `characters`, `skins`, `elo`, `quests`, `other`. `buttons` shows the view-switch buttons (default `false`). |
| `/aba-export user:<name or id> [section:<section>]` | admin / owner | Download that player's raw data as a JSON file. `section` defaults to `all`. Also: `character stats`, `general`, `transactions`, `purchases`, `match logs`, `skins`, `elo`, `quests`, `other`. |
| `/ask user:<name or id> data:<field>` | admin / owner | Fetch one field. Examples: `level`, `gold`, `charstats`, `CharStats.Deku.Time`, `matchhistory_ranked`. Dotted paths walk into the data; `level`, `gold`, `skins`, `characters`, etc. are aliases. Single values are phrased in Verity's voice when `GEMINI_API_KEY` is set. |
| `/scan [username:<name>]` | admin / owner | Toggle a username on the lobby watch list. Leave it empty to show the list. While the bot is running, watched names are checked every 8 seconds. |
| `/rank action:<add\|remove> user:@user` | owner | Grant or revoke admin access. |
| `/whitelist state:<on\|off>` | owner | Turn the whitelist check on or off. |
| `/get-ranks` | admin / owner | Show owners, admins and the whitelist state. |

> `OWNER_IDS` in `.env` always have access and can manage admins. Admins can
> use commands; when the whitelist is on, everyone else is denied.
> `/get-ranks` stays owner/admin-only even when the whitelist is turned off.

Admins and the whitelist switch are persisted in `data/ranks.json`
(gitignored). Delete that file to re-seed admins from `.env` on the next
start.

## Roblox gateway

The bot opens a WebSocket server at `ws://<ABA_WS_HOST>:<ABA_WS_PORT>/aba`.
The Lua script in `utils/aba-lookup.luau` connects out from your Roblox client
and answers lookup requests with in-game data.

1. Open `utils/aba-lookup.luau`.
2. Set at the top:

   ```lua
   local WS_URL   = "ws://127.0.0.1:8765/aba"
   local WS_TOKEN = ""  -- must equal ABA_WS_TOKEN in .env
   ```

3. Run it in your executor after ABA has loaded.
4. Run `/aba-lookup user:<player>`.

Notes:

- If the bot is on another machine (or ws:// to localhost fails from your
  executor), expose port 8765 through a tunnel and use that `wss://` URL.
- Only one Roblox client can be connected at a time; a new connection
  displaces the old one.
- Lookup results are cached in memory for 90 seconds and shared with
  `/aba-export`. A fresh search clears the previous cache; the cache is wiped
  when the bot restarts.
- Large results are chunked and reassembled by the bot automatically.
- The script gives up after 60s; the bot waits 75s. If a lookup times out,
  watch the executor console — the script prints `[aba-lookup] ...` lines for
  every stage (`job queued` → `HistoryShow found` → `hooked GetInfo` →
  `GetInfo` → `sending result`). The last line tells you where it stopped.

## Party scan

Separate from lookups. The bot opens a second WebSocket server at
`ws://<SCAN_WS_HOST>:<SCAN_WS_PORT>/scan` (default `ws://127.0.0.1:8766/scan`).
`utils/aba-scan.luau` connects to that and does not touch the lookup script,
so both can run in the same Roblox client.

1. Open `utils/aba-scan.luau`.
2. Run it in your executor after ABA has loaded.
3. `/scan username:<player>` adds them. Run it again to remove them.
4. The Discord user who added the name is saved. They get a DM when that
   player is found, and another DM every `SCAN_REALERT` seconds (default 8)
   while they stay in a lobby. The DM includes the party leader and the other
   players in that party folder. A leave is only sent once.

## Project layout

```
main.py                bot startup, global whitelist guard, error handler
config.py              .env parsing + shared constants
cogs/aba.py            /aba-lookup, /aba-export, all views, paginator
cogs/scan.py           /scan lobby watch list
cogs/ranks.py          /rank, /whitelist, /get-ranks
utils/aba_gateway.py   WebSocket server for the lookup bridge
utils/scan_gateway.py  WebSocket server for the party scanner
utils/scans.py         data/scans.json watch list
utils/ranks.py         data/ranks.json store
utils/helpers.py       embeds, HTTP helper, time parsing
utils/logger.py        logging -> stdout + bot.log
utils/aba-skins.json   skin catalog used by the "skins" view
utils/aba-lookup.luau  Roblox-side lookup script
utils/aba-scan.luau    Roblox-side party scanner (separate)
data/ranks.json        runtime rank storage (created on first run)
data/scans.json        lobby watch list (created on first toggle)
```
