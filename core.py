"""Shared application state + small helpers used by handlers and flows."""
import asyncio
import logging
import random
import re
import time
from dataclasses import dataclass, field

from aiogram import Bot
from telethon import TelegramClient, errors

from config import Config
from db import DB, Account
from market import FlowError
from mirror import MirrorStore
from security import Crypt
from userbots import AccountDead, NotInChat, Pool
from utils import parse_chat_ref

log = logging.getLogger("app")


@dataclass
class Pending:
    """A toggle-menu waiting for the user to choose accounts (/harem, /gift)."""
    kind: str
    user_id: int
    acc_ids: list[int]
    chat_ref: int | str
    text: str
    reply_to: int | None
    selected: set[int] = field(default_factory=set)
    created: float = field(default_factory=time.time)


@dataclass
class LoginCtx:
    step: str                      # phone | code | password
    client: TelegramClient | None = None
    phone: str = ""
    code_hash: str = ""
    created: float = field(default_factory=time.time)

    async def close(self) -> None:
        if self.client is not None:
            try:
                await self.client.disconnect()
            except Exception:  # noqa: BLE001
                pass
            self.client = None


class App:
    def __init__(self, cfg: Config, db: DB, crypt: Crypt, bot: Bot, pool: Pool):
        self.cfg, self.db, self.crypt, self.bot, self.pool = cfg, db, crypt, bot, pool
        self.mirrors = MirrorStore()
        self.pendings: dict[str, Pending] = {}
        self.logins: dict[int, LoginCtx] = {}
        self._confirm_re = re.compile(cfg.confirm_pattern, re.IGNORECASE)

    # ------------------------------------------------------------ roles
    def role_of(self, uid: int | None) -> str | None:
        if uid is None:
            return None
        if uid == self.cfg.admin_id:
            return "admin"
        return "user" if self.db.is_user(uid) else None

    def can_use(self, uid: int, acc: Account) -> bool:
        return uid == self.cfg.admin_id or acc.owner_id == uid

    def visible(self, uid: int) -> list[Account]:
        """Admin sees every account; everyone else only the accounts they logged in."""
        return self.db.list_accounts(None if uid == self.cfg.admin_id else uid)

    def usable(self, uid: int) -> list[Account]:
        return [a for a in self.visible(uid) if a.status == "ok"]

    # ------------------------------------------------------------ misc
    def needs_confirm(self, button_text: str) -> bool:
        return bool(self._confirm_re.search(button_text or ""))

    def chat_for(self, uid: int, arg: str | None):
        """Resolve the target chat: explicit argument > user's last chat > DEFAULT_CHAT_ID."""
        if arg and arg.strip():
            ref = parse_chat_ref(arg.split()[0])
            if ref is None:
                return None, "Send the chat as an id like <code>-1001234567890</code> or <code>@username</code>."
            self.db.set_setting(uid, "chat", str(ref))
            return ref, None
        saved = self.db.get_setting(uid, "chat") or self.cfg.default_chat
        ref = parse_chat_ref(saved) if saved else None
        if ref is None:
            return None, "No target chat yet. Add it: <code>/setchat -1001234567890</code> (or put it after the command)."
        return ref, None

    async def housekeeping(self) -> None:
        while True:
            await asyncio.sleep(60)
            now = time.time()
            for t in [t for t, p in self.pendings.items() if now - p.created > 600]:
                self.pendings.pop(t, None)
            for uid in [u for u, c in self.logins.items() if now - c.created > 300]:
                ctx = self.logins.pop(uid, None)
                if ctx:
                    await ctx.close()
                    try:
                        await self.bot.send_message(uid, "⌛ Login timed out. Start again with /login")
                    except Exception:  # noqa: BLE001
                        pass


def describe_error(e: BaseException) -> str:
    if isinstance(e, AccountDead):
        return f"🔒 {e}"
    if isinstance(e, NotInChat):
        return f"🚪 {e}"
    if isinstance(e, FlowError):
        return f"⚠️ {e}"
    if isinstance(e, errors.FloodWaitError):
        return f"⏱ Telegram flood-wait {e.seconds}s - try again later"
    if isinstance(e, errors.SlowModeWaitError):
        return f"⏱ slow-mode active, wait {e.seconds}s"
    if isinstance(e, (errors.ChatWriteForbiddenError, errors.UserBannedInChannelError)):
        return "🚫 this account may not write in that chat"
    if isinstance(e, errors.RPCError):
        return f"Telegram error: {type(e).__name__}"
    if isinstance(e, (ConnectionError, asyncio.TimeoutError, OSError)):
        return f"network problem ({type(e).__name__})"
    return f"{type(e).__name__}: {e}"


async def run_many(app: App, accounts: list[Account], fn):
    """Run `fn(account)` for every account with limited parallelism + random pauses (anti-flood).

    Returns a list of (account, result, exception) in the original order.
    """
    sem = asyncio.Semaphore(app.cfg.concurrency)

    async def one(i: int, acc: Account):
        async with sem:
            if i:
                await asyncio.sleep(random.uniform(app.cfg.delay_min, app.cfg.delay_max))
            try:
                return acc, await fn(acc), None
            except Exception as exc:  # noqa: BLE001
                log.warning("account #%s failed: %r", acc.id, exc)
                return acc, None, exc

    return await asyncio.gather(*(one(i, a) for i, a in enumerate(accounts)))
