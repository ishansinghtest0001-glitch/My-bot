"""Copy a marketplace message (text + media + inline-button menu) into the control bot.

The copy keeps the exact button layout. Each callback button gets a short id so that when someone taps it
we know which account / which market message / which button to press.  Button taps are handled in handlers.py.
"""
import html
import secrets
import time
from dataclasses import dataclass

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import BufferedInputFile, InlineKeyboardButton, InlineKeyboardMarkup
from telethon.extensions import html as tl_html

ButtonSnap = dict  # {(row, col): ("cb", text, data_bytes) | ("url", text, url)}


@dataclass
class Mirror:
    acc_id: int
    msg_id: int
    buttons: ButtonSnap
    created: float


class MirrorStore:
    def __init__(self, ttl: int = 12 * 3600, cap: int = 800):
        self._d: dict[str, Mirror] = {}
        self.ttl, self.cap = ttl, cap

    def add(self, acc_id: int, msg_id: int, buttons: ButtonSnap) -> str:
        self.purge()
        while True:
            mid = secrets.token_hex(3)
            if mid not in self._d:
                break
        self._d[mid] = Mirror(acc_id, msg_id, buttons, time.time())
        return mid

    def get(self, mid: str) -> Mirror | None:
        m = self._d.get(mid)
        if m and time.time() - m.created > self.ttl:
            self._d.pop(mid, None)
            return None
        return m

    def purge(self) -> None:
        now = time.time()
        for k in [k for k, v in self._d.items() if now - v.created > self.ttl]:
            self._d.pop(k, None)
        if len(self._d) > self.cap:  # drop oldest
            for k, _ in sorted(self._d.items(), key=lambda kv: kv[1].created)[: len(self._d) - self.cap]:
                self._d.pop(k, None)


@dataclass
class Payload:
    acc_id: int
    msg_id: int
    html: str
    plain: str
    media: bytes | None
    kind: str | None        # photo | video | animation | document
    filename: str
    buttons: ButtonSnap


def snapshot_buttons(msg) -> ButtonSnap:
    snap: ButtonSnap = {}
    for r, row in enumerate(msg.buttons or []):
        for c, b in enumerate(row):
            if b.data is not None:
                snap[(r, c)] = ("cb", b.text or "", b.data)
            elif getattr(b, "url", None):
                snap[(r, c)] = ("url", b.text or "", b.url)
    return snap


async def prepare_payload(client, msg, acc_id: int, max_bytes: int) -> Payload:
    """Runs while the userbot lock is held (needs the client to download the media)."""
    plain = msg.raw_text or ""
    try:
        body = tl_html.unparse(plain, msg.entities or [])
    except Exception:  # noqa: BLE001
        body = html.escape(plain)

    kind, filename, media = None, "file", None
    if msg.photo:
        kind, filename = "photo", "image.jpg"
    elif msg.gif:
        kind, filename = "animation", "animation.mp4"
    elif msg.video:
        kind, filename = "video", "video.mp4"
    elif msg.document:
        kind = "document"
        filename = (msg.file.name if msg.file and msg.file.name else "file")
    if kind:
        size = msg.file.size if (msg.file and msg.file.size) else 0
        if kind == "photo" or (size and size <= max_bytes):
            media = await client.download_media(msg, file=bytes)
        else:
            kind = None  # too big for a free host - send text/buttons only
    return Payload(acc_id, msg.id, body, plain, media, kind if media else None, filename, snapshot_buttons(msg))


def build_keyboard(mid: str, buttons: ButtonSnap, header: str) -> InlineKeyboardMarkup:
    rows: dict[int, list[InlineKeyboardButton]] = {}
    for (r, c), (kind, text, payload) in sorted(buttons.items()):
        text = (text or "•")[:60]
        if kind == "cb":
            btn = InlineKeyboardButton(text=text, callback_data=f"m|{mid}|{r}|{c}")
        else:
            btn = InlineKeyboardButton(text=text, url=payload)
        rows.setdefault(r, []).append(btn)
    top = [InlineKeyboardButton(text=f"👤 {header}"[:60], callback_data="noop")]
    return InlineKeyboardMarkup(inline_keyboard=[top] + [rows[r] for r in sorted(rows)])


async def _send(bot: Bot, chat_id, p: Payload, text: str, parse_mode, kb):
    if p.media and p.kind:
        too_long = len(text) > 1024
        caption = None if (too_long or not text) else text
        sent = await {
            "photo": bot.send_photo,
            "video": bot.send_video,
            "animation": bot.send_animation,
            "document": bot.send_document,
        }[p.kind](
            chat_id,
            **{p.kind: BufferedInputFile(p.media, filename=p.filename)},
            caption=caption,
            parse_mode=parse_mode,
            reply_markup=None if too_long else kb,
        )
        if too_long:
            sent = await bot.send_message(chat_id, text, parse_mode=parse_mode, reply_markup=kb)
        return sent
    return await bot.send_message(chat_id, text or "(no text)", parse_mode=parse_mode, reply_markup=kb)


async def deliver(bot: Bot, store: MirrorStore, chat_id, p: Payload, header: str):
    """Send the copy (HTML formatting first, plain text if Telegram rejects the entities)."""
    mid = store.add(p.acc_id, p.msg_id, p.buttons)
    kb = build_keyboard(mid, p.buttons, header)
    try:
        return await _send(bot, chat_id, p, p.html, "HTML", kb)
    except TelegramBadRequest as exc:
        if "chat not found" in str(exc).lower() or "forbidden" in str(exc).lower():
            raise
        return await _send(bot, chat_id, p, p.plain, None, kb)
