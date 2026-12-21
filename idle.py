"""Idle-explore automation (this was makima.py), now running INSIDE the control bot.

Instead of its own login, every run uses one of the accounts that are already logged in to this bot
(sessions come from the bot's encrypted database through the shared Pool - nothing to copy around).

Per account, every cycle:
    /idle_explore -> click the chosen mode button -> wait the interval
    /idle_explore -> click "Claim Reward"         -> next cycle

* Timing is wall-clock based (start + interval + CLAIM_DELAY), so slow replies / restarts do not shift it.
* Progress is saved to DATA_DIR/idle_state.json and resumed automatically after a restart.
* The account is only borrowed from the pool for the few seconds each step takes, so /deals, /xgive,
  /harem, /gift keep working on the same account while it idles.
"""
import asyncio
import json
import logging
import os
import random
import time
from dataclasses import dataclass, field

from telethon import errors

from market import FlowError, press
from userbots import AccountDead
from utils import esc

log = logging.getLogger("idle")

# button = text of the button on the /idle_explore menu
MODES = {
    "1": {"name": "My Style",     "button": "My Style",     "interval": 1 * 60,  "cycles": 750},
    "2": {"name": "Normal",       "button": "Normal",       "interval": 30 * 60, "cycles": 10},
    "3": {"name": "Simple Quick", "button": "Simple Quick", "interval": 5 * 60,  "cycles": 40},
}

CLAIM_DELAY = 3         # extra seconds after the interval before claiming
BUTTON_TIMEOUT = 20     # how long to wait for the idle bot's reply / button
RETRY_DELAY = 10        # pause after a failed attempt
CLAIM_RETRY = 10        # pause between claim attempts
CLAIM_WINDOW = 5 * 60   # give up claiming after this long (the next cycle then claims it first)
ACTION_TIMEOUT = 120    # hard limit for one step (also covers waiting for the account's lock)
START_TRIES = 6         # menu attempts before a cycle is reported as failed
NOTIFY_AFTER_FAILS = 5  # tell the owner once after this many errors in a row
POLL = 0.7


# ---------------------------------------------------------------- small helpers
def clean(text) -> str:
    return " ".join((text or "").lower().split())


def human(seconds: float) -> str:
    seconds = int(seconds)
    return f"{seconds // 60} min" if seconds % 60 == 0 else f"{seconds} s"


def left(seconds: float) -> str:
    if seconds <= 0:
        return "now"
    return f"{int(seconds)}s" if seconds < 90 else f"{round(seconds / 60)} min"


async def sleep_until(deadline: float) -> None:
    """Sleep until a wall-clock deadline in 1s slices (stays accurate across stalls)."""
    while True:
        remaining = deadline - time.time()
        if remaining <= 0:
            return
        await asyncio.sleep(min(remaining, 1.0))


# ---------------------------------------------------------------- talking to the idle bot
def pick_button(msg, targets):
    """(row, col, target) of the first callback button matching a target. Targets are in priority order."""
    rows = msg.buttons or []
    for target in targets:
        for exact in (True, False):
            for r, row in enumerate(rows):
                for c, b in enumerate(row):
                    if b.data is None:
                        continue
                    text = clean(b.text)
                    if (text == target) if exact else (target in text):
                        return r, c, target
    return None


async def command_and_click(client, peer, command: str, targets, timeout: float = BUTTON_TIMEOUT):
    """Send `command`, then click the first matching button on a reply newer than it.

    Returns (matched_target_or_None, id_of_the_message_we_sent). Polls instead of using event handlers
    because the pool's clients run with receive_updates=False.
    """
    targets = [clean(t) for t in targets]
    sent = await client.send_message(peer, command)
    end = time.monotonic() + timeout
    while True:
        for m in await client.get_messages(peer, limit=6):  # newest first
            if m.id <= sent.id or m.out:
                continue
            hit = pick_button(m, targets)
            if hit:
                r, c, target = hit
                log.info("clicking %r", target)
                await press(m, r, c)   # a bot that does not answer the callback still got the click
                return target, sent.id
        if time.monotonic() >= end:
            return None, sent.id
        await asyncio.sleep(POLL)


# ---------------------------------------------------------------- a single run (one account)
@dataclass
class Run:
    acc_id: int
    mode_key: str
    notify_uid: int
    cycle: int = 1
    started_at: float | None = None      # wall-clock time the exploration began
    start_msg_id: int = 0
    fails: int = 0                        # errors in a row
    task: asyncio.Task | None = field(default=None, repr=False)

    @property
    def mode(self) -> dict:
        return MODES[self.mode_key]

    @property
    def interval(self) -> int:
        return self.mode["interval"]

    @property
    def total(self) -> int:
        return self.mode["cycles"]

    @property
    def due(self) -> float | None:
        return None if self.started_at is None else self.started_at + self.interval + CLAIM_DELAY


