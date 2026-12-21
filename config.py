"""Configuration loaded from environment variables (.env supported)."""
import os
from dataclasses import dataclass
from pathlib import Path

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:  # python-dotenv is optional on hosts that inject env vars
    pass


def _req(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise SystemExit(f"Missing required environment variable: {name}  (see .env.example)")
    return value


def _int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    return int(raw) if raw else default


def _float(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    return float(raw) if raw else default


@dataclass(frozen=True)
class Config:
    bot_token: str
    api_id: int
    api_hash: str
    admin_id: int
    session_key: str
    market_bot: str | int          # username (no @) or numeric id of the marketplace bot
    market_category: str           # button label inside "Daily Deals" (Waifus / Husbandos)
    gift_bot: str                  # bot whose "Confirm" button the accounts press after /gift (username, no @)
    idle_bot: str                  # bot that answers /idle_explore (username, no @)
    default_chat: str              # fallback target chat (NOT permanent, change with /setchat or per command)
    mirror_to: str                 # "chat" = post menu copy in target chat, "dm" = send to requester only
    data_dir: Path
    max_extra_users: int
    idle_disconnect: int           # seconds before an idle userbot connection is closed (saves RAM)
    concurrency: int               # accounts processed in parallel
    delay_min: float               # random delay between accounts (anti flood)
    delay_max: float
    confirm_pattern: str           # buttons matching this need a 2nd tap (they spend extols)
    max_media_mb: int
    port: int                      # >0 starts a tiny HTTP health server (some free hosts need it)


def load_config() -> Config:
    market = _req("MARKET_BOT").lstrip("@")
    market = market.replace("https://t.me/", "").replace("http://t.me/", "").strip("/")
    market_ref: str | int = int(market) if market.lstrip("-").isdigit() else market

    data_dir = Path(os.getenv("DATA_DIR", "./data")).resolve()
    data_dir.mkdir(parents=True, exist_ok=True)

    mirror_to = os.getenv("MIRROR_TO", "chat").strip().lower()
    if mirror_to not in ("chat", "dm"):
        raise SystemExit("MIRROR_TO must be 'chat' or 'dm'")

    return Config(
        bot_token=_req("BOT_TOKEN"),
        api_id=int(_req("API_ID")),
        api_hash=_req("API_HASH"),
        admin_id=int(_req("ADMIN_ID")),
        session_key=_req("SESSION_KEY"),
        market_bot=market_ref,
        market_category=os.getenv("MARKET_CATEGORY", "Waifus").strip() or "Waifus",
        gift_bot=(os.getenv("GIFT_BOT", "Waifu_Grabber_Bot").strip().lstrip("@") or "Waifu_Grabber_Bot"),
        idle_bot=(os.getenv("IDLE_BOT", "OrdinalLegacybot").strip().lstrip("@") or "OrdinalLegacybot"),
        default_chat=os.getenv("DEFAULT_CHAT_ID", "").strip(),
        mirror_to=mirror_to,
        data_dir=data_dir,
        max_extra_users=_int("MAX_EXTRA_USERS", 3),
        idle_disconnect=_int("IDLE_DISCONNECT", 300),
        concurrency=max(1, _int("ACCOUNT_CONCURRENCY", 3)),
        delay_min=_float("ACTION_DELAY_MIN", 1.0),
        delay_max=_float("ACTION_DELAY_MAX", 3.0),
        confirm_pattern=os.getenv("CONFIRM_BUTTON_PATTERN", r"buy|refresh|purchase|confirm|pay|extols").strip(),
        max_media_mb=_int("MAX_MEDIA_MB", 10),
        port=_int("PORT", 0),
    )
