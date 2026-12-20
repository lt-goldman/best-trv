"""Pure control logic for Best TRV.

Deliberately free of any `homeassistant` import: this is the part of the
integration that can be unit-tested without spinning up hass, and it is
where the mirrored-temperature math, the changeover debounce and the
zigbee-write throttling live. `climate.py` wires this up to real entities
and services.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime, time as time_of_day, timedelta
from enum import Enum
from typing import Any, Collection, Hashable, Mapping

# Monday=0 .. Sunday=6, matching `date.weekday()` - this order is load-bearing
# for the lookback in get_active_schedule_slot, not just a display choice.
DAY_KEYS: tuple[str, ...] = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


class SystemWaterMode(str, Enum):
    """Which direction the shared hydronic loop is currently running."""

    HEAT = "heat"
    COOL = "cool"


class HvacAction(str, Enum):
    HEATING = "heating"
    COOLING = "cooling"
    IDLE = "idle"
    OFF = "off"


def compute_sensor_feed_temperature(
    *,
    mode: SystemWaterMode,
    setpoint: float,
    real_temperature: float,
    min_bound: float,
    max_bound: float,
) -> float:
    """Return the value to feed the TRV's external-temperature input.

    Heating: pass the real room temperature straight through - the TRV's
    own heat-only logic is already correct.

    Cooling: mirror the real temperature around the setpoint so that the
    TRV's heat-only logic drives the valve in the opposite, correct
    direction for a room fed by cold water::

        fake = 2 * setpoint - real

    The further the room drifts from setpoint, the further the TRV is told
    it has drifted the other way, so it keeps opening rather than
    throttling back as it would if we simply forced a high setpoint.

    The result is clamped to whatever range this TRV's external-temperature
    input actually accepts.
    """
    if mode is SystemWaterMode.HEAT:
        feed = real_temperature
    else:
        feed = (2 * setpoint) - real_temperature
    return min(max(feed, min_bound), max_bound)


def round_to_step(
    value: float, *, step: float, min_bound: float, max_bound: float
) -> float:
    """Snap `value` to the TRV's actual resolution before pushing it.

    Changes finer than the device keeps are not worth a Zigbee write.
    Re-clamps after rounding in case the nearest step lands just outside the
    bound.
    """
    if step <= 0:
        return min(max(value, min_bound), max_bound)
    # The outer round() only removes float noise (206 * 0.1 is not exactly
    # 20.6), so the value compares and displays cleanly.
    snapped = round(round(value / step) * step, 3)
    return min(max(snapped, min_bound), max_bound)


def estimate_hvac_action(
    *,
    mode: SystemWaterMode,
    feed_temperature: float,
    setpoint: float,
    assumed_deadband: float,
) -> HvacAction:
    """Best-effort guess at what the valve is doing right now.

    The Aqara E1 exposes no valve position or running state, so this infers
    intent from the same feed value we send it, assuming a symmetrical
    on-device hysteresis. It is an estimate for display purposes only, not
    a measurement - document it as such wherever it is surfaced.
    """
    if feed_temperature <= setpoint - assumed_deadband:
        return HvacAction.COOLING if mode is SystemWaterMode.COOL else HvacAction.HEATING
    if feed_temperature >= setpoint + assumed_deadband:
        return HvacAction.IDLE
    # Inside the deadband the TRV could be holding either decision; report
    # idle rather than claim a state we cannot actually verify.
    return HvacAction.IDLE


@dataclass
class ChangeoverDebouncer:
    """Requires a changeover reading to hold steady before switching mode.

    Protects against a flapping changeover sensor (e.g. a shunt valve mid
    travel) yanking the TRV between heat- and cool-direction logic during
    the transition itself.
    """

    debounce_seconds: float
    _confirmed_mode: SystemWaterMode = field(default=SystemWaterMode.HEAT)
    _pending_mode: SystemWaterMode | None = field(default=None)
    _pending_since: float | None = field(default=None)

    def update(self, raw_mode: SystemWaterMode, now: float | None = None) -> SystemWaterMode:
        """Feed a fresh raw reading, return the debounced confirmed mode."""
        now = time.monotonic() if now is None else now

        if raw_mode == self._confirmed_mode:
            self._pending_mode = None
            self._pending_since = None
            return self._confirmed_mode

        if raw_mode != self._pending_mode:
            self._pending_mode = raw_mode
            self._pending_since = now
            return self._confirmed_mode

        assert self._pending_since is not None
        if now - self._pending_since >= self.debounce_seconds:
            self._confirmed_mode = raw_mode
            self._pending_mode = None
            self._pending_since = None

        return self._confirmed_mode

    @property
    def confirmed_mode(self) -> SystemWaterMode:
        return self._confirmed_mode


@dataclass(frozen=True)
class ScheduleSlot:
    """One (time, temperature) entry in a day's schedule."""

    time: time_of_day
    temperature: float


