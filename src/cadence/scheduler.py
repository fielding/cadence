"""The captain: scheduling logic and the daemon loop.

`decide` is a pure function (config + state + clock -> next action) so the
timing logic is testable without BLE. `Captain` executes actions against a live
DeskClient: warnings, safety-checked moves, and manual-move detection. `run`
is the daemon entry point.
"""

from __future__ import annotations

import asyncio
import logging
import signal
import time
from dataclasses import dataclass
from datetime import datetime

from . import notify, presence, protocol, safety
from .ble import DeskClient
from .config import DAY_NAMES, Config, validate as validate_config
from .state import State, load as load_state, mutate as mutate_state

log = logging.getLogger("cadence.scheduler")

POLL_CAP_SECONDS = 30.0  # never sleep longer than this so control intents land fast


def opposite(posture: str) -> str:
    return "stand" if posture == "sit" else "sit"


def target_inches_for(cfg: Config, posture: str) -> float:
    return cfg.heights.stand_inches if posture == "stand" else cfg.heights.sit_inches


def phase_seconds_for(cfg: Config, posture: str) -> float:
    minutes = cfg.schedule.stand_minutes if posture == "stand" else cfg.schedule.sit_minutes
    return minutes * 60.0


def nearest_posture(cfg: Config, inches: float | None) -> str:
    if inches is None:
        return "sit"  # safe default; we won't move on establish anyway
    if abs(inches - cfg.heights.stand_inches) < abs(inches - cfg.heights.sit_inches):
        return "stand"
    return "sit"


def begin_phase(st: State, posture: str, now: float) -> None:
    """Start a fresh phase in `posture`.

    Bookkeeping tied to the previous due transition — a pending snooze, the
    veto streak — is void once a new phase begins; clear it here so a veto
    from days ago is never counted as "consecutive" with the next one.
    """
    st.posture = posture
    st.phase_started_at = now
    st.snooze_until = None
    st.interrupt_streak = 0


# --- Working hours -----------------------------------------------------------

def _minutes(hhmm: str) -> int:
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def within_working_hours(cfg: Config, now: float) -> bool:
    wh = cfg.working_hours
    if not wh.enabled:
        return True
    dt = datetime.fromtimestamp(now)
    day = DAY_NAMES[dt.weekday()]
    if day not in [d.lower() for d in wh.days]:
        return False
    cur = dt.hour * 60 + dt.minute
    return _minutes(wh.start) <= cur < _minutes(wh.end)


def within_quiet_hours(cfg: Config, now: float) -> bool:
    """Whether now falls inside the no-move quiet window.

    Unlike working hours, the quiet window usually wraps midnight (e.g.
    22:00–07:00), so start > end means "after start OR before end". A
    zero-length window (start == end) is treated as no quiet hours.
    """
    qh = cfg.quiet_hours
    if not qh.enabled:
        return False
    dt = datetime.fromtimestamp(now)
    cur = dt.hour * 60 + dt.minute
    start, end = _minutes(qh.start), _minutes(qh.end)
    if start == end:
        return False
    if start < end:
        return start <= cur < end
    return cur >= start or cur < end


# --- Pure decision -----------------------------------------------------------

@dataclass
class Action:
    kind: str  # "sleep" | "establish" | "transition"
    seconds: float = 0.0
    target_posture: str | None = None
    reason: str = ""


