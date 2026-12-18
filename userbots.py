"""Pool of Telethon user-account clients (one per logged-in account).

* Clients connect lazily and are closed after IDLE_DISCONNECT seconds (keeps RAM low on free hosts).
* One asyncio.Lock per account, so two actions never fight over the same account's chat with the market bot.
* receive_updates=False: we never need incoming updates, only request/response calls.
"""
import asyncio
import logging
import time
from contextlib import asynccontextmanager

from telethon import TelegramClient, errors
from telethon.sessions import StringSession

from config import Config
from db import DB, Account
from security import Crypt

log = logging.getLogger("pool")


class AccountDead(Exception):
    """Session revoked / account banned / account removed."""


class NotInChat(Exception):
    """Account cannot see the target chat (not a member, wrong id, private chat ...)."""


def new_client(cfg: Config, session: str = "") -> TelegramClient:
    return TelegramClient(
        StringSession(session),
        cfg.api_id,
        cfg.api_hash,
        device_model="Account Manager",
        app_version="1.0",
        receive_updates=False,
        flood_sleep_threshold=30,
        request_retries=3,
        connection_retries=3,
        retry_delay=2,
        auto_reconnect=True,
    )


_DEAD_ERRORS = (
    errors.AuthKeyUnregisteredError,
    errors.SessionRevokedError,
    errors.SessionExpiredError,
    errors.UserDeactivatedError,
    errors.UserDeactivatedBanError,
)


class Pool:
    def __init__(self, cfg: Config, db: DB, crypt: Crypt):
        self.cfg, self.db, self.crypt = cfg, db, crypt
        self._clients: dict[int, TelegramClient] = {}
        self._locks: dict[int, asyncio.Lock] = {}
        self._last: dict[int, float] = {}
        self._orig: dict[int, str] = {}
        self._peers: dict[tuple[int, str], object] = {}

    # ------------------------------------------------------------------ lifecycle
    def _lock(self, acc_id: int) -> asyncio.Lock:
        return self._locks.setdefault(acc_id, asyncio.Lock())

    @asynccontextmanager
    async def use(self, acc_id: int):
        """`async with pool.use(id) as client:` -> exclusive, connected, authorised client."""
        async with self._lock(acc_id):
            try:
                client = await self._ensure(acc_id)
                try:
                    yield client
                finally:
                    self._last[acc_id] = time.monotonic()
            except _DEAD_ERRORS as exc:
                self.db.set_status(acc_id, "dead")
                await self._drop(acc_id)
                raise AccountDead(f"session no longer valid ({type(exc).__name__}) - log in again") from exc

    async def _ensure(self, acc_id: int) -> TelegramClient:
        acc = self.db.get_account(acc_id)
        if acc is None:
            raise AccountDead("account was removed")
        if acc.status != "ok":
            raise AccountDead("session expired - log in again with /login")
        client = self._clients.get(acc_id)
        if client is None:
            session = self.crypt.decrypt(acc.session_enc)
            client = new_client(self.cfg, session)
            self._clients[acc_id] = client
            self._orig[acc_id] = session
        if not client.is_connected():
            await client.connect()
            if not await client.is_user_authorized():
                self.db.set_status(acc_id, "dead")
                await self._drop(acc_id)
                raise AccountDead("session no longer valid - log in again with /login")
        return client

    async def _drop(self, acc_id: int) -> None:
        client = self._clients.pop(acc_id, None)
        self._orig.pop(acc_id, None)
        if client is not None:
            try:
                await client.disconnect()
            except Exception:  # noqa: BLE001
                pass

    async def _disconnect_saving(self, acc_id: int) -> None:
        client = self._clients.get(acc_id)
        if client is None:
            return
        try:
            current = client.session.save()
            if current and current != self._orig.get(acc_id):  # auth key / DC may have changed
                self.db.update_session(acc_id, self.crypt.encrypt(current))
        except Exception:  # noqa: BLE001
            log.exception("could not persist refreshed session for #%s", acc_id)
        await self._drop(acc_id)

    async def reaper(self) -> None:
        while True:
            await asyncio.sleep(30)
            now = time.monotonic()
            for acc_id in list(self._clients):
                lock = self._lock(acc_id)
                if lock.locked() or now - self._last.get(acc_id, now) < self.cfg.idle_disconnect:
                    continue
                async with lock:
                    await self._disconnect_saving(acc_id)

    async def aclose(self) -> None:
        for acc_id in list(self._clients):
            async with self._lock(acc_id):
                await self._disconnect_saving(acc_id)

    async def terminate(self, acc: Account) -> None:
        """Log the session out on Telegram's side (best effort) and forget the account."""
        async with self._lock(acc.id):
            try:
                if acc.status == "ok":
                    client = await self._ensure(acc.id)
                    await client.log_out()
            except Exception:  # noqa: BLE001
                log.info("log_out failed for #%s (already revoked?)", acc.id)
            await self._drop(acc.id)
            self.db.delete_account(acc.id)
            for key in [k for k in self._peers if k[0] == acc.id]:
                self._peers.pop(key, None)

    # ------------------------------------------------------------------ peers
    async def resolve_peer(self, acc_id: int, client: TelegramClient, ref: int | str):
        """Return an input peer for a chat id / @username as seen by THIS account."""
        key = (acc_id, str(ref))
        if key in self._peers:
            return self._peers[key]
        peer = None
        if isinstance(ref, str):
            try:
                peer = await client.get_input_entity(ref)
            except (ValueError, errors.UsernameNotOccupiedError, errors.UsernameInvalidError):
                peer = None
        else:
            try:
                peer = await client.get_input_entity(ref)
            except ValueError:
                peer = None
            if peer is None:
                # StringSession keeps no entity cache -> walk the dialogs until the chat shows up.
                async for dialog in client.iter_dialogs(ignore_migrated=True):
                    if dialog.id == ref:
                        peer = dialog.input_entity
                        break
        if peer is None:
            raise NotInChat(f"this account cannot see chat {ref} (not a member / wrong id)")
        self._peers[key] = peer
        return peer

    async def market_peer(self, acc_id: int, client: TelegramClient):
        return await self.resolve_peer(acc_id, client, self.cfg.market_bot)