def get_active_schedule_slot(
    schedule: dict[str, list[ScheduleSlot]], now: datetime
) -> tuple[str, ScheduleSlot] | None:
    """Return the (day_key, slot) in force at `now`, or None if unused.

    None means no slot is configured anywhere in the schedule - scheduling
    is simply not in use, distinct from "a day has no slots of its own".

    Each day's slots are sorted by time; the active one is the last slot at
    or before `now`'s time-of-day. If `now` is earlier than today's first
    slot (or today has no slots at all), control carries over from the most
    recent earlier day's last slot - exactly how a real time-based
    thermostat schedule holds overnight and across days left unconfigured
    (e.g. only Monday set means every day holds Monday's last value until
    the next explicitly configured day). Looks back a full week so a
    single configured day still resolves correctly on any day.
    """
    if not any(schedule.get(day) for day in DAY_KEYS):
        return None

    for offset in range(8):  # today, then up to 7 days back (a full week)
        check_date = now.date() - timedelta(days=offset)
        day_key = DAY_KEYS[check_date.weekday()]
        slots = sorted(schedule.get(day_key, ()), key=lambda s: s.time)
        if not slots:
            continue
        if offset == 0:
            candidates = [s for s in slots if s.time <= now.time()]
            if candidates:
                return (day_key, candidates[-1])
            continue  # today has slots, but none have started yet
        return (day_key, slots[-1])
    return None  # unreachable given the guard above


def parse_time_string(value: str) -> time_of_day:
    """Parse "HH:MM" or "HH:MM:SS" (what HA's TimeSelector returns)."""
    parts = [int(part) for part in value.split(":")]
    while len(parts) < 3:
        parts.append(0)
    hour, minute, second = parts[0], parts[1], parts[2]
    return time_of_day(hour, minute, second)


def parse_schedule_config(
    raw: dict[str, list[dict[str, object]]],
) -> dict[str, list[ScheduleSlot]]:
    """Turn the JSON-serializable config-entry representation into slots.

    Config entries can only hold JSON-safe data, so each slot is stored as
    `{"time": "07:00:00", "temperature": 21.0}` rather than a real
    `datetime.time` - this is the one place that gets parsed back.
    """
    parsed: dict[str, list[ScheduleSlot]] = {}
    for day_key, slots in raw.items():
        parsed[day_key] = [
            ScheduleSlot(
                time=parse_time_string(str(slot["time"])),
                temperature=float(slot["temperature"]),
            )
            for slot in slots
        ]
    return parsed


def resolve_effective_schedule_raw(
    raw_chain: list[dict[str, list[dict[str, object]]]],
) -> dict[str, list[dict[str, object]]]:
    """Merge a template-inheritance chain of raw schedules into one.

    `raw_chain` is ordered nearest-first:
    `[own_or_starting_node, parent, grandparent, ..., root]`. For each of
    `DAY_KEYS`, the first raw dict in the chain that HAS that day key -
    even if its value is an empty list - wins for that day; a day key
    present in none of them is simply absent from the result. That's
    identical to "no schedule for this day" - already exactly what
    `get_active_schedule_slot` treats as "carry over from an earlier day"
    (or, if nothing in the whole week resolves to anything, "scheduling
    unused"). No new fallback logic needed there.

    A day key being *absent* from one of the chain's dicts means "this
    node says nothing, defer to the parent" - a day key present with an
    empty list means "this node explicitly overrides to no slots," which
    wins even over a parent that does have slots for that day. That
    distinction is the whole point of a template chain versus a flat copy.

    Pure and JSON-safe in, JSON-safe out (the same raw shape config
    entries store), so the result composes directly with
    `parse_schedule_config` exactly like a room's own `CONF_SCHEDULE` does
    today.
    """
    resolved: dict[str, list[dict[str, object]]] = {}
    for day_key in DAY_KEYS:
        for raw in raw_chain:
            if day_key in raw:
                resolved[day_key] = raw[day_key]
                break
    return resolved


# The single "which schedule does this room follow?" choice offered in a
# room's Configure -> Schedule step. Everything else the dropdown can hold is
# the entry id of a shared schedule - those can never collide with these two
# tokens, because HA entry ids are 26-character ULIDs.
SCHEDULE_CHOICE_NONE = "none"
SCHEDULE_CHOICE_OWN = "own"