@dataclass
class IdleMenu:
    """The account-picker shown after the user chose a mode (/idle)."""
    user_id: int
    mode_key: str
    acc_ids: list[int]
    selected: set[int] = field(default_factory=set)
    created: float = field(default_factory=time.time)


class IdleManager:
    def __init__(self, app):
        self.app = app
        self.path = app.cfg.data_dir / "idle_state.json"
        self.runs: dict[int, Run] = {}
        self.menus: dict[str, IdleMenu] = {}

    # ------------------------------------------------------------ persistence
    def _save(self) -> None:
        data = {
            str(r.acc_id): {
                "mode": r.mode_key, "cycle": r.cycle, "started_at": r.started_at,
                "start_msg_id": r.start_msg_id, "notify_uid": r.notify_uid,
            }
            for r in self.runs.values()
        }
        tmp = self.path.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(data))
            os.replace(tmp, self.path)
        except OSError as exc:
            log.warning("could not save idle state: %s", exc)

    def _load(self) -> dict:
        try:
            data = json.loads(self.path.read_text())
            return data if isinstance(data, dict) else {}
        except Exception:  # noqa: BLE001
            return {}

    # ------------------------------------------------------------ public API
    def is_running(self, acc_id: int) -> bool:
        run = self.runs.get(acc_id)
        return run is not None and run.task is not None and not run.task.done()

    def runs_for(self, uid: int) -> list[Run]:
        """Runs the user may see: everything for the admin, otherwise only their own accounts."""
        out = []
        for run in self.runs.values():
            acc = self.app.db.get_account(run.acc_id)
            if acc is not None and self.app.can_use(uid, acc):
                out.append(run)
        return sorted(out, key=lambda r: r.acc_id)

    async def start(self, acc_id: int, mode_key: str, notify_uid: int, resume: dict | None = None,
                    stagger: float = 0.0, persist: bool = True) -> Run:
        await self.stop(acc_id, save=False)
        run = Run(acc_id=acc_id, mode_key=mode_key, notify_uid=notify_uid)
        if resume:
            try:
                run.cycle = max(1, int(resume.get("cycle", 1)))
                started_at = resume.get("started_at")
                if started_at is not None and time.time() - float(started_at) <= run.interval + CLAIM_WINDOW:
                    run.started_at = float(started_at)
                    run.start_msg_id = int(resume.get("start_msg_id", 0))
            except Exception:  # noqa: BLE001
                pass
        self.runs[acc_id] = run
        if persist:
            self._save()
        run.task = asyncio.create_task(self._worker(run, stagger), name=f"idle-{acc_id}")
        return run

    async def start_many(self, acc_ids: list[int], mode_key: str, notify_uid: int) -> list[tuple[int, bool]]:
        """Start the same mode on several accounts, staggered with random pauses (anti-flood).

        Returns [(acc_id, replaced_an_earlier_run)].
        """
        out = []
        for i, acc_id in enumerate(acc_ids):
            replaced = self.is_running(acc_id)
            stagger = i * random.uniform(self.app.cfg.delay_min, self.app.cfg.delay_max)
            await self.start(acc_id, mode_key, notify_uid, stagger=stagger)
            out.append((acc_id, replaced))
        return out

    async def stop(self, acc_id: int, save: bool = True) -> bool:
        run = self.runs.pop(acc_id, None)
        if run is None:
            return False
        if run.task and not run.task.done():
            run.task.cancel()
            await asyncio.gather(run.task, return_exceptions=True)
        if save:
            self._save()
        return True

    async def resume_saved(self) -> None:
        """After a restart: pick up every saved run whose account is still logged in."""
        saved = self._load()
        for i, (raw_id, st) in enumerate(saved.items()):
            try:
                acc_id = int(raw_id)
                acc = self.app.db.get_account(acc_id)
                if acc is None or acc.status != "ok" or st.get("mode") not in MODES:
                    continue
                run = await self.start(acc_id, st["mode"], int(st.get("notify_uid") or self.app.cfg.admin_id),
                                       resume=st, persist=False,
                                       stagger=i * random.uniform(self.app.cfg.delay_min, self.app.cfg.delay_max))
                await self._notify(run, f"▶️ <b>{esc(acc.label)}</b> · resumed {run.mode['name']} after a restart "
                                        f"(cycle {run.cycle}/{run.total}).")
            except Exception:  # noqa: BLE001
                log.exception("could not resume idle run %s", raw_id)
        self._save()

    async def shutdown(self) -> None:
        """Stop the tasks but keep the saved state, so the next start resumes them."""
        tasks = [r.task for r in self.runs.values() if r.task and not r.task.done()]
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def describe(self, run: Run) -> str:
        acc = self.app.db.get_account(run.acc_id)
        label = esc(acc.label) if acc else f"#{run.acc_id}"
        text = f"🔄 <b>{label}</b> · {run.mode['name']} · cycle {run.cycle}/{run.total}"
        if run.due is not None:
            text += f" · claim in {left(run.due - time.time())}" if run.due > time.time() else " · claiming now"
        if run.fails:
            text += f" · ⚠️ {run.fails} error(s) in a row"
        return text

    # ------------------------------------------------------------ internals
    async def _notify(self, run: Run, text: str) -> None:
        try:
            await self.app.bot.send_message(run.notify_uid, text, parse_mode="HTML")
        except Exception as exc:  # noqa: BLE001
            log.info("could not notify %s: %r", run.notify_uid, exc)

    def _label(self, run: Run) -> str:
        acc = self.app.db.get_account(run.acc_id)
        return esc(acc.label) if acc else f"#{run.acc_id}"

    async def _act(self, run: Run, targets):
        """One short step on the account: open the menu and click a button. The account is only held briefly."""
        async def go():
            async with self.app.pool.use(run.acc_id) as client:
                peer = await self.app.pool.resolve_peer(run.acc_id, client, self.app.cfg.idle_bot)
                return await command_and_click(client, peer, "/idle_explore", targets)

        return await asyncio.wait_for(go(), ACTION_TIMEOUT)

    async def _start_exploration(self, run: Run) -> None:
        """Open /idle_explore and click the mode button (claims a leftover reward first if one is blocking)."""
        button = run.mode["button"]
        for attempt in range(1, START_TRIES + 1):
            target, sent_id = await self._act(run, ["claim reward", button])
            if target == clean(button):
                run.started_at, run.start_msg_id = time.time(), sent_id
                self._save()
                log.info("#%s started %s (cycle %d/%d)", run.acc_id, run.mode["name"], run.cycle, run.total)
                return
            if target == "claim reward":
                log.info("#%s claimed a leftover reward, reopening the menu", run.acc_id)
                continue
            log.warning("#%s no %r button (attempt %d)", run.acc_id, button, attempt)
            await asyncio.sleep(RETRY_DELAY)
        raise FlowError(f"no '{button}' button from @{self.app.cfg.idle_bot} after {START_TRIES} tries")

    async def _claim(self, run: Run) -> bool:
        deadline = time.time() + CLAIM_WINDOW
        while time.time() < deadline:
            target, _ = await self._act(run, ["claim reward"])
            if target:
                return True
            await asyncio.sleep(CLAIM_RETRY)
        log.warning("#%s could not claim within %d min; moving on", run.acc_id, CLAIM_WINDOW // 60)
        return False

    async def _worker(self, run: Run, stagger: float) -> None:
        try:
            if stagger:
                await asyncio.sleep(stagger)
            while run.cycle <= run.total:
                try:
                    if run.started_at is None:
                        await self._start_exploration(run)
                    await sleep_until(run.due)
                    await self._claim(run)
                    run.cycle += 1
                    run.started_at, run.start_msg_id, run.fails = None, 0, 0
                    self._save()
                except asyncio.CancelledError:
                    raise
                except AccountDead as exc:
                    await self._notify(run, f"🔒 <b>{self._label(run)}</b> · idle stopped: {esc(exc)}")
                    self._forget(run)
                    return
                except errors.FloodWaitError as exc:
                    log.warning("#%s flood wait %ss", run.acc_id, exc.seconds)
                    await asyncio.sleep(exc.seconds + 1)
                except Exception as exc:  # noqa: BLE001  (started_at is kept, so the retry stays on schedule)
                    run.fails += 1
                    log.warning("#%s cycle %d error: %r", run.acc_id, run.cycle, exc)
                    if run.fails == NOTIFY_AFTER_FAILS:
                        await self._notify(
                            run,
                            f"⚠️ <b>{self._label(run)}</b> · idle keeps failing ({esc(type(exc).__name__)}: {esc(exc)}). "
                            "Still retrying; /idlestop to stop it.",
                        )
                    await asyncio.sleep(RETRY_DELAY)

            await self._notify(run, f"✅ <b>{self._label(run)}</b> · all {run.total} cycles of "
                                    f"{run.mode['name']} completed. Use /idle to start another.")
            self._forget(run)
        except asyncio.CancelledError:
            raise  # stop / shutdown: the saved state is kept as it is

    def _forget(self, run: Run) -> None:
        if self.runs.get(run.acc_id) is run:
            self.runs.pop(run.acc_id, None)
            self._save()