def decide(cfg: Config, state: State, now: float, idle_seconds: float | None = None) -> Action:
    """Decide the next action. Never performs side effects.

    idle_seconds is the time since last user input (None = unknown, treated
    as present so a broken probe never silently disables the schedule).
    """
    if not state.enabled or not cfg.schedule.enabled or state.paused:
        return Action("sleep", POLL_CAP_SECONDS, reason="disabled/paused")

    if not within_working_hours(cfg, now):
        return Action("sleep", POLL_CAP_SECONDS, reason="outside working hours")

    # Quiet hours override everything below: the desk holds still through the
    # night. The run loop eases the phase back in when the window lifts.
    if within_quiet_hours(cfg, now):
        return Action("sleep", POLL_CAP_SECONDS, reason="quiet hours")

    if (
        cfg.presence.enabled
        and idle_seconds is not None
        and idle_seconds >= cfg.presence.idle_threshold_minutes * 60
    ):
        return Action("sleep", POLL_CAP_SECONDS, reason="user idle/away")

    # Below the away threshold, but still don't move the desk for an empty
    # room: a due transition fires only on recent input. Held transitions
    # fire within one poll tick of the user returning.
    recently_active = (
        not cfg.presence.enabled
        or idle_seconds is None
        or idle_seconds <= cfg.presence.active_threshold_minutes * 60
    )

    # Manual one-shot: force the next transition now.
    if state.pending == "next":
        if not recently_active:
            return Action("sleep", POLL_CAP_SECONDS, reason="due, waiting for user activity")
        cur = state.posture if state.posture in ("sit", "stand") else "sit"
        return Action("transition", target_posture=opposite(cur), reason="manual next")

    if state.snooze_until and now < state.snooze_until:
        return Action("sleep", min(state.snooze_until - now, POLL_CAP_SECONDS), reason="snoozed")

    # First armed tick: adopt the current posture without moving.
    if state.posture not in ("sit", "stand") or state.phase_started_at is None:
        return Action("establish", reason="adopt current posture on start")

    elapsed = now - state.phase_started_at
    remaining = phase_seconds_for(cfg, state.posture) - elapsed
    if remaining > 0:
        return Action("sleep", min(remaining, POLL_CAP_SECONDS), reason="phase in progress")

    if not recently_active:
        return Action("sleep", POLL_CAP_SECONDS, reason="due, waiting for user activity")

    return Action(
        "transition",
        target_posture=opposite(state.posture),
        reason=f"{state.posture} phase elapsed",
    )


# --- Live execution ----------------------------------------------------------

class MoveFailed(Exception):
    """A movement command was ACKed but the desk did not move.

    Observed live: after ~30+ min connected, the controller ACKs writes but
    ignores movement commands; a fresh connection fixes it. Raising tears down
    the connection so the reconnect loop can retry the transition cleanly.
    """


class CollisionDetected(Exception):
    """The desk moved but reversed and settled far from target — the
    controller's anti-collision backoff (it retreats ~1.8in after contact).

    Never auto-retry into a possible obstruction: notify the user and back
    off instead.
    """


class MoveInterrupted(Exception):
    """The desk stopped short of target WITHOUT the anti-collision backoff —
    the signature of the user stopping it from the handset.

    Stopping the desk by hand is the natural "not now" gesture: treat it as
    a snooze, not a fault.
    """


