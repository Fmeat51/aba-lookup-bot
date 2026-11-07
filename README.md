# aba-lookup-bot

A small Discord bot that exposes a single feature: **`/aba-lookup`**, which
looks up an *ABA* player's in-game data through a WebSocket bridge running
inside a Roblox client — plus an owner-managed **whitelist** to control who
can use it.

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
   | `WHITELISTED_IDS` | no | Seed whitelisted IDs (first run only). |
   | `WHITELIST_ENABLED` | no | `true`/`false`, default `true`. |
   | `ABA_WS_HOST` | no | Gateway bind address, default `0.0.0.0`. |
   | `ABA_WS_PORT` | no | Gateway port, default `8765`. |
   | `ABA_WS_TOKEN` | no | Shared secret for the Roblox client. Blank = no auth (local only). |

3. **Install and run**

   ```powershell
   pip install -r requirements.txt
   python main.py
   ```

## Commands

| Command | Who | Description |
| --- | --- | --- |
| `/aba-lookup user:<name or id> [type:<view>]` | whitelisted | Look up a player. Views: `general`, `transactions`, `purchases`, `match_logs`, `characters`, `skins`, `elo`, `quests`, `other`. |
| `/rank action:<add\|remove> rank:<admin\|whitelisted> user:@user` | owner | Grant or revoke a rank. |
| `/whitelist state:<on\|off>` | owner | Turn the whitelist check on or off. |
| `/get-ranks` | whitelisted | Show owners, admins and whitelisted users. |

> `OWNER_IDS` in `.env` is always treated as owner and cannot be removed with
> `/rank`, so you can never lock yourself out.

Ranks are persisted in `data/ranks.json` (gitignored). Delete that file to
re-seed admins/whitelisted users from `.env` on the next start.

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
- Large results are chunked and reassembled by the bot automatically.

## Project layout

```
main.py                bot startup, global whitelist guard, error handler
config.py              .env parsing + shared constants
cogs/aba.py            /aba-lookup, all views, paginator
cogs/ranks.py          /rank, /whitelist, /get-ranks
utils/aba_gateway.py   WebSocket server for the Roblox bridge
utils/ranks.py         data/ranks.json store
utils/helpers.py       embeds, HTTP helper, time parsing
utils/logger.py        logging -> stdout + bot.log
utils/aba-skins.json   skin catalog used by the "skins" view
utils/aba-lookup.luau  Roblox-side bridge script
data/ranks.json        runtime rank storage (created on first run)
```
