"""All Telegram-bot (control bot) handlers."""
import asyncio
import logging
import re
import secrets
import time

from aiogram import BaseMiddleware, F, Router
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, CommandObject
from aiogram.types import (CallbackQuery, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup, Message)
from telethon import errors

from core import App, LoginCtx, Pending, describe_error, run_many
from flows import balance_one, deals_one, perform_click, send_one, xgive_one
from idle import MODES, IdleMenu, human
from userbots import new_client
from utils import ago, esc, mask_phone, parse_chat_ref, parse_msg_link

log = logging.getLogger("handlers")
router = Router()
router.message.filter(F.chat.type == "private")  # commands/login only in private chat (never leak accounts in groups)


# =====================================================================  auth middleware
class AuthMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        app: App = data["app"]
        user = data.get("event_from_user")
        uid = user.id if user else None
        role = app.role_of(uid)
        if role is None:
            if isinstance(event, Message) and event.chat.type == "private":
                await event.answer(
                    f"⛔ Access denied.\nYour Telegram ID is <code>{uid}</code> - send it to the admin to get access.",
                    parse_mode="HTML",
                )
            elif isinstance(event, CallbackQuery):
                await event.answer("⛔ Not allowed")
            return None
        data["role"] = role
        return await handler(event, data)


router.message.outer_middleware(AuthMiddleware())
router.callback_query.outer_middleware(AuthMiddleware())

HELP = """<b>Account control bot</b>

<b>Accounts</b>
/login - add a Telegram account (phone → code → 2FA)
/accounts - list your accounts
/logout <code>id</code> - remove an account
/balance [refresh] - saved Extols balances

<b>Actions</b>
/setchat <code>chat</code> - remember the target chat
/deals [chat] - every account opens Daily Deals, forwards it to the chat, and I post the menu copy
/xgive <code>message_link</code> - every account replies <code>/xgive &lt;its balance&gt;</code>
/harem [chat] - choose accounts, they send /harem
/gift <code>y</code> <code>message_link</code> - choose accounts, they reply <code>/gift y</code>

<b>Idle explore</b>
/idle - pick a mode, then the accounts that explore + claim automatically
/idlestatus - what is running · /idlestop [id|all] - stop it

Chat = <code>-1001234567890</code> or <code>@username</code>. Tapping a sphere on a menu copy makes that account tap the same button and I send you the bot's answer.
{admin}"""

ADMIN_HELP = """
<b>Admin</b>
/adduser <code>id</code> · /removeuser <code>id</code> · /users · /backup"""


# =====================================================================  basics
@router.callback_query(F.data == "noop")
async def noop(cb: CallbackQuery):
    await cb.answer()


@router.message(Command("start", "help"))
async def cmd_help(message: Message, role: str):
    await message.answer(HELP.format(admin=ADMIN_HELP if role == "admin" else ""), parse_mode="HTML")


# =====================================================================  login
@router.message(Command("login"))
async def cmd_login(message: Message, app: App):
    uid = message.from_user.id
    old = app.logins.pop(uid, None)
    if old:
        await old.close()
    app.logins[uid] = LoginCtx(step="phone")
    await message.answer(
        "📱 Send the phone number of the account, with country code, e.g. <code>+919876543210</code>\n"
        "Send /cancel to abort.\n\n"
        "⚠️ You are giving this bot full control of that account. Only add accounts you own.",
        parse_mode="HTML",
    )


@router.message(Command("cancel"))
async def cmd_cancel(message: Message, app: App):
    ctx = app.logins.pop(message.from_user.id, None)
    if ctx:
        await ctx.close()
        await message.answer("Login cancelled.")
    else:
        await message.answer("Nothing to cancel.")


async def _try_delete(message: Message) -> None:
    try:
        await message.delete()
    except (TelegramBadRequest, TelegramForbiddenError):
        pass


