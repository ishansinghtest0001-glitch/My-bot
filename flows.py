"""The multi-step actions that combine the userbot pool, the market bot and the control bot."""
import asyncio
import logging
import re
import time

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError

from core import App, describe_error
from db import Account
from market import (POLL, FlowError, click_capture, ensure_button, fetch_deals, forward_or_copy, press,
                    signature)
from mirror import deliver, prepare_payload
from utils import MsgLink, esc, parse_balance

log = logging.getLogger("flows")


def _max_bytes(app: App) -> int:
    return app.cfg.max_media_mb * 1024 * 1024


# ---------------------------------------------------------------- /deals
async def deals_one(app: App, acc: Account, chat_ref, dm_chat: int) -> str:
    """Open the daily deals on one account, note its balance, forward to chat, post the menu copy."""
    async with app.pool.use(acc.id) as client:
        market = await app.pool.market_peer(acc.id, client)
        deals, balance = await fetch_deals(client, market, app.cfg.market_category)
        if balance is not None:
            app.db.set_balance(acc.id, balance)
        peer = await app.pool.resolve_peer(acc.id, client, chat_ref)
        await forward_or_copy(client, peer, deals)
        payload = await prepare_payload(client, deals, acc.id, _max_bytes(app))

    # --- the control bot posts the copy of the menu (outside the userbot lock)
    target = chat_ref if app.cfg.mirror_to == "chat" else dm_chat
    where = "chat" if target == chat_ref else "your DM"
    try:
        await deliver(app.bot, app.mirrors, target, payload, acc.label)
    except (TelegramForbiddenError, TelegramBadRequest) as exc:
        if target == dm_chat:
            raise
        log.info("bot cannot post in %s (%s) -> DM fallback", chat_ref, exc)
        await deliver(app.bot, app.mirrors, dm_chat, payload, acc.label)
        where = "your DM (bot can't post in that chat - add it there)"
    bal = f"Є{balance}" if balance is not None else "balance not found"
    return f"{bal} · forwarded · menu in {where}"


async def balance_one(app: App, acc: Account) -> int | None:
    async with app.pool.use(acc.id) as client:
        market = await app.pool.market_peer(acc.id, client)
        _deals, balance = await fetch_deals(client, market, app.cfg.market_category)
    if balance is None:
        raise FlowError("could not read 'Current Balance' from the deals page")
    app.db.set_balance(acc.id, balance)
    return balance


# ---------------------------------------------------------------- /xgive
async def xgive_one(app: App, acc: Account, link: MsgLink) -> str:
    """Read the CURRENT balance, then reply '/xgive <balance>' to the linked message."""
    async with app.pool.use(acc.id) as client:
        market = await app.pool.market_peer(acc.id, client)
        _deals, balance = await fetch_deals(client, market, app.cfg.market_category)
        if balance is None:
            raise FlowError("could not read the balance (not sending anything)")
        app.db.set_balance(acc.id, balance)
        if balance <= 0:
            return "balance is 0 - skipped"
        peer = await app.pool.resolve_peer(acc.id, client, link.chat)
        await client.send_message(peer, f"/xgive {balance}", reply_to=link.msg_id)
    return f"sent /xgive {balance}"


# ---------------------------------------------------------------- generic reply / send
# "." tolerates stylised fonts: the bot's button reads "CONꜰIRM", not a plain "CONFIRM"
_CONFIRM_RE = re.compile(r"con.?irm", re.IGNORECASE)
_CANCEL_RE = re.compile(r"can.?el", re.IGNORECASE)


def _pick_confirm(msg):
    """(row, col) of the Confirm callback button (never Cancel), or None."""
    for r, row in enumerate(msg.buttons or []):
        for c, b in enumerate(row):
            text = b.text or ""
            if b.data is None or "\u274c" in text or _CANCEL_RE.search(text):
                continue
            if "\u2705" in text or _CONFIRM_RE.search(text):
                return r, c
    return None


async def _is_from(msg, username: str) -> bool:
    sender = await msg.get_sender()
    return sender is not None and (getattr(sender, "username", None) or "").lower() == username.lower()