def schedule_choice_from_state(
    *,
    enabled: bool,
    follows_shared: bool,
    shared_entry_id: str | None,
    known_shared_entry_ids: Collection[str],
    has_own_schedule: bool,
) -> str:
    """Collapse a room's stored schedule fields into the one dropdown value.

    The room stores `enabled`, a source ("own" vs. a shared schedule) and the
    followed schedule's entry id as three separate keys; the user thinks of it
    as one choice. Switched off always reads as "none", whatever the other two
    say. A room pointing at a shared schedule that no longer exists (or that
    never got picked) also reads as "none": the control loop already treats
    that as "no schedule" (see climate.py `_resolve_schedule_raw`), so the
    dropdown shows what the room actually does.

    "Own" is a legacy choice: it only exists for a room that really has a
    schedule of its own stored (set up before shared schedules existed). A
    room on its own source with nothing stored runs nothing, so it reads as
    "none" - there is no "own" entry to show for it.
    """
    if not enabled:
        return SCHEDULE_CHOICE_NONE
    if not follows_shared:
        return SCHEDULE_CHOICE_OWN if has_own_schedule else SCHEDULE_CHOICE_NONE
    if shared_entry_id and shared_entry_id in known_shared_entry_ids:
        return shared_entry_id
    return SCHEDULE_CHOICE_NONE


def schedule_state_from_choice(choice: str) -> tuple[bool, str | None]:
    """Inverse of `schedule_choice_from_state`: `(enabled, shared_entry_id)`.

    `shared_entry_id` is None for "none" and "own" - for "none" on purpose:
    the room goes back to its own (kept, just inactive) schedule instead of
    staying pointed at a shared one it is no longer using, so the card never
    shows "follows X" for a room that is switched off.
    """
    if choice == SCHEDULE_CHOICE_NONE:
        return False, None
    if choice == SCHEDULE_CHOICE_OWN:
        return True, None
    return True, choice


def upgrade_legacy_refresh_setting(
    settings: Mapping[str, Any], *, key: str, legacy: float, current: float
) -> dict[str, Any]:
    """Copy of `settings` with a stored `legacy` refresh interval moved to `current`.

    The feed refresh used to be sent every 90 seconds by default and is now a
    slow safety net. Entries created back then still store the old default,
    and would keep flooding the TRV with it. Any other stored value is a
    deliberate choice and stays. Settings without the key (a schedule entry)
    come back unchanged.
    """
    upgraded = dict(settings)
    if upgraded.get(key) == legacy:
        upgraded[key] = current
    return upgraded


# Why a feed temperature is (re)sent. The reason matters to the caller: all
# of them send the value, but only FEED_VALUE_LOST and FEED_REFRESH also
# re-assert the `sensor: external` choice on the TRV (a lost sensor choice is
# already visible in the select's own state, a lost value is not).
FEED_FIRST = "first"
FEED_CHANGED = "changed"
FEED_SENSOR_LOST = "sensor_lost"
FEED_VALUE_LOST = "value_lost"
FEED_REFRESH = "refresh"


def feed_push_reason(
    *,
    last_sent: float | None,
    new_value: float,
    min_delta: float,
    last_sent_at: float | None,
    forced_refresh_seconds: float,
    reported_temperature: float | None,
    reported_sensor_external: bool | None,
    settle_seconds: float,
    tolerance: float,
    now: float | None = None,
) -> str | None:
    """Say why the feed temperature should be sent now, or None if it should not.

    In order of precedence:

    - `FEED_FIRST`: nothing was sent yet.
    - `FEED_CHANGED`: the value moved by at least `min_delta` since the last
      one that went through.
    - `FEED_SENSOR_LOST` / `FEED_VALUE_LOST`: the TRV itself says it lost the
      value - it reports reading its own probe instead of the external
      input, or its reported temperature is not what was sent. The TRV is a
      sleepy battery device and answers late, so this is only believed once
      `settle_seconds` have passed since the last send.
    - `FEED_REFRESH`: `forced_refresh_seconds` have passed without any of the
      above. A safety net only, for a TRV that falls back silently without
      reporting it.

    `reported_*` are what the TRV reports (None = it does not say, which
    never counts as a loss). `last_sent_at` is the time of the last send that
    went through.
    """
    now = time.monotonic() if now is None else now

    if last_sent is None:
        return FEED_FIRST
    if abs(new_value - last_sent) >= min_delta:
        return FEED_CHANGED

    if last_sent_at is None:
        return None
    since = now - last_sent_at
    if since >= settle_seconds:
        if reported_sensor_external is False:
            return FEED_SENSOR_LOST
        if reported_temperature is not None and abs(reported_temperature - last_sent) > tolerance:
            return FEED_VALUE_LOST
    if since >= forced_refresh_seconds:
        return FEED_REFRESH
    return None