@router.message(F.text & ~F.text.startswith("/"))
async def on_text(message: Message, app: App, role: str):
    uid = message.from_user.id
    ctx = app.logins.get(uid)
    if ctx is None:
        return
    text = message.text.strip()

    if ctx.step == "phone":
        phone = "+" + re.sub(r"\D", "", text)
        if len(phone) < 9:
            await message.answer("That doesn't look like a phone number. Try again, e.g. <code>+919876543210</code>", parse_mode="HTML")
            return
        client = new_client(app.cfg)
        try:
            await client.connect()
            sent = await client.send_code_request(phone)
        except errors.PhoneNumberInvalidError:
            await client.disconnect()
            await message.answer("❌ Telegram says that number is invalid. Try again.")
            return
        except errors.FloodWaitError as exc:
            await client.disconnect()
            app.logins.pop(uid, None)
            await message.answer(f"⏱ Telegram asks you to wait {exc.seconds}s before requesting another code.")
            return
        except Exception as exc:  # noqa: BLE001
            await client.disconnect()
            app.logins.pop(uid, None)
            await message.answer(f"❌ Could not request the code: {esc(describe_error(exc))}", parse_mode="HTML")
            return
        ctx.client, ctx.phone, ctx.code_hash, ctx.step = client, phone, sent.phone_code_hash, "code"
        ctx.created = time.time()
        await message.answer(
            "📨 A login code was sent to that account (check Telegram app / SMS).\n\n"
            "Send it <b>with spaces or dashes between the digits</b>, e.g. <code>1 2 3 4 5</code>.\n"
            "Telegram cancels the code if it is sent as plain digits in a message.",
            parse_mode="HTML",
        )
        return

    if ctx.step == "code":
        await _try_delete(message)
        digits = re.sub(r"\D", "", text)
        try:
            await ctx.client.sign_in(phone=ctx.phone, code=digits, phone_code_hash=ctx.code_hash)
        except errors.SessionPasswordNeededError:
            ctx.step = "password"
            await message.answer("🔐 This account has two-step verification. Send the password (I'll delete your message).")
            return
        except errors.PhoneCodeInvalidError:
            await message.answer("❌ Wrong code. Try again (digits separated by spaces).")
            return
        except (errors.PhoneCodeExpiredError, errors.PhoneCodeEmptyError):
            app.logins.pop(uid, None)
            await ctx.close()
            await message.answer("⌛ The code expired. Start again with /login")
            return
        except Exception as exc:  # noqa: BLE001
            app.logins.pop(uid, None)
            await ctx.close()
            await message.answer(f"❌ Login failed: {esc(describe_error(exc))}", parse_mode="HTML")
            return
        await _finish_login(message, app, role, ctx)
        return

    if ctx.step == "password":
        await _try_delete(message)
        try:
            await ctx.client.sign_in(password=text)
        except errors.PasswordHashInvalidError:
            await message.answer("❌ Wrong password. Try again or /cancel")
            return
        except Exception as exc:  # noqa: BLE001
            app.logins.pop(uid, None)
            await ctx.close()
            await message.answer(f"❌ Login failed: {esc(describe_error(exc))}", parse_mode="HTML")
            return
        await _finish_login(message, app, role, ctx)


async def _finish_login(message: Message, app: App, role: str, ctx: LoginCtx) -> None:
    uid = message.from_user.id
    app.logins.pop(uid, None)
    client = ctx.client
    try:
        me = await client.get_me()
        existing = app.db.get_account_by_tg(me.id)
        if existing and existing.owner_id != uid and role != "admin":
            await client.log_out()  # throw away the session we just created
            await message.answer("🚫 That account is already registered by another user.")
            return
        session = client.session.save()
        name = me.first_name or me.username or str(me.id)
        acc_id = app.db.upsert_account(
            owner_id=existing.owner_id if existing else uid,
            tg_id=me.id,
            phone=ctx.phone,
            name=name,
            session_enc=app.crypt.encrypt(session),
        )
        await message.answer(f"✅ <b>{esc(name)}</b> added as account <b>#{acc_id}</b>.", parse_mode="HTML")
    finally:
        await ctx.close()