class Captain:
    def __init__(self, cfg: Config, client: DeskClient):
        self.cfg = cfg
        self.client = client
        self._commanded_move = False  # suppress manual-move detection during our moves

    def _inches(self, raw: int | None) -> float | None:
        if raw is None:
            return None
        cal = self.cfg.calibration
        return protocol.raw_to_inches(raw, cal.raw_units_per_inch, cal.offset_inches)

    def current_inches(self) -> float | None:
        r = self.client.latest_height
        return self._inches(r.raw if r else None)

    async def warn(self, target_posture: str) -> None:
        w = self.cfg.warning
        msg = f"Desk moving to {target_posture} in {int(self.cfg.schedule.warning_seconds)}s"
        if w.mode in ("notify", "both"):
            notify.notify("cadence", msg, sound=w.sound)
        if w.mode in ("tap", "both") and w.enabled:
            await self._tap()

    async def _tap(self) -> None:
        """Small physical nudge: up by delta, back down, repeated. Skipped if
        height is unknown (we never issue blind relative moves)."""
        cur = self.current_inches()
        if cur is None:
            log.warning("skipping physical tap: current height unknown")
            return
        w = self.cfg.warning
        offset = self.cfg.calibration.offset_inches
        back = protocol.inches_to_goto_mm(cur, offset)
        # Compute the delta in mm with an 8mm floor: the controller's goto
        # deadband swallows smaller moves (7mm confirmed ignored live).
        delta_mm = max(8, round(w.tap_delta_inches * protocol.MM_PER_INCH))
        up = back + delta_mm
        self._commanded_move = True
        try:
            await self.client.stop()  # clear any stale goto session
            for _ in range(max(1, w.tap_count)):
                await self.client.goto_mm(up)
                await asyncio.sleep(w.tap_pause_ms / 1000)
                await self.client.goto_mm(back)
                await asyncio.sleep(w.tap_pause_ms / 1000)
        finally:
            self._commanded_move = False

    async def move_to(self, target_inches: float, *, settle_timeout: float = 40.0) -> None:
        """Issue a goto, verify the desk actually moves, and hold the
        commanded-move flag until motion settles.

        Raises MoveFailed if the controller ACKs but never moves (stale
        connection) or the desk settles far from the target (collision)."""
        mm = protocol.inches_to_goto_mm(target_inches, self.cfg.calibration.offset_inches)
        start = self.current_inches()
        if start is not None and abs(start - target_inches) <= 0.3:
            return  # already there; a goto this small is deadband anyway
        # Track the trajectory extreme across the WHOLE move (including the
        # motion-start checks) so a handset stop can be told apart from the
        # anti-collision backoff even if contact happens early.
        going_up = start is None or target_inches > start
        extreme: list[float] = [start] if start is not None else []

        def observe() -> float | None:
            cur = self.current_inches()
            if cur is None:
                return None
            if not extreme:
                extreme.append(cur)
            elif (cur > extreme[0]) if going_up else (cur < extreme[0]):
                extreme[0] = cur
            return cur

        self._commanded_move = True
        try:
            await self.client.stop()  # clear any stale goto session
            await self.client.goto_mm(mm)
            if not await self._motion_started(start, observe=observe):
                log.warning("goto %.1fin produced no movement; STOP + one retry", target_inches)
                await self.client.stop()
                await self.client.goto_mm(mm)
                if not await self._motion_started(start, observe=observe):
                    raise MoveFailed(f"desk ignored goto to {target_inches:.1f}in")

            # Motion confirmed; wait for settle (no change for 2s).
            last_in = None
            stable = 0.0
            waited = 0.0
            while waited < settle_timeout and stable < 2.0:
                await asyncio.sleep(0.5)
                waited += 0.5
                cur = observe()
                if cur == last_in:
                    stable += 0.5
                else:
                    stable = 0.0
                    last_in = cur

            final = self.current_inches()
            if final is not None and abs(final - target_inches) > 1.0:
                # Settled well short of target. Anti-collision retreats ~1.8in
                # from the contact point; a handset stop holds where it
                # stopped. Use the reversal depth to tell them apart.
                reversal = 0.0
                if extreme:
                    reversal = (extreme[0] - final) if going_up else (final - extreme[0])
                # Anti-collision stops mid-travel (contact minus ~1.8in); only
                # a human drives the desk back to where it started.
                returned_home = (
                    start is not None and final is not None and abs(final - start) <= 0.6
                )
                if reversal > 1.2 and not returned_home:
                    raise CollisionDetected(
                        f"desk settled at {final:.1f}in, expected {target_inches:.1f}in "
                        f"after backing off {reversal:.1f}in (obstruction)"
                    )
                raise MoveInterrupted(
                    f"desk stopped at {final:.1f}in short of {target_inches:.1f}in "
                    "(user interrupt)"
                )
        finally:
            self._commanded_move = False

    async def _motion_started(
        self, start_inches: float | None, wait: float = 4.0, observe=None
    ) -> bool:
        """True once the height stream shows real movement from start.

        `observe` (when given) samples the height so the caller can track the
        trajectory extreme from the very first reading.
        """
        waited = 0.0
        while waited < wait:
            await asyncio.sleep(0.5)
            waited += 0.5
            cur = observe() if observe else self.current_inches()
            if start_inches is None or (cur is not None and abs(cur - start_inches) > 0.15):
                return True
        return False

    async def transition(self, state: State, target_posture: str, reason: str) -> bool:
        """Warn, safety-check, then move. Returns True if the move was issued."""
        target = target_inches_for(self.cfg, target_posture)
        cur = self.current_inches()
        decision = safety.check_move(
            self.cfg,
            state,
            target,
            height_known=cur is not None,
            is_moving=False,
            desk_error=False,
        )
        if not decision.allowed:
            log.warning("move to %s blocked: %s", target_posture, decision.reason)
            return False

        log.info(
            "transition: warn then move %s -> %s (%.1fin -> %.1fin) [%s]",
            state.posture,
            target_posture,
            cur if cur is not None else float("nan"),
            decision.target_inches,
            reason,
        )
        await self.warn(target_posture)
        await asyncio.sleep(self.cfg.schedule.warning_seconds)
        await self.move_to(decision.target_inches or target)
        log.info(
            "MOVED from=%.2fin to=%.2fin posture=%s reason=%s",
            cur if cur is not None else float("nan"),
            decision.target_inches or target,
            target_posture,
            reason,
        )
        return True