def feed_in_sync(
    *,
    last_sent: float | None,
    reported_temperature: float | None,
    reported_sensor_external: bool | None,
    tolerance: float,
) -> bool:
    """Whether the TRV positively reports holding the feed temperature sent.

    True only when it reports a temperature matching `last_sent` and does not
    report reading its own probe. A TRV that reports nothing is not "in
    sync": there is nothing to reset any pacing against.
    """
    if last_sent is None or reported_temperature is None:
        return False
    if reported_sensor_external is False:
        return False
    return abs(reported_temperature - last_sent) <= tolerance


@dataclass
class _PendingCommand:
    value: Any
    attempts: int = 0
    next_retry_at: float = 0.0
    # True once this exact value was sent successfully (or the device was seen
    # holding it already). The entry is kept, not dropped: forgetting it made
    # every later tick look like a brand-new command.
    succeeded: bool = False


class CommandQueue:
    """Decides whether a command is worth (re)attempting right now.

    Sends nothing itself - the caller still owns the actual service call.
    This only tracks, per command key, whether the desired value has
    changed since the last successful send, or whether a previous failed
    attempt's backoff has elapsed. A value that was sent successfully is
    remembered: asking again for the same value is a no-op unless the caller
    says the device no longer agrees (`drifted`) or insists (`force`).

    Exists because Zigbee/Z2M writes can fail transiently (a confirmed,
    real failure mode on this project - see adapters/aqara_e1_z2m.py), and
    a single best-effort attempt with no follow-up leaves the system stuck
    on a stale command until something unrelated happens to change the
    desired value again. `async_set_enabled`/`async_set_setpoint` had
    exactly that gap before this existed: no periodic re-check at all, so
    a failed enable or setpoint sync could silently persist indefinitely.

    Retries continue indefinitely (no attempt cap) with exponential
    backoff capped at the last configured step - a transient failure can
    resolve itself at any time, and each caller ties retry checks to its
    own regular tick anyway, so there's no unbounded resource cost to
    just keep trying slowly.
    """

    def __init__(self, backoff_seconds: tuple[float, ...] = (30.0, 60.0, 120.0, 300.0)) -> None:
        self._backoff_seconds = backoff_seconds
        self._pending: dict[Hashable, _PendingCommand] = {}

    def should_attempt(
        self,
        key: Hashable,
        value: Any,
        *,
        now: float | None = None,
        force: bool = False,
        drifted: bool = False,
    ) -> bool:
        """Whether `key` is worth attempting with `value` right now.

        Always true the first time a value is seen, or whenever it changes
        from what was last pending/attempted - a genuinely new desired
        value is never held back by an older value's backoff.

        A value that already succeeded is not sent again, except:

        - `force`: the caller has its own reason to repeat it (the feed
          temperature's periodic refresh) and wants no pacing at all.
        - `drifted`: the device reports something other than `value`
          (changed on the TRV itself, rebooted, lost the command). That
          re-sends, but paced by the same backoff as a failure - a device
          that keeps disagreeing is not hammered every tick. Once the
          device agrees again, the pacing starts over.

        A value still waiting for its first success is retried only once
        its backoff has elapsed.
        """
        now = time.monotonic() if now is None else now
        pending = self._pending.get(key)
        if pending is None or pending.value != value:
            self._pending[key] = _PendingCommand(value=value)
            return True
        if pending.succeeded:
            if force:
                pending.succeeded = False
                pending.attempts = 0
                pending.next_retry_at = 0.0
                return True
            if drifted:
                if now < pending.next_retry_at:
                    return False
                pending.succeeded = False
                return True
            pending.attempts = 0  # the device agrees: start the pacing over
            return False
        return now >= pending.next_retry_at

    def mark_attempted(self, key: Hashable, *, now: float | None = None) -> None:
        """Record a failed (or in-flight) attempt and schedule the backoff
        before `should_attempt` will allow trying this same value again."""
        now = time.monotonic() if now is None else now
        pending = self._pending.get(key)
        if pending is None:
            return
        pending.attempts += 1
        step = min(pending.attempts - 1, len(self._backoff_seconds) - 1)
        pending.next_retry_at = now + self._backoff_seconds[step]

    def mark_succeeded(self, key: Hashable) -> None:
        """Remember that `key`'s current value went through.

        The value stays on record, so asking for it again is a no-op (see
        `should_attempt`).
        """
        pending = self._pending.get(key)
        if pending is not None:
            pending.succeeded = True

    def mark_applied(self, key: Hashable, value: Any) -> None:
        """The device already holds `value`: record it as done without sending.

        Also settles a command that kept failing only because the device
        never answers a request that changes nothing (a TRV that is already
        in the requested mode).
        """
        self._pending[key] = _PendingCommand(value=value, succeeded=True)

    def pending_count(self) -> int:
        """Number of command keys currently awaiting a successful attempt."""
        return sum(1 for pending in self._pending.values() if not pending.succeeded)
