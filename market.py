"""Everything that talks to the marketplace bot through a user account.

Flow seen in the screen recording:
    /shop  ->  [Daily Deals]  ->  [Waifus]  ->  "DAILY WAIFU DEALS!" page
              (text + Current Balance + Refresh button + sphere buttons + back arrow)
"""
import asyncio
import io
import time
from dataclasses import dataclass

from telethon import errors

from utils import parse_balance

POLL = 0.7


class FlowError(Exception):
    pass


# ---------------------------------------------------------------- button helpers
def find_button(msg, needle: str):
    """(row, col) of the first callback button whose text contains `needle` (case-insensitive)."""
    n = needle.lower()
    for r, row in enumerate(msg.buttons or []):
        for c, b in enumerate(row):
            if b.data is not None and n in (b.text or "").lower():
                return r, c
    return None


def locate_button(msg, data: bytes, prefer: tuple[int, int] | None = None):
    """Find a callback button by its callback data (survives layout changes)."""
    rows = msg.buttons or []
    if prefer:
        r, c = prefer
        if r < len(rows) and c < len(rows[r]) and rows[r][c].data == data:
            return r, c
    for r, row in enumerate(rows):
        for c, b in enumerate(row):
            if b.data == data:
                return r, c
    return None


def signature(m):
    btns = tuple((b.text, b.data) for row in (m.buttons or []) for b in row)
    return (m.raw_text or "", getattr(m.photo, "id", None), getattr(m.document, "id", None), btns)


# ---------------------------------------------------------------- waiting / clicking
async def wait_for(client, peer, pred, min_id: int, timeout: float = 20.0):
    """Poll the latest messages of the chat until one newer than `min_id` satisfies `pred`."""
    end = time.monotonic() + timeout
    while True:
        for m in await client.get_messages(peer, limit=6):  # newest first
            if m.id > min_id and not m.out and pred(m):
                return m
        if time.monotonic() >= end:
            return None
        await asyncio.sleep(POLL)


async def press(msg, r: int, c: int) -> str | None:
    """Click a callback button. Returns the bot's popup/toast text if it showed one."""
    try:
        answer = await msg.click(r, c)
    except (errors.BotResponseTimeoutError, asyncio.TimeoutError):
        return None
    return getattr(answer, "message", None)


async def click_capture(client, peer, msg, r: int, c: int, timeout: float = 15.0):
    """Click button (r, c) and return (resulting_message_or_None, toast_text_or_None).

    The marketplace bot normally EDITS the same message; if it sends a new one instead we return that.
    """
    before = signature(msg)
    newest = await client.get_messages(peer, limit=1)
    base_id = newest[0].id if newest else msg.id
    toast = await press(msg, r, c)

    end = time.monotonic() + timeout
    found = None
    while time.monotonic() < end:
        await asyncio.sleep(POLL)
        cur = await client.get_messages(peer, ids=msg.id)
        if cur is not None and signature(cur) != before:
            found = cur
            break
        fresh = [m for m in await client.get_messages(peer, limit=3) if m.id > base_id and not m.out]
        if fresh:
            found = fresh[0]
            break
    if found is None:
        return None, toast
    await asyncio.sleep(1.0)  # let a possible second edit land
    return (await client.get_messages(peer, ids=found.id)) or found, toast


# ---------------------------------------------------------------- the daily-deals flow
async def fetch_deals(client, peer, category: str):
    """Run /shop -> Daily Deals -> <category>. Returns (deals_message, balance_or_None)."""
    sent = await client.send_message(peer, "/shop")

    shop = await wait_for(client, peer, lambda m: find_button(m, "daily deals"), sent.id)
    if shop is None:
        raise FlowError("/shop menu did not appear (wrong MARKET_BOT username, bot not started, or bot is slow)")
    await press(shop, *find_button(shop, "daily deals"))

    cat = await wait_for(client, peer, lambda m: find_button(m, category), sent.id)
    if cat is None:
        raise FlowError(f"'{category}' button did not appear after Daily Deals")
    await press(cat, *find_button(cat, category))

    deals = await wait_for(client, peer, lambda m: "current balance" in (m.raw_text or "").lower(), sent.id)
    if deals is None:
        raise FlowError("daily deals page did not load")
    await asyncio.sleep(0.4)
    deals = (await client.get_messages(peer, ids=deals.id)) or deals
    return deals, parse_balance(deals.raw_text)


async def ensure_button(client, peer, msg, data: bytes, prefer=None):
    """Make sure `data` is clickable on `msg`; if the bot is showing another view, go back with the arrow."""
    for _ in range(2):
        pos = locate_button(msg, data, prefer)
        if pos:
            return msg, pos
        back = find_button(msg, "←") or find_button(msg, "back")
        if not back:
            break
        res, _toast = await click_capture(client, peer, msg, *back, timeout=10)
        if res is None:
            break
        msg = res
    return msg, None


# ---------------------------------------------------------------- forwarding
async def forward_or_copy(client, peer, msg):
    """Forward the message; if forwarding is blocked, re-send a copy instead."""
    try:
        return await client.forward_messages(peer, msg)
    except errors.RPCError as first:
        try:
            if msg.photo:
                buf = io.BytesIO(await client.download_media(msg, file=bytes))
                buf.name = "deals.jpg"
                return await client.send_file(peer, buf, caption=msg.raw_text, formatting_entities=msg.entities)
            return await client.send_message(peer, msg.raw_text, formatting_entities=msg.entities)
        except errors.RPCError:
            raise first
