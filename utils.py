"""Small pure helpers (parsing links / chat references / balances)."""
import html
import re
import time
from dataclasses import dataclass


@dataclass
class MsgLink:
    chat: int | str   # -100... id for private supergroups, "@username" for public chats
    msg_id: int


_LINK_RE = re.compile(
    r"(?:https?://)?(?:t|telegram)\.me/(c/)?([A-Za-z0-9_]+)((?:/\d+){1,2})(?:\?\S*)?",
    re.IGNORECASE,
)


def parse_msg_link(text: str) -> tuple[MsgLink | None, str]:
    """Find a message link in `text`. Returns (link, text_without_link)."""
    m = _LINK_RE.search(text or "")
    if not m:
        return None, (text or "").strip()
    is_private, who, tail = m.group(1), m.group(2), m.group(3)
    msg_id = int(re.findall(r"\d+", tail)[-1])  # last number = message id (first may be a topic id)
    if is_private:
        if not who.isdigit():
            return None, (text or "").strip()
        chat: int | str = int("-100" + who)
    else:
        chat = "@" + who
    rest = (text[: m.start()] + " " + text[m.end():]).strip()
    return MsgLink(chat, msg_id), re.sub(r"\s+", " ", rest)


def parse_chat_ref(text: str) -> int | str | None:
    """Accepts -1001234567890, @username, https://t.me/username. Returns None if not understood."""
    s = (text or "").strip().strip("\"'")
    if not s:
        return None
    if re.fullmatch(r"-?\d+", s):
        return int(s)
    m = re.fullmatch(r"(?:https?://)?t\.me/([A-Za-z][A-Za-z0-9_]{3,})/?", s, re.IGNORECASE)
    if m:
        return "@" + m.group(1)
    m = re.fullmatch(r"@?([A-Za-z][A-Za-z0-9_]{3,})", s)
    if m:
        return "@" + m.group(1)
    return None


# "Current Balance: Є62."  (the currency sign may be a Cyrillic Є, €, custom emoji ...)
_BAL_RE = re.compile(r"current\s+balance\s*:?\s*[^\d\s]{0,4}\s*(\d[\d,]*(?:\.\d+)?)", re.IGNORECASE)


def parse_balance(text: str | None) -> int | None:
    m = _BAL_RE.search(text or "")
    if not m:
        return None
    return int(float(m.group(1).replace(",", "")))


def esc(text: object) -> str:
    return html.escape(str(text), quote=False)


def ago(ts: float | None) -> str:
    if not ts:
        return "never"
    secs = max(0, int(time.time() - ts))
    if secs < 60:
        return f"{secs}s ago"
    if secs < 3600:
        return f"{secs // 60}m ago"
    if secs < 86400:
        return f"{secs // 3600}h ago"
    return f"{secs // 86400}d ago"


def mask_phone(phone: str | None) -> str:
    if not phone:
        return "?"
    return phone[:3] + "•••" + phone[-3:] if len(phone) > 7 else phone
