# IAC multi-account control bot

One Telegram **control bot** (Bot API, aiogram) + many logged-in **user accounts** (Telethon).
You talk to the control bot; it makes the accounts work.

## Setup
1. `pip install -r requirements.txt` (Python 3.10+, 3.11/3.12 recommended)
2. `python genkey.py` → copy the output into `SESSION_KEY`
3. Copy `env.example` to `.env` and fill it (`BOT_TOKEN`, `API_ID`, `API_HASH`, `ADMIN_ID`, `SESSION_KEY`, **`MARKET_BOT`**).
4. `python main.py`
5. In Telegram open your control bot → `/start` → `/login` for each account.
6. Add the control bot to the target group (so it can post the menu copy there).

## Commands
| Command | What happens |
|---|---|
| `/login` | phone → code (send as `1 2 3 4 5`) → 2FA password if any |
| `/accounts`, `/logout id` | list / remove accounts you can use |
| `/setchat <chat>` | remember a target chat (id like `-1002842636691` or `@name`) |
| `/deals [chat]` | every account: `/shop` → Daily Deals → Waifus, **notes its Current Balance**, **forwards** the deals message to the chat; the bot posts a **copy of the message with the same sphere/Refresh/← buttons** |
| tap a button on a copy | that account taps the **same button** on the real bot; the bot's exact reply (photo + text + buttons) is sent to **you** by the control bot |
| `/xgive <message link>` | every account re-reads its balance, then replies `/xgive <balance>` to that message |
| `/harem [chat]` | toggle menu → pick accounts → each sends `/harem` |
| `/gift y <message link>` | toggle menu → pick accounts → each replies `/gift y` to that message |
| `/balance [refresh]` | saved balances per account + total |
| Admin: `/adduser id`, `/removeuser id`, `/users`, `/backup` | max 3 extra users |

**Permissions:** the admin (`ADMIN_ID`) can use every account. The 3 extra users only see and use accounts *they* logged in.

## Deploying on a free host
* Start command: `python main.py` (a `Procfile` and `Dockerfile` are included).
* Set every variable from `env.example` in the host's environment panel. If the host insists on a web port, also set `PORT`.
* Put `DATA_DIR` on **persistent storage**. Free hosts often wipe the disk on restart: then all logins vanish.
  If you can't, run `/backup` regularly (sessions inside are encrypted; keep `SESSION_KEY` – without it the backup is useless).

## Known limits / things to watch
1. **`MARKET_BOT` must be set** to the marketplace bot's username (not visible in the recording). Every account must have started that bot once.
2. **Login code:** if you type the code as plain digits, Telegram may cancel it. Send it spaced (`1 2 3 4 5`). Using one `API_ID` for many accounts raises ban/flood risk; the bot adds random pauses between accounts.
3. **Menu copies live in memory.** After a restart old copies say "expired" - run `/deals` again. The same happens if the market bot changes the deals (new waifus after a refresh/reset).
4. **Buy / Refresh spend Extols**, so tapping them on a copy first asks for a confirmation in your DM (pattern is `CONFIRM_BUTTON_PATTERN`).
5. The accounts must be **members of the target chat**; the control bot must be a member to post the menu copy there (otherwise copies come to your DM).
6. Each account is processed one action at a time. Don't use the same account manually in Telegram while the bot is tapping through the shop - the market bot has one shared message state.
7. Custom/premium emoji and some formatting may fall back to plain text in the copy (Bot API limit).
8. Stored sessions give **full control of those accounts**. They are encrypted, but anyone with your host variables + database can use them. Only add accounts whose owners agreed.
9. `/xgive` sends `/shop` from every account and takes about 5-10 s per account (3 at a time by default).
10. Free hosts: low RAM (idle accounts disconnect after 5 min), sleeping processes, wiped disks - see "Deploying" above.