# =====================================================================  accounts / balance
@router.message(Command("accounts"))
async def cmd_accounts(message: Message, app: App, role: str):
    accs = app.visible(message.from_user.id)
    if not accs:
        await message.answer("No accounts yet. Add one with /login")
        return
    lines = [f"<b>Accounts ({len(accs)})</b>"]
    for a in accs:
        bal = f"Є{a.balance} ({ago(a.balance_at)})" if a.balance is not None else "balance unknown"
        flag = "" if a.status == "ok" else " ⚠️ <b>session dead - /login again</b>"
        owner = f" · owner <code>{a.owner_id}</code>" if role == "admin" else ""
        lines.append(f"#{a.id} <b>{esc(a.name)}</b> · {esc(mask_phone(a.phone))} · {bal}{owner}{flag}")
    await message.answer("\n".join(lines), parse_mode="HTML")


@router.message(Command("logout"))
async def cmd_logout(message: Message, command: CommandObject, app: App):
    arg = (command.args or "").strip().lstrip("#")
    if not arg.isdigit():
        await message.answer("Usage: /logout <code>account_id</code> (see /accounts)", parse_mode="HTML")
        return
    acc = app.db.get_account(int(arg))
    if not acc or not app.can_use(message.from_user.id, acc):
        await message.answer("No such account.")
        return
    await app.idle.stop(acc.id)
    await app.pool.terminate(acc)
    await message.answer(f"🗑 <b>{esc(acc.label)}</b> removed and its Telegram session terminated.", parse_mode="HTML")


@router.message(Command("balance"))
async def cmd_balance(message: Message, command: CommandObject, app: App):
    uid = message.from_user.id
    accs = app.usable(uid)
    if not accs:
        await message.answer("No working accounts. Use /login")
        return
    if (command.args or "").strip().lower() == "refresh":
        status = await message.answer(f"⏳ Refreshing {len(accs)} account(s)…")
        await run_many(app, accs, lambda a: balance_one(app, a))
        try:
            await status.delete()
        except TelegramBadRequest:
            pass
    total, lines = 0, ["<b>Extols balances</b>"]
    for a in app.usable(uid):
        if a.balance is None:
            lines.append(f"#{a.id} {esc(a.name)}: unknown")
        else:
            total += a.balance
            lines.append(f"#{a.id} {esc(a.name)}: <b>Є{a.balance}</b> ({ago(a.balance_at)})")
    lines.append(f"\nTotal: <b>Є{total}</b>\n<i>/balance refresh</i> re-reads every account.")
    await message.answer("\n".join(lines), parse_mode="HTML")


# =====================================================================  target chat
@router.message(Command("setchat"))
async def cmd_setchat(message: Message, command: CommandObject, app: App):
    ref = parse_chat_ref(command.args or "")
    if ref is None:
        await message.answer("Usage: /setchat <code>-1001234567890</code> or <code>@username</code>", parse_mode="HTML")
        return
    app.db.set_setting(message.from_user.id, "chat", str(ref))
    await message.answer(f"✅ Target chat set to <code>{esc(ref)}</code>", parse_mode="HTML")


# =====================================================================  /deals
@router.message(Command("deals"))
async def cmd_deals(message: Message, command: CommandObject, app: App):
    uid = message.from_user.id
    chat_ref, err = app.chat_for(uid, command.args)
    if err:
        await message.answer(err, parse_mode="HTML")
        return
    accs = app.usable(uid)
    if not accs:
        await message.answer("No working accounts. Use /login")
        return
    status = await message.answer(
        f"⏳ Opening Daily Deals on {len(accs)} account(s) → <code>{esc(chat_ref)}</code>", parse_mode="HTML"
    )
    results = await run_many(app, accs, lambda a: deals_one(app, a, chat_ref, message.chat.id))
    lines = [f"<b>Daily deals → <code>{esc(chat_ref)}</code></b>"]
    for acc, ok, exc in results:
        lines.append(f"✅ {esc(acc.label)}: {esc(ok)}" if exc is None else f"❌ {esc(acc.label)}: {esc(describe_error(exc))}")
    await _edit_or_send(status, "\n".join(lines))