# --- Daemon ------------------------------------------------------------------

RECONNECT_DELAY_SECONDS = 15.0
KEEPALIVE_POLL_SECONDS = 60.0

# Repeated rapid drops usually mean another BLE central (typically the vendor
# phone app) is fighting for the desk connection. Observed live: with the
# AiDesk-paired phone in range, the link dropped every 1-8 minutes; with
# phone Bluetooth off it held indefinitely.
INTERFERENCE_WINDOW_SECONDS = 600.0
INTERFERENCE_DROP_THRESHOLD = 3
INTERFERENCE_NOTIFY_COOLDOWN_SECONDS = 1800.0
INTERFERENCE_HINT = (
    "Desk Bluetooth keeps dropping. Another device may be competing for the "
    "connection - close desk apps (e.g. AiDesk) or turn off Bluetooth on "
    "phones/tablets that have paired with the desk."
)


def interference_suspected(drop_times: list[float], now: float) -> bool:
    """True when enough recent drops cluster inside the detection window.

    Mutates drop_times to discard entries older than the window.
    """
    drop_times[:] = [t for t in drop_times if now - t < INTERFERENCE_WINDOW_SECONDS]
    return len(drop_times) >= INTERFERENCE_DROP_THRESHOLD


async def run(cfg: Config) -> None:
    """Daemon loop. Connects to the desk and drives the schedule, reconnecting
    forever if the BLE link drops."""
    if cfg.device.address is None:
        raise SystemExit("no device configured — run `cadence scan` first")
    if not cfg.device.verified:
        raise SystemExit(
            "desk has not passed verification — run `cadence setup` first "
            "(or set device.verified = true in config if you've proven the "
            "protocol yourself)"
        )
    # Fail fast on a broken config: a malformed time string would otherwise
    # blow up mid-loop and be misdiagnosed as a BLE drop, reconnecting forever.
    if problems := validate_config(cfg):
        raise SystemExit("config errors:\n  " + "\n  ".join(problems))

    # Arm-on-start policy: state.enabled gates movement. require_manual_enable
    # means the daemon starts disarmed until `cadence resume`.
    def _arm(st: State) -> None:
        st.enabled = not cfg.safety.require_manual_enable_on_start
        st.paused = False
        st.daemon_pid = _getpid()

    mutate_state(_arm)
    if cfg.safety.require_manual_enable_on_start:
        log.info("started disarmed (require_manual_enable_on_start); run `cadence resume`")

    # CLI control commands (next/pause/resume/snooze) send SIGUSR1 after
    # writing state so the daemon reacts immediately instead of waiting out
    # its poll sleep.
    wake = asyncio.Event()
    try:
        asyncio.get_running_loop().add_signal_handler(signal.SIGUSR1, wake.set)
    except (NotImplementedError, ValueError):  # non-unix or nested loop
        pass

    drop_times: list[float] = []
    last_interference_warn = 0.0
    while True:
        try:
            await _run_connected(cfg, wake)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 — BLE drops, timeouts, etc.
            now = time.time()
            drop_times.append(now)
            if (
                interference_suspected(drop_times, now)
                and now - last_interference_warn > INTERFERENCE_NOTIFY_COOLDOWN_SECONDS
            ):
                last_interference_warn = now
                log.warning(
                    "%d drops in %.0f min — %s",
                    len(drop_times), INTERFERENCE_WINDOW_SECONDS / 60, INTERFERENCE_HINT,
                )
                notify.notify("cadence", INTERFERENCE_HINT)
            log.warning("desk connection lost (%s); reconnecting in %.0fs",
                        e, RECONNECT_DELAY_SECONDS)
            await asyncio.sleep(RECONNECT_DELAY_SECONDS)


