"""Entry point:  python main.py"""
import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.types import BotCommand, BotCommandScopeChat

from config import load_config
from core import App
from db import DB
from handlers import router
from idle import IdleManager
from keepalive import start_keepalive
from security import Crypt
from userbots import Pool

USER_COMMANDS = [
    BotCommand(command="login", description="Add a Telegram account"),
    BotCommand(command="accounts", description="List accounts"),
    BotCommand(command="balance", description="Extols balances"),
    BotCommand(command="deals", description="Daily deals → chat + menu copy"),
    BotCommand(command="xgive", description="All accounts /xgive to a message"),
    BotCommand(command="harem", description="Pick accounts → /harem"),
    BotCommand(command="gift", description="Pick accounts → /gift y link"),
    BotCommand(command="idle", description="Idle explore: pick mode + accounts"),
    BotCommand(command="idlestatus", description="Idle explore status"),
    BotCommand(command="idlestop", description="Stop idle explore"),
    BotCommand(command="setchat", description="Set target chat"),
    BotCommand(command="logout", description="Remove an account"),
    BotCommand(command="help", description="Help"),
]
ADMIN_COMMANDS = USER_COMMANDS + [
    BotCommand(command="adduser", description="Allow a user"),
    BotCommand(command="removeuser", description="Remove a user"),
    BotCommand(command="users", description="List users"),
    BotCommand(command="backup", description="Download encrypted DB backup"),
]


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("telethon").setLevel(logging.WARNING)

    cfg = load_config()
    db = DB(cfg.data_dir / "bot.db")
    crypt = Crypt(cfg.session_key)
    bot = Bot(cfg.bot_token)
    pool = Pool(cfg, db, crypt)
    app = App(cfg, db, crypt, bot, pool)
    app.idle = IdleManager(app)

    dp = Dispatcher()
    dp.workflow_data["app"] = app
    dp.include_router(router)

    await bot.delete_webhook(drop_pending_updates=True)
    await bot.set_my_commands(USER_COMMANDS)
    try:
        await bot.set_my_commands(ADMIN_COMMANDS, scope=BotCommandScopeChat(chat_id=cfg.admin_id))
    except Exception:  # noqa: BLE001  (admin hasn't pressed /start yet)
        pass

    runner = await start_keepalive(cfg.port) if cfg.port else None
    tasks = [asyncio.create_task(pool.reaper()), asyncio.create_task(app.housekeeping())]
    me = await bot.get_me()
    logging.info("Control bot @%s is up. Admin id: %s", me.username, cfg.admin_id)
    await app.idle.resume_saved()
    try:
        await dp.start_polling(bot, allowed_updates=["message", "callback_query"])
    finally:
        for t in tasks:
            t.cancel()
        await app.idle.shutdown()
        await pool.aclose()
        if runner:
            await runner.cleanup()
        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        pass