# =====================================================================  /xgive
@router.message(Command("xgive"))
async def cmd_xgive(message: Message, command: CommandObject, app: App):
    uid = message.from_user.id
    link, _rest = parse_msg_link(command.args or "")
    if link is None:
        await message.answer("Usage: /xgive <code>https://t.me/c/1234567890/55</code>", parse_mode="HTML")
        return
    accs = app.usable(uid)
    if not accs:
        await message.answer("No working accounts. Use /login")
        return
    status = await message.answer(f"⏳ Checking balances on {len(accs)} account(s)…")
    results = await run_many(app, accs, lambda a: xgive_one(app, a, link))
    lines = ["<b>/xgive result</b>"]
    for acc, ok, exc in results:
        lines.append(f"✅ {esc(acc.label)}: {esc(ok)}" if exc is None else f"❌ {esc(acc.label)}: {esc(describe_error(exc))}")
    await _edit_or_send(status, "\n".join(lines))


# =====================================================================  /harem and /gift (toggle menus)
def _toggle_kb(app: App, token: str, p: Pending) -> InlineKeyboardMarkup:
    rows, row = [], []
    for acc_id in p.acc_ids:
        acc = app.db.get_account(acc_id)
        if not acc:
            continue
        mark = "✅" if acc_id in p.selected else "⬜"
        row.append(InlineKeyboardButton(text=f"{mark} {acc.label}"[:40], callback_data=f"t|{token}|i|{acc_id}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([
        InlineKeyboardButton(text="☑️ All", callback_data=f"t|{token}|all"),
        InlineKeyboardButton(text="⬜ None", callback_data=f"t|{token}|none"),
    ])
    rows.append([
        InlineKeyboardButton(text=f"🚀 Send ({len(p.selected)})", callback_data=f"t|{token}|go"),
        InlineKeyboardButton(text="✖️ Cancel", callback_data=f"t|{token}|x"),
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _open_toggle(message: Message, app: App, kind: str, chat_ref, text: str, reply_to: int | None, where: str):
    accs = app.usable(message.from_user.id)
    if not accs:
        await message.answer("No working accounts. Use /login")
        return
    token = secrets.token_hex(3)
    p = Pending(kind=kind, user_id=message.from_user.id, acc_ids=[a.id for a in accs], chat_ref=chat_ref,
                text=text, reply_to=reply_to)
    app.pendings[token] = p
    await message.answer(
        f"Choose the accounts that will send <code>{esc(text)}</code>\n{where}",
        parse_mode="HTML",
        reply_markup=_toggle_kb(app, token, p),
    )


@router.message(Command("harem"))
async def cmd_harem(message: Message, command: CommandObject, app: App):
    chat_ref, err = app.chat_for(message.from_user.id, command.args)
    if err:
        await message.answer(err, parse_mode="HTML")
        return
    await _open_toggle(message, app, "harem", chat_ref, "/harem", None, f"→ chat <code>{esc(chat_ref)}</code>")


@router.message(Command("gift"))
async def cmd_gift(message: Message, command: CommandObject, app: App):
    link, rest = parse_msg_link(command.args or "")
    y = rest.strip().strip("\"'“”‘’ ")
    if link is None or not y:
        await message.answer("Usage: /gift <code>y</code> <code>https://t.me/c/1234567890/55</code>", parse_mode="HTML")
        return
    await _open_toggle(message, app, "gift", link.chat, f"/gift {y}", link.msg_id,
                       f"→ as a reply to message {link.msg_id} in <code>{esc(link.chat)}</code>")


@router.callback_query(F.data.startswith("t|"))
async def on_toggle(cb: CallbackQuery, app: App):
    parts = cb.data.split("|")
    token, action = parts[1], parts[2]
    p = app.pendings.get(token)
    if p is None or p.user_id != cb.from_user.id:
        await cb.answer("Expired - run the command again.", show_alert=True)
        return

    if action == "x":
        app.pendings.pop(token, None)
        await cb.message.edit_text("Cancelled.")
        await cb.answer()
        return
    if action == "go":
        if not p.selected:
            await cb.answer("Select at least one account.", show_alert=True)
            return
        app.pendings.pop(token, None)  # one-shot: a double tap can't send twice
        await cb.answer("Sending…")
        accs = [a for a in (app.db.get_account(i) for i in p.acc_ids if i in p.selected) if a]
        await cb.message.edit_text(f"⏳ Sending <code>{esc(p.text)}</code> from {len(accs)} account(s)…", parse_mode="HTML")
        results = await run_many(app, accs, lambda a: send_one(app, a, p.chat_ref, p.text, p.reply_to))
        lines = [f"<b>{esc(p.text)}</b>"]
        for acc, ok, exc in results:
            if exc is not None:
                lines.append(f"❌ {esc(acc.label)}: {esc(describe_error(exc))}")
            elif p.kind == "gift" and ok:
                lines.append(f"✅ {esc(acc.label)} · {esc(ok.split(' · ', 1)[-1])}")
            else:
                lines.append(f"✅ {esc(acc.label)}")
        await _edit_or_send(cb.message, "\n".join(lines))
        return

    if action == "i":
        acc_id = int(parts[3])
        if acc_id in p.selected:
            p.selected.discard(acc_id)
        else:
            p.selected.add(acc_id)
    elif action == "all":
        p.selected = set(p.acc_ids)
    elif action == "none":
        p.selected = set()
    try:
        await cb.message.edit_reply_markup(reply_markup=_toggle_kb(app, token, p))
    except TelegramBadRequest:
        pass  # "message is not modified"
    await cb.answer()


# =====================================================================  taps on the mirrored menus
async def _dm_reachable(app: App, uid: int) -> bool:
    try:
        await app.bot.send_chat_action(uid, "typing")
        return True
    except (TelegramForbiddenError, TelegramBadRequest):
        return False


@router.callback_query(F.data.startswith("m|"))
async def on_mirror(cb: CallbackQuery, app: App):
    _, mid, r, c = cb.data.split("|")
    r, c = int(r), int(c)
    uid = cb.from_user.id
    mirror = app.mirrors.get(mid)
    if mirror is None:
        await cb.answer("This menu expired (bot restarted?). Run /deals again.", show_alert=True)
        return
    acc = app.db.get_account(mirror.acc_id)
    if acc is None or not app.can_use(uid, acc):
        await cb.answer("🚫 That account isn't yours.", show_alert=True)
        return
    kind, text, _data = mirror.buttons.get((r, c), (None, None, None))
    if kind != "cb":
        await cb.answer()
        return
    if cb.message.chat.type != "private" and not await _dm_reachable(app, uid):
        await cb.answer("Open the bot privately and press /start first - results are sent there.", show_alert=True)
        return

    if app.needs_confirm(text):
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="✅ Yes, press it", callback_data=f"y|{mid}|{r}|{c}"),
            InlineKeyboardButton(text="✖️ No", callback_data="n"),
        ]])
        await app.bot.send_message(
            uid, f"⚠️ Press <b>{esc(text)}</b> on <b>{esc(acc.label)}</b>?\nThis may spend Extols.",
            parse_mode="HTML", reply_markup=kb,
        )
        await cb.answer("Confirmation sent to your DM" if cb.message.chat.type != "private" else None)
        return

    await cb.answer("⏳ Tapping…")
    asyncio.create_task(perform_click(app, uid, mid, r, c))