async def _sleep_until_woken(wake: asyncio.Event, seconds: float) -> None:
    """Sleep, but return immediately if a control signal arrives."""
    try:
        await asyncio.wait_for(wake.wait(), timeout=seconds)
        wake.clear()
    except asyncio.TimeoutError:
        pass


async def _run_connected(cfg: Config, wake: asyncio.Event) -> None:
    """One connection lifetime: connect and drive the schedule until the link
    breaks (exception) — the caller handles reconnect."""

    def on_height(reading: protocol.HeightReading) -> None:
        # Detect manual moves: a height change we didn't command.
        # The desk streams ~5Hz once polled; skip the disk write when nothing
        # changed (the lock-free pre-check is safe — apply re-checks inside
        # the mutate lock).
        if load_state().last_known_raw_height == reading.raw:
            return

        def apply(s: State) -> None:
            prev = s.last_known_raw_height
            if prev == reading.raw:
                return
            s.last_known_raw_height = reading.raw
            cal = cfg.calibration
            s.last_known_inches = protocol.raw_to_inches(reading.raw, cal.raw_units_per_inch, cal.offset_inches)
            if (
                not captain._commanded_move
                and prev is not None
                and abs(reading.raw - prev) > cal.raw_units_per_inch * 0.3  # >0.3in jump
            ):
                s.last_manual_move_at = time.time()
                if cfg.behavior.reset_timer_on_manual_move:
                    s.phase_started_at = time.time()
                    s.posture = "unknown"  # re-establish from new height
                log.info("manual move detected (raw %s -> %s); timer reset", prev, reading.raw)

        mutate_state(apply)

    client = DeskClient(cfg.device, on_height=on_height)
    captain = Captain(cfg, client)

    async with client:
        log.info("connected to desk %s", cfg.device.address)
        await client.read_height(wait=3.0)  # prime latest_height
        last_poll = time.time()
        was_idle = False
        was_quiet = False
        while True:
            st = load_state()
            now = time.time()

            # Keep-alive: re-poll periodically so the height stream stays
            # fresh (manual-move detection) and the link doesn't idle out.
            if now - last_poll > KEEPALIVE_POLL_SECONDS:
                await client.request_limits()
                last_poll = now

            idle = presence.hid_idle_seconds() if cfg.presence.enabled else None
            is_idle = (
                idle is not None
                and idle >= cfg.presence.idle_threshold_minutes * 60
            )
            if was_idle and not is_idle:
                # Never trust remembered posture across a break: the desk may
                # have moved (or a transition collided) while the user was
                # away. Re-derive it from the actual height so the fresh phase
                # matches reality.
                cur = captain.current_inches()
                derived = nearest_posture(cfg, cur) if cur is not None else st.posture
                if derived != st.posture:
                    log.info(
                        "user returned; posture corrected %s -> %s (desk at %.1fin)",
                        st.posture, derived, cur,
                    )
                else:
                    log.info("user returned after idle; resetting phase timer")

                def on_return(s: State) -> None:
                    if cfg.presence.reset_timer_on_return and derived in ("sit", "stand"):
                        begin_phase(s, derived, now)
                    else:
                        s.posture = derived

                st = mutate_state(on_return)
            was_idle = is_idle

            # Ease in when quiet hours lift: the desk held still all night, so
            # don't fire an overnight-overdue transition the instant the window
            # ends. Re-derive posture from the actual height (it may have been
            # moved by hand overnight) and restart the phase, so the next move
            # is a full phase away. Mirrors the idle-return reset above.
            is_quiet = within_quiet_hours(cfg, now)
            if was_quiet and not is_quiet:
                cur = captain.current_inches()
                derived = nearest_posture(cfg, cur) if cur is not None else st.posture
                st = mutate_state(lambda s: begin_phase(s, derived, now))
                log.info("quiet hours ended; resetting phase timer (posture=%s)", derived)
            was_quiet = is_quiet

            action = decide(cfg, st, now, idle_seconds=idle)

            if action.kind == "sleep":
                await _sleep_until_woken(
                    wake, max(1.0, min(action.seconds, KEEPALIVE_POLL_SECONDS))
                )
                continue

            if action.kind == "establish":
                derived = nearest_posture(captain.cfg, captain.current_inches())
                st = mutate_state(lambda s: begin_phase(s, derived, now))
                log.info("established posture=%s", st.posture)
                continue

            if action.kind == "transition":
                target = action.target_posture or opposite(st.posture)
                try:
                    moved = await captain.transition(st, target, action.reason)
                except MoveInterrupted as e:

                    def on_veto(s: State) -> None:
                        s.pending = None
                        s.interrupt_streak += 1
                        if s.interrupt_streak >= 2:
                            # Two vetoes of the same transition: they mean it.
                            # Restart the current phase and stop asking.
                            s.phase_started_at = time.time()
                            s.snooze_until = None
                            s.interrupt_streak = 0
                        else:
                            s.snooze_until = time.time() + cfg.behavior.snooze_minutes * 60

                    st = mutate_state(on_veto)
                    if st.snooze_until is None:
                        log.info("second veto (%s); restarting %s phase", e, st.posture)
                        notify.notify(
                            "cadence",
                            f"Understood — restarting your {st.posture} timer.",
                        )
                    else:
                        mins = cfg.behavior.snooze_minutes
                        log.info("user interrupted the move (%s); snoozing %.0fm", e, mins)
                        notify.notify(
                            "cadence",
                            f"Got it — staying put. I'll ask again in {mins:.0f} minutes.",
                        )
                    continue
                except CollisionDetected as e:
                    log.error("collision during transition: %s", e)

                    def on_collision(s: State) -> None:
                        s.pending = None
                        s.collision_streak += 1
                        if s.collision_streak >= cfg.safety.collision_pause_threshold:
                            s.paused = True
                        else:
                            s.snooze_until = time.time() + 300

                    st = mutate_state(on_collision)
                    if st.paused:
                        log.error(
                            "%d consecutive collisions; pausing automation",
                            st.collision_streak,
                        )
                        notify.notify(
                            "cadence",
                            f"Paused after {st.collision_streak} collisions in a row. "
                            "Clear the desk (or lower anti-collision sensitivity), "
                            "then run `cadence resume`.",
                        )
                    else:
                        notify.notify("cadence", f"Desk stopped short: {e}. Snoozing 5m.")
                    continue

                # consume one-shot + reset cycle bookkeeping
                def on_complete(s: State) -> None:
                    s.pending = None
                    s.snooze_until = None
                    if moved:
                        begin_phase(s, target, time.time())
                        s.last_auto_move_at = time.time()
                        s.collision_streak = 0

                st = mutate_state(on_complete)
                if not moved:
                    # Blocked by a safety guard; don't spin on it.
                    await _sleep_until_woken(wake, POLL_CAP_SECONDS)
                continue


def _getpid() -> int:
    import os

    return os.getpid()