async def confirm_gift(app: App, client, peer, sent_id: int, timeout: float = 25.0) -> str:
    """Wait for the gift bot's reply to OUR /gift message and tap its Confirm button with the same account."""
    bot_name = app.cfg.gift_bot
    end = time.monotonic() + timeout
    target = None
    while target is None:
        for m in await client.get_messages(peer, limit=10):  # newest first
            if m.id <= sent_id or m.out:
                continue
            replied_to = m.reply_to.reply_to_msg_id if m.reply_to else None
            if replied_to is not None and replied_to != sent_id:
                continue  # answer to another account's /gift in the same chat
            pos = _pick_confirm(m)
            if pos is not None and await _is_from(m, bot_name):
                target = (m, pos)
                break
        if target is None:
            if time.monotonic() >= end:
                raise FlowError(f"/gift was sent, but no Confirm button from @{bot_name} appeared in {int(timeout)}s")
            await asyncio.sleep(POLL)

    msg, (r, c) = target
    before = signature(msg)
    toast = await press(msg, r, c)

    outcome = toast
    for _ in range(10):  # the bot usually edits the same message with the result
        await asyncio.sleep(POLL)
        cur = await client.get_messages(peer, ids=msg.id)
        if cur is not None and signature(cur) != before:
            outcome = " ".join((cur.raw_text or "").split())
            break
    outcome = (outcome or "").strip()
    return f"confirmed \u2705 ({outcome[:90]})" if outcome else "confirmed \u2705"


async def send_one(app: App, acc: Account, chat_ref, text: str, reply_to: int | None) -> str:
    async with app.pool.use(acc.id) as client:
        peer = await app.pool.resolve_peer(acc.id, client, chat_ref)
        sent = await client.send_message(peer, text, reply_to=reply_to)
        if text.lstrip().lower().startswith("/gift"):
            return f"sent {text} · " + await confirm_gift(app, client, peer, sent.id)
    return f"sent {text}"


# ---------------------------------------------------------------- tapping a mirrored button
async def perform_click(app: App, user_id: int, mid: str, r: int, c: int) -> None:
    """The account presses the same button on the real marketplace message; the bot's answer goes to `user_id`."""
    mirror = app.mirrors.get(mid)
    if mirror is None:
        await app.bot.send_message(user_id, "⌛ That menu expired - run /deals again.")
        return
    acc = app.db.get_account(mirror.acc_id)
    kind, text, data = mirror.buttons.get((r, c), (None, None, None))
    if acc is None or kind != "cb":
        return

    toast, payload = None, None
    try:
        async with app.pool.use(acc.id) as client:
            market = await app.pool.market_peer(acc.id, client)
            msg = await client.get_messages(market, ids=mirror.msg_id)
            if msg is None:
                raise FlowError("the original market message is gone - run /deals again")
            msg, pos = await ensure_button(client, market, msg, data, prefer=(r, c))
            if pos is None:
                raise FlowError("that menu is outdated (deals changed) - run /deals again")
            result, toast = await click_capture(client, market, msg, *pos)
            if result is not None:
                bal = parse_balance(result.raw_text)
                if bal is not None:
                    app.db.set_balance(acc.id, bal)
                payload = await prepare_payload(client, result, acc.id, _max_bytes(app))
    except Exception as exc:  # noqa: BLE001
        log.warning("click failed for #%s: %r", acc.id, exc)
        await app.bot.send_message(user_id, f"❌ <b>{esc(acc.label)}</b> · {esc(describe_error(exc))}", parse_mode="HTML")
        return

    if toast:
        await app.bot.send_message(user_id, f"ℹ️ <b>{esc(acc.label)}</b> · market bot says: {esc(toast)}", parse_mode="HTML")
    if payload is not None:
        await deliver(app.bot, app.mirrors, user_id, payload, acc.label)
    elif not toast:
        await app.bot.send_message(
            user_id, f"⚠️ <b>{esc(acc.label)}</b> · no reply from the market bot after the tap.", parse_mode="HTML"
        )