@router.callback_query(F.data.startswith("y|"))
async def on_confirm(cb: CallbackQuery, app: App):
    _, mid, r, c = cb.data.split("|")
    mirror = app.mirrors.get(mid)
    acc = app.db.get_account(mirror.acc_id) if mirror else None
    if mirror is None or acc is None or not app.can_use(cb.from_user.id, acc):
        await cb.answer("Expired - run /deals again.", show_alert=True)
        return
    await cb.answer("⏳ Tapping…")
    try:
        await cb.message.edit_reply_markup(reply_markup=None)
    except TelegramBadRequest:
        pass
    asyncio.create_task(perform_click(app, cb.from_user.id, mid, int(r), int(c)))


@router.callback_query(F.data == "n")
async def on_decline(cb: CallbackQuery):
    try:
        await cb.message.delete()
    except TelegramBadRequest:
        pass
    await cb.answer("Cancelled")


# =====================================================================  idle explore (ex makima.py)
def _idle_mode_kb() -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(
            text=f"{k}) {m['name']} · every {human(m['interval'])} · {m['cycles']} cycles",
            callback_data=f"idl|m|{k}",
        )]
        for k, m in MODES.items()
    ]
    rows.append([InlineKeyboardButton(text="📊 Status", callback_data="idl|status")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _idle_toggle_kb(app: App, token: str, menu: IdleMenu) -> InlineKeyboardMarkup:
    rows, row = [], []
    for acc_id in menu.acc_ids:
        acc = app.db.get_account(acc_id)
        if not acc:
            continue
        mark = "✅" if acc_id in menu.selected else "⬜"
        busy = "🔄" if app.idle.is_running(acc_id) else ""
        row.append(InlineKeyboardButton(text=f"{mark}{busy} {acc.label}"[:40], callback_data=f"idl|{token}|i|{acc_id}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([
        InlineKeyboardButton(text="☑️ All", callback_data=f"idl|{token}|all"),
        InlineKeyboardButton(text="⬜ None", callback_data=f"idl|{token}|none"),
    ])
    rows.append([
        InlineKeyboardButton(text=f"▶️ Start ({len(menu.selected)})", callback_data=f"idl|{token}|go"),
        InlineKeyboardButton(text="✖️ Cancel", callback_data=f"idl|{token}|x"),
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _idle_status_text(app: App, uid: int) -> str:
    runs = app.idle.runs_for(uid)
    if not runs:
        return "Nothing is idling. Start with /idle"
    return "<b>Idle explore</b>\n" + "\n".join(app.idle.describe(r) for r in runs) + "\n\n/idlestop [id|all] to stop."


def _idle_stop_kb(app: App, uid: int) -> InlineKeyboardMarkup:
    rows = []
    for r in app.idle.runs_for(uid):
        acc = app.db.get_account(r.acc_id)
        rows.append([InlineKeyboardButton(text=f"⏹ {acc.label if acc else '#' + str(r.acc_id)}"[:40],
                                          callback_data=f"idl|stop|{r.acc_id}")])
    rows.append([InlineKeyboardButton(text="⏹ Stop all", callback_data="idl|stop|all")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _idle_stop(app: App, uid: int, which: str) -> str:
    runs = app.idle.runs_for(uid)
    chosen = runs if which == "all" else [r for r in runs if str(r.acc_id) == which]
    if not chosen:
        return "Nothing to stop."
    for r in chosen:
        await app.idle.stop(r.acc_id)
    return f"⏹ Stopped idle on {len(chosen)} account(s)."


@router.message(Command("idle"))
async def cmd_idle(message: Message, app: App):
    if not app.usable(message.from_user.id):
        await message.answer("No working accounts. Use /login")
        return
    await message.answer(
        "🧭 <b>Idle explore</b> - choose a mode.\nEach selected account runs /idle_explore → claim → repeat on its own.",
        parse_mode="HTML",
        reply_markup=_idle_mode_kb(),
    )


@router.message(Command("idlestatus"))
async def cmd_idlestatus(message: Message, app: App):
    await message.answer(_idle_status_text(app, message.from_user.id), parse_mode="HTML")


@router.message(Command("idlestop"))
async def cmd_idlestop(message: Message, command: CommandObject, app: App):
    uid = message.from_user.id
    if not app.idle.runs_for(uid):
        await message.answer("Nothing is idling.")
        return
    arg = (command.args or "").strip().lstrip("#").lower()
    if not arg:
        await message.answer("Which one should stop?", reply_markup=_idle_stop_kb(app, uid))
    elif arg == "all" or arg.isdigit():
        await message.answer(await _idle_stop(app, uid, arg))
    else:
        await message.answer("Usage: /idlestop <code>account_id</code> or <code>all</code> (see /idlestatus)", parse_mode="HTML")


@router.callback_query(F.data.startswith("idl|"))
async def on_idle(cb: CallbackQuery, app: App):
    parts = cb.data.split("|")
    uid = cb.from_user.id
    kind = parts[1]

    if kind == "status":
        await cb.message.answer(_idle_status_text(app, uid), parse_mode="HTML")
        await cb.answer()
        return

    if kind == "stop":
        text = await _idle_stop(app, uid, parts[2])
        await cb.answer(text)
        if app.idle.runs_for(uid):
            try:
                await cb.message.edit_reply_markup(reply_markup=_idle_stop_kb(app, uid))
            except TelegramBadRequest:
                pass
        else:
            await _edit_or_send(cb.message, text)
        return

    if kind == "m":  # a mode was chosen -> pick the accounts
        mode_key = parts[2]
        accs = app.usable(uid)
        if mode_key not in MODES or not accs:
            await cb.answer("No working accounts. Use /login", show_alert=True)
            return
        now = time.time()
        for t in [t for t, m in app.idle.menus.items() if now - m.created > 600]:
            app.idle.menus.pop(t, None)
        token = secrets.token_hex(3)
        menu = IdleMenu(user_id=uid, mode_key=mode_key, acc_ids=[a.id for a in accs])
        app.idle.menus[token] = menu
        m = MODES[mode_key]
        await cb.message.edit_text(
            f"<b>{esc(m['name'])}</b> · claim every {human(m['interval'])} · {m['cycles']} cycles\n"
            "Choose the accounts (🔄 = already idling, it will switch to this mode):",
            parse_mode="HTML",
            reply_markup=_idle_toggle_kb(app, token, menu),
        )
        await cb.answer()
        return

    # kind is a menu token: idl|<token>|<action>[|<acc id>]
    menu = app.idle.menus.get(kind)
    action = parts[2] if len(parts) > 2 else ""
    if menu is None or menu.user_id != uid:
        await cb.answer("Expired - run /idle again.", show_alert=True)
        return

    if action == "x":
        app.idle.menus.pop(kind, None)
        await cb.message.edit_text("Cancelled.")
        await cb.answer()
        return
    if action == "go":
        if not menu.selected:
            await cb.answer("Select at least one account.", show_alert=True)
            return
        app.idle.menus.pop(kind, None)  # one-shot: a double tap can't start twice
        chosen = []
        for acc_id in menu.acc_ids:
            acc = app.db.get_account(acc_id)
            if acc_id in menu.selected and acc and acc.status == "ok" and app.can_use(uid, acc):
                chosen.append(acc)
        if not chosen:
            await cb.answer("Those accounts are no longer usable.", show_alert=True)
            return
        await cb.answer("Starting…")
        started = await app.idle.start_many([a.id for a in chosen], menu.mode_key, uid)
        replaced = {i for i, r in started if r}
        m = MODES[menu.mode_key]
        lines = [f"▶️ <b>{esc(m['name'])}</b> started · claim every {human(m['interval'])} · {m['cycles']} cycles"]
        for a in chosen:
            lines.append(f"• {esc(a.label)}" + (" (switched from another mode)" if a.id in replaced else ""))
        lines.append("\nI'll message you here when each account finishes. /idlestatus · /idlestop")
        await _edit_or_send(cb.message, "\n".join(lines))
        return

    if action == "i":
        acc_id = int(parts[3])
        if acc_id in menu.selected:
            menu.selected.discard(acc_id)
        else:
            menu.selected.add(acc_id)
    elif action == "all":
        menu.selected = set(menu.acc_ids)
    elif action == "none":
        menu.selected = set()
    try:
        await cb.message.edit_reply_markup(reply_markup=_idle_toggle_kb(app, kind, menu))
    except TelegramBadRequest:
        pass  # "message is not modified"
    await cb.answer()


# =====================================================================  admin
def _admin_only(role: str) -> bool:
    return role == "admin"


@router.message(Command("adduser"))
async def cmd_adduser(message: Message, command: CommandObject, app: App, role: str):
    if not _admin_only(role):
        return
    arg = (command.args or "").strip()
    if not arg.lstrip("-").isdigit():
        await message.answer("Usage: /adduser <code>telegram_user_id</code>", parse_mode="HTML")
        return
    uid = int(arg)
    if uid == app.cfg.admin_id:
        await message.answer("That's you - you're already the admin.")
    elif app.db.is_user(uid):
        await message.answer("Already added.")
    elif len(app.db.list_users()) >= app.cfg.max_extra_users:
        await message.answer(f"Limit reached ({app.cfg.max_extra_users} extra users). Remove one first.")
    else:
        app.db.add_user(uid)
        await message.answer(f"✅ <code>{uid}</code> can now use the bot (their own accounts only). They must press /start in the bot.", parse_mode="HTML")


@router.message(Command("removeuser"))
async def cmd_removeuser(message: Message, command: CommandObject, app: App, role: str):
    if not _admin_only(role):
        return
    arg = (command.args or "").strip()
    if not arg.lstrip("-").isdigit() or not app.db.is_user(int(arg)):
        await message.answer("Usage: /removeuser <code>telegram_user_id</code> (see /users)", parse_mode="HTML")
        return
    uid = int(arg)
    accs = app.db.list_accounts(uid)
    for a in accs:
        await app.idle.stop(a.id)
        await app.pool.terminate(a)
    app.db.remove_user(uid)
    await message.answer(f"🗑 User <code>{uid}</code> removed. {len(accs)} of their account(s) logged out and deleted.", parse_mode="HTML")


@router.message(Command("users"))
async def cmd_users(message: Message, app: App, role: str):
    if not _admin_only(role):
        return
    users = app.db.list_users()
    lines = [f"<b>Admin</b> <code>{app.cfg.admin_id}</code> · {len(app.db.list_accounts(app.cfg.admin_id))} account(s)"]
    for u in users:
        lines.append(f"User <code>{u}</code> · {len(app.db.list_accounts(u))} account(s)")
    lines.append(f"\nSlots used: {len(users)}/{app.cfg.max_extra_users}")
    await message.answer("\n".join(lines), parse_mode="HTML")


@router.message(Command("backup"))
async def cmd_backup(message: Message, app: App, role: str):
    if not _admin_only(role):
        return
    dest = app.cfg.data_dir / "backup.db"
    app.db.backup_to(dest)
    try:
        await message.answer_document(
            FSInputFile(dest, filename="bot-backup.db"),
            caption="Encrypted sessions. You also need your SESSION_KEY to restore - keep it safe, it is NOT in this file.",
        )
    finally:
        dest.unlink(missing_ok=True)


# =====================================================================  helpers
async def _edit_or_send(msg: Message, text: str) -> None:
    text = text if len(text) <= 3900 else text[:3900] + "\n…"
    try:
        await msg.edit_text(text, parse_mode="HTML")
    except TelegramBadRequest:
        await msg.answer(text, parse_mode="HTML")
