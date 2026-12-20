"""Unit tests for the pure control logic in controller.py.

No Home Assistant dependency needed here on purpose - this module is meant
to prove the mirrored-temperature math and the debounce/throttle behaviour
in isolation, fast and deterministically.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(
    0, str(Path(__file__).resolve().parents[1] / "custom_components" / "best_trv")
)

from datetime import datetime as dt, time as time_of_day  # noqa: E402

from controller import (  # noqa: E402
    FEED_CHANGED,
    FEED_FIRST,
    FEED_REFRESH,
    FEED_SENSOR_LOST,
    FEED_VALUE_LOST,
    ChangeoverDebouncer,
    CommandQueue,
    HvacAction,
    SCHEDULE_CHOICE_NONE,
    SCHEDULE_CHOICE_OWN,
    ScheduleSlot,
    SystemWaterMode,
    compute_sensor_feed_temperature,
    estimate_hvac_action,
    feed_in_sync,
    feed_push_reason,
    get_active_schedule_slot,
    parse_schedule_config,
    parse_time_string,
    resolve_effective_schedule_raw,
    round_to_step,
    schedule_choice_from_state,
    schedule_state_from_choice,
    upgrade_legacy_refresh_setting,
)


# -- compute_sensor_feed_temperature ----------------------------------------


def test_heat_mode_passes_real_temperature_through():
    feed = compute_sensor_feed_temperature(
        mode=SystemWaterMode.HEAT,
        setpoint=21.0,
        real_temperature=18.5,
        min_bound=0.0,
        max_bound=55.0,
    )
    assert feed == 18.5


def test_cool_mode_mirrors_room_too_warm_around_setpoint():
    # Spec's worked example: setpoint 22, real 24 -> fake 20.
    feed = compute_sensor_feed_temperature(
        mode=SystemWaterMode.COOL,
        setpoint=22.0,
        real_temperature=24.0,
        min_bound=0.0,
        max_bound=55.0,
    )
    assert feed == 20.0


def test_cool_mode_mirrors_room_too_cold_around_setpoint():
    # Spec's worked example: setpoint 22, real 21 -> fake 23.
    feed = compute_sensor_feed_temperature(
        mode=SystemWaterMode.COOL,
        setpoint=22.0,
        real_temperature=21.0,
        min_bound=0.0,
        max_bound=55.0,
    )
    assert feed == 23.0


def test_cool_mode_opens_further_the_warmer_it_gets():
    # The core argument against "just set the TRV to 30 degC": the fake
    # value should move further from setpoint, not converge on it, as the
    # room gets hotter.
    feed_at_24 = compute_sensor_feed_temperature(
        mode=SystemWaterMode.COOL, setpoint=22.0, real_temperature=24.0, min_bound=0.0, max_bound=55.0
    )
    feed_at_30 = compute_sensor_feed_temperature(
        mode=SystemWaterMode.COOL, setpoint=22.0, real_temperature=30.0, min_bound=0.0, max_bound=55.0
    )
    assert feed_at_30 < feed_at_24


def test_feed_temperature_is_clamped_to_bounds():
    feed = compute_sensor_feed_temperature(
        mode=SystemWaterMode.COOL,
        setpoint=22.0,
        real_temperature=40.0,  # would mirror to 4, below a 5 degC floor
        min_bound=5.0,
        max_bound=55.0,
    )
    assert feed == 5.0

    feed = compute_sensor_feed_temperature(
        mode=SystemWaterMode.HEAT,
        setpoint=21.0,
        real_temperature=60.0,  # above the device's accepted range
        min_bound=0.0,
        max_bound=55.0,
    )
    assert feed == 55.0


# -- round_to_step -----------------------------------------------------------


def test_round_to_step_snaps_to_whole_degree():
    assert round_to_step(20.3, step=1.0, min_bound=0.0, max_bound=55.0) == 20.0
    assert round_to_step(20.6, step=1.0, min_bound=0.0, max_bound=55.0) == 21.0


def test_round_to_step_keeps_tenths_without_float_noise():
    # The Aqara E1 keeps tenths. These exact values must come out clean:
    # a naive round(value / step) * step yields 20.400000000000002.
    for value in (20.4, 20.6, 0.3, 21.7):
        assert round_to_step(value, step=0.1, min_bound=0.0, max_bound=55.0) == value
    assert round_to_step(20.64, step=0.1, min_bound=0.0, max_bound=55.0) == 20.6


def test_round_to_step_respects_finer_steps():
    assert round_to_step(20.34, step=0.5, min_bound=0.0, max_bound=55.0) == 20.5
    assert round_to_step(20.24, step=0.5, min_bound=0.0, max_bound=55.0) == 20.0


def test_round_to_step_reclamps_after_rounding():
    # Rounding 54.8 up to the nearest whole degree would land on 55, fine,
    # but 54.6 with a step of 1 must not round past a tighter bound.
    assert round_to_step(54.6, step=1.0, min_bound=0.0, max_bound=54.5) == 54.5


def test_round_to_step_zero_step_only_clamps():
    assert round_to_step(20.3, step=0.0, min_bound=0.0, max_bound=55.0) == 20.3


# -- estimate_hvac_action ----------------------------------------------------


def test_estimate_hvac_action_heating():
    action = estimate_hvac_action(
        mode=SystemWaterMode.HEAT, feed_temperature=18.0, setpoint=21.0, assumed_deadband=0.5
    )
    assert action is HvacAction.HEATING


def test_estimate_hvac_action_cooling_maps_low_feed_to_cooling():
    # In cool mode, a low feed value still means "the device thinks it's
    # cold and opens" - but the room-level meaning is cooling.
    action = estimate_hvac_action(
        mode=SystemWaterMode.COOL, feed_temperature=20.0, setpoint=22.0, assumed_deadband=0.5
    )
    assert action is HvacAction.COOLING


def test_estimate_hvac_action_idle_when_feed_above_setpoint():
    action = estimate_hvac_action(
        mode=SystemWaterMode.HEAT, feed_temperature=23.0, setpoint=21.0, assumed_deadband=0.5
    )
    assert action is HvacAction.IDLE


def test_estimate_hvac_action_idle_inside_deadband():
    action = estimate_hvac_action(
        mode=SystemWaterMode.HEAT, feed_temperature=21.2, setpoint=21.0, assumed_deadband=0.5
    )
    assert action is HvacAction.IDLE


# -- ChangeoverDebouncer ------------------------------------------------------


def test_changeover_debouncer_ignores_brief_flap():
    debouncer = ChangeoverDebouncer(debounce_seconds=60)
    assert debouncer.confirmed_mode is SystemWaterMode.HEAT

    # Sensor blips to "cooling" for a moment, then back - never held long
    # enough to confirm.
    assert debouncer.update(SystemWaterMode.COOL, now=0) is SystemWaterMode.HEAT
    assert debouncer.update(SystemWaterMode.HEAT, now=10) is SystemWaterMode.HEAT
    assert debouncer.confirmed_mode is SystemWaterMode.HEAT


def test_changeover_debouncer_confirms_after_holding():
    debouncer = ChangeoverDebouncer(debounce_seconds=60)
    assert debouncer.update(SystemWaterMode.COOL, now=0) is SystemWaterMode.HEAT
    assert debouncer.update(SystemWaterMode.COOL, now=30) is SystemWaterMode.HEAT
    assert debouncer.update(SystemWaterMode.COOL, now=61) is SystemWaterMode.COOL
    assert debouncer.confirmed_mode is SystemWaterMode.COOL


def test_changeover_debouncer_restarts_timer_on_a_different_pending_value():
    debouncer = ChangeoverDebouncer(debounce_seconds=60)
    debouncer.update(SystemWaterMode.COOL, now=0)
    # Flaps back to heat before confirming cool - pending timer must reset,
    # not silently keep counting toward the original "cool" candidacy.
    debouncer.update(SystemWaterMode.HEAT, now=10)
    assert debouncer.update(SystemWaterMode.COOL, now=40) is SystemWaterMode.HEAT
    # Not yet 60s since the pending timer restarted at now=40.
    assert debouncer.update(SystemWaterMode.COOL, now=71) is SystemWaterMode.HEAT
    assert debouncer.update(SystemWaterMode.COOL, now=101) is SystemWaterMode.COOL


# -- feed_push_reason / feed_in_sync -----------------------------------------
# A TRV is written to when the value changed, or when it reports that it lost
# the value; a long refresh is only the safety net underneath. Defaults here:
# 3 h refresh, 120 s for the TRV to answer, tenths tolerance.

_FEED = dict(
    min_delta=0.15,
    forced_refresh_seconds=10800,
    settle_seconds=120,
    tolerance=0.11,
)


def _reason(*, last_sent=20.0, new_value=20.0, last_sent_at=0, now=0, temp="same", external=True):
    reported = last_sent if temp == "same" else temp
    return feed_push_reason(
        last_sent=last_sent,
        new_value=new_value,
        last_sent_at=last_sent_at,
        reported_temperature=reported,
        reported_sensor_external=external,
        now=now,
        **_FEED,
    )


def test_feed_first_value_is_always_sent():
    assert _reason(last_sent=None, last_sent_at=None) == FEED_FIRST


def test_feed_small_change_is_not_sent():
    assert _reason(new_value=20.05, now=10) is None


def test_feed_change_past_min_delta_is_sent():
    assert _reason(new_value=20.2, now=10) == FEED_CHANGED


def test_feed_unchanged_value_is_not_sent_every_90_seconds_any_more():
    # The old behaviour repeated it every 90 s; nothing at all until it is lost
    # or the safety net is due.
    for now in (90, 180, 600, 3600, 10799):
        assert _reason(now=now) is None


def test_feed_safety_net_refresh_after_three_hours():
    assert _reason(now=10800) == FEED_REFRESH
    assert _reason(now=10799) is None


def test_feed_safety_net_uses_the_configured_interval():
    reason = feed_push_reason(
        last_sent=20.0,
        new_value=20.0,
        last_sent_at=0,
        reported_temperature=20.0,
        reported_sensor_external=True,
        now=3600,
        **{**_FEED, "forced_refresh_seconds": 3600},
    )
    assert reason == FEED_REFRESH


def test_feed_resent_when_trv_reports_its_own_sensor():
    assert _reason(now=130, external=False) == FEED_SENSOR_LOST


def test_feed_resent_when_trv_reports_another_temperature():
    # Fell back to its own probe without saying so: the temperature it
    # reports is no longer what was sent.
    assert _reason(now=130, temp=19.2) == FEED_VALUE_LOST


def test_feed_reported_difference_within_rounding_is_not_a_loss():
    assert _reason(now=130, temp=20.1) is None
    assert _reason(now=130, temp=19.9) is None
    assert _reason(now=130, temp=20.12) == FEED_VALUE_LOST


def test_feed_loss_is_not_believed_before_the_trv_had_time_to_answer():
    # Right after a send the TRV still reports the old value.
    assert _reason(now=119, temp=19.2) is None
    assert _reason(now=119, external=False) is None
    assert _reason(now=120, temp=19.2) == FEED_VALUE_LOST


def test_feed_unknown_report_is_never_a_loss():
    assert _reason(now=130, temp=None, external=None) is None


def test_feed_change_wins_over_loss():
    assert _reason(now=130, new_value=21.0, temp=19.2, external=False) == FEED_CHANGED


def test_feed_loss_wins_over_refresh():
    assert _reason(now=20000, temp=19.2) == FEED_VALUE_LOST


def test_feed_in_sync_only_when_trv_reports_the_value_sent():
    ok = dict(last_sent=20.0, tolerance=0.11)
    assert feed_in_sync(reported_temperature=20.0, reported_sensor_external=True, **ok)
    assert feed_in_sync(reported_temperature=20.1, reported_sensor_external=None, **ok)
    assert not feed_in_sync(reported_temperature=19.5, reported_sensor_external=True, **ok)
    assert not feed_in_sync(reported_temperature=20.0, reported_sensor_external=False, **ok)
    assert not feed_in_sync(reported_temperature=None, reported_sensor_external=True, **ok)
    assert not feed_in_sync(
        last_sent=None, reported_temperature=20.0, reported_sensor_external=True, tolerance=0.11
    )


# -- upgrade_legacy_refresh_setting -------------------------------------------


def test_legacy_refresh_default_moves_to_the_new_default():
    upgraded = upgrade_legacy_refresh_setting(
        {"forced_refresh_seconds": 90, "min_delta": 0.15},
        key="forced_refresh_seconds",
        legacy=90,
        current=10800,
    )
    assert upgraded == {"forced_refresh_seconds": 10800, "min_delta": 0.15}


def test_deliberate_refresh_choice_is_kept():
    settings = {"forced_refresh_seconds": 600}
    assert (
        upgrade_legacy_refresh_setting(
            settings, key="forced_refresh_seconds", legacy=90, current=10800
        )
        == settings
    )


def test_settings_without_the_key_are_left_alone_and_not_mutated():
    settings = {"entry_type": "template"}
    upgraded = upgrade_legacy_refresh_setting(
        settings, key="forced_refresh_seconds", legacy=90, current=10800
    )
    assert upgraded == settings and upgraded is not settings


# -- get_active_schedule_slot -------------------------------------------------
# 2026-09-14 is a Monday; 09-15 Tuesday; 09-17 Thursday - used throughout so
# the day-of-week arithmetic is exercised against real calendar dates.


def test_schedule_empty_returns_none():
    assert get_active_schedule_slot({}, dt(2026, 9, 14, 8, 0)) is None
    assert get_active_schedule_slot({"mon": []}, dt(2026, 9, 14, 8, 0)) is None


def test_schedule_uses_last_slot_at_or_before_now():
    schedule = {
        "mon": [ScheduleSlot(time_of_day(7, 0), 21.0), ScheduleSlot(time_of_day(22, 0), 15.0)]
    }
    assert get_active_schedule_slot(schedule, dt(2026, 9, 14, 12, 0)) == (
        "mon",
        ScheduleSlot(time_of_day(7, 0), 21.0),
    )


def test_schedule_switches_at_the_later_slots_own_time():
    schedule = {
        "mon": [ScheduleSlot(time_of_day(7, 0), 21.0), ScheduleSlot(time_of_day(22, 0), 15.0)]
    }
    assert get_active_schedule_slot(schedule, dt(2026, 9, 14, 22, 0)) == (
        "mon",
        ScheduleSlot(time_of_day(22, 0), 15.0),
    )


def test_schedule_carries_over_from_previous_day_before_first_slot():
    schedule = {
        "mon": [ScheduleSlot(time_of_day(22, 0), 15.0)],
        "tue": [ScheduleSlot(time_of_day(7, 0), 21.0)],
    }
    # Tuesday 03:00 - before Tuesday's own first slot, must carry Monday's.
    assert get_active_schedule_slot(schedule, dt(2026, 9, 15, 3, 0)) == (
        "mon",
        ScheduleSlot(time_of_day(22, 0), 15.0),
    )


def test_schedule_carries_over_multiple_unconfigured_days():
    schedule = {"mon": [ScheduleSlot(time_of_day(7, 0), 21.0)]}
    # Thursday - only Monday has slots; still holds Monday's value.
    assert get_active_schedule_slot(schedule, dt(2026, 9, 17, 12, 0)) == (
        "mon",
        ScheduleSlot(time_of_day(7, 0), 21.0),
    )


def test_schedule_single_day_before_its_own_first_slot_wraps_full_week():
    schedule = {"mon": [ScheduleSlot(time_of_day(7, 0), 21.0)]}
    # Monday 03:00 - before Monday's own slot; the only source is Monday
    # itself, so the lookback must wrap a full week to still find it.
    assert get_active_schedule_slot(schedule, dt(2026, 9, 14, 3, 0)) == (
        "mon",
        ScheduleSlot(time_of_day(7, 0), 21.0),
    )


def test_schedule_sorts_unsorted_slots():
    schedule = {
        "mon": [ScheduleSlot(time_of_day(22, 0), 15.0), ScheduleSlot(time_of_day(7, 0), 21.0)]
    }
    assert get_active_schedule_slot(schedule, dt(2026, 9, 14, 8, 0)) == (
        "mon",
        ScheduleSlot(time_of_day(7, 0), 21.0),
    )


# -- parse_time_string / parse_schedule_config --------------------------------


def test_parse_time_string_accepts_hh_mm():
    assert parse_time_string("07:30") == time_of_day(7, 30, 0)


def test_parse_time_string_accepts_hh_mm_ss():
    assert parse_time_string("07:30:15") == time_of_day(7, 30, 15)


def test_parse_schedule_config_round_trips_from_json_safe_form():
    raw = {"mon": [{"time": "07:00:00", "temperature": 21.0}], "tue": []}
    parsed = parse_schedule_config(raw)
    assert parsed == {
        "mon": [ScheduleSlot(time_of_day(7, 0, 0), 21.0)],
        "tue": [],
    }


# -- resolve_effective_schedule_raw -------------------------------------------

_MON_SLOT = [{"time": "07:00:00", "temperature": 21.0}]
_TUE_SLOT = [{"time": "07:00:00", "temperature": 20.0}]


def test_resolve_schedule_own_day_wins_over_parent():
    own = {"mon": _MON_SLOT}
    parent = {"mon": _TUE_SLOT}
    assert resolve_effective_schedule_raw([own, parent]) == {"mon": _MON_SLOT}


def test_resolve_schedule_absent_day_falls_through_to_parent():
    # The worked example agreed with the user: "Werkdag" (child) says
    # nothing about tuesday, so "Standaard" (parent)'s tuesday wins.
    child = {"mon": _MON_SLOT}
    parent = {"mon": _TUE_SLOT, "tue": _TUE_SLOT}
    assert resolve_effective_schedule_raw([child, parent]) == {
        "mon": _MON_SLOT,
        "tue": _TUE_SLOT,
    }


def test_resolve_schedule_explicit_empty_day_wins_over_parents_non_empty_day():
    # A day key *present* (even as []) means "this node overrides to no
    # slots" - it wins even though the parent does have slots for that day.
    child = {"sun": []}
    parent = {"sun": _MON_SLOT}
    assert resolve_effective_schedule_raw([child, parent]) == {"sun": []}


def test_resolve_schedule_day_absent_everywhere_is_absent_from_result():
    assert resolve_effective_schedule_raw([{"mon": _MON_SLOT}, {}]) == {"mon": _MON_SLOT}
    assert "tue" not in resolve_effective_schedule_raw([{"mon": _MON_SLOT}, {}])


def test_resolve_schedule_walks_a_three_level_chain():
    grandchild = {}
    child = {}
    root = {"mon": _MON_SLOT}
    assert resolve_effective_schedule_raw([grandchild, child, root]) == {"mon": _MON_SLOT}


def test_resolve_schedule_empty_chain_is_no_schedule():
    assert resolve_effective_schedule_raw([]) == {}


# -- CommandQueue -------------------------------------------------------------


def test_command_queue_first_attempt_always_allowed():
    queue = CommandQueue()
    assert queue.should_attempt("k", 21.0, now=0)


def test_command_queue_blocks_retry_before_backoff_elapses():
    queue = CommandQueue()
    assert queue.should_attempt("k", 21.0, now=0)
    queue.mark_attempted("k", now=0)  # failed -> backoff to the first step (30s)
    assert not queue.should_attempt("k", 21.0, now=10)
    assert queue.should_attempt("k", 21.0, now=31)


def test_command_queue_backoff_increases_with_repeated_failures():
    queue = CommandQueue(backoff_seconds=(30.0, 60.0))
    queue.should_attempt("k", 21.0, now=0)
    queue.mark_attempted("k", now=0)  # -> next retry at 30
    assert queue.should_attempt("k", 21.0, now=31)
    queue.mark_attempted("k", now=31)  # -> next retry at 31+60=91
    assert not queue.should_attempt("k", 21.0, now=90)
    assert queue.should_attempt("k", 21.0, now=91)


def test_command_queue_backoff_caps_at_the_last_configured_step():
    queue = CommandQueue(backoff_seconds=(30.0, 60.0))
    queue.should_attempt("k", 21.0, now=0)
    for i in range(5):  # far more failures than backoff steps configured
        queue.mark_attempted("k", now=i * 1000)
    # Last attempt was at now=4000; backoff stays at the final 60s step,
    # never grows unbounded or raises an index error past the tuple's end.
    assert not queue.should_attempt("k", 21.0, now=4001)
    assert queue.should_attempt("k", 21.0, now=4061)


def test_command_queue_new_value_resets_and_allows_immediate_attempt():
    queue = CommandQueue()
    queue.should_attempt("k", 21.0, now=0)
    queue.mark_attempted("k", now=0)
    assert not queue.should_attempt("k", 21.0, now=5)
    # A genuinely different desired value is never held back by the old
    # value's backoff - e.g. the room temperature moved, a new feed value
    # is worth trying right away even while the previous one is retrying.
    assert queue.should_attempt("k", 22.0, now=5)


def test_command_queue_success_is_remembered_so_a_repeat_sends_nothing():
    queue = CommandQueue()
    queue.should_attempt("k", 21.0, now=0)
    queue.mark_attempted("k", now=0)
    assert queue.pending_count() == 1
    queue.mark_succeeded("k")
    assert queue.pending_count() == 0  # nothing is waiting any more
    # The same value on every later tick (the control loop runs every 30s)
    # must not go out again - this was the bug: the success was forgotten, so
    # each tick looked like a brand-new command.
    for tick in range(1, 40):
        assert not queue.should_attempt("k", 21.0, now=tick * 30)


def test_command_queue_new_value_after_success_is_sent_immediately():
    queue = CommandQueue()
    queue.should_attempt("k", 21.0, now=0)
    queue.mark_attempted("k", now=0)
    queue.mark_succeeded("k")
    assert queue.should_attempt("k", 22.0, now=1)
    # ... and going back to the earlier value is a change too.
    queue.mark_attempted("k", now=1)
    queue.mark_succeeded("k")
    assert queue.should_attempt("k", 21.0, now=2)


def test_command_queue_failed_then_succeeded_stops_repeating():
    queue = CommandQueue()
    queue.should_attempt("k", 21.0, now=0)
    queue.mark_attempted("k", now=0)  # fails
    assert not queue.should_attempt("k", 21.0, now=10)
    assert queue.should_attempt("k", 21.0, now=31)  # backoff over: retry
    queue.mark_attempted("k", now=31)
    queue.mark_succeeded("k")  # the retry went through
    assert not queue.should_attempt("k", 21.0, now=62)
    assert queue.pending_count() == 0


def test_command_queue_force_repeats_an_applied_value_without_pacing():
    # The feed temperature's periodic refresh: same value, wanted anyway.
    queue = CommandQueue()
    queue.should_attempt("k", 21.0, now=0)
    queue.mark_attempted("k", now=0)
    queue.mark_succeeded("k")
    assert queue.should_attempt("k", 21.0, now=1, force=True)
    queue.mark_attempted("k", now=1)
    queue.mark_succeeded("k")
    assert queue.should_attempt("k", 21.0, now=2, force=True)


def test_command_queue_forced_repeat_that_fails_is_paced_like_any_failure():
    queue = CommandQueue()
    queue.should_attempt("k", 21.0, now=0)
    queue.mark_attempted("k", now=0)
    queue.mark_succeeded("k")
    assert queue.should_attempt("k", 21.0, now=100, force=True)
    queue.mark_attempted("k", now=100)  # this one fails
    assert not queue.should_attempt("k", 21.0, now=110, force=True)
    assert queue.should_attempt("k", 21.0, now=131, force=True)


def test_command_queue_drift_resends_but_is_paced_by_the_backoff():
    queue = CommandQueue(backoff_seconds=(30.0, 60.0, 120.0))
    queue.should_attempt("k", 21.0, now=0)
    queue.mark_attempted("k", now=0)
    queue.mark_succeeded("k")
    # The device reports another value (changed on the TRV itself).
    assert not queue.should_attempt("k", 21.0, now=10, drifted=True)  # too soon
    assert queue.should_attempt("k", 21.0, now=30, drifted=True)
    queue.mark_attempted("k", now=30)
    queue.mark_succeeded("k")
    # It still disagrees: the next try waits longer, then longer again.
    assert not queue.should_attempt("k", 21.0, now=89, drifted=True)
    assert queue.should_attempt("k", 21.0, now=90, drifted=True)
    queue.mark_attempted("k", now=90)
    queue.mark_succeeded("k")
    assert not queue.should_attempt("k", 21.0, now=209, drifted=True)
    assert queue.should_attempt("k", 21.0, now=210, drifted=True)


def test_command_queue_pacing_starts_over_once_the_device_agrees_again():
    queue = CommandQueue(backoff_seconds=(30.0, 60.0, 120.0))
    queue.should_attempt("k", 21.0, now=0)
    queue.mark_attempted("k", now=0)
    queue.mark_succeeded("k")
    for t in (30, 90):  # two drift re-sends grow the backoff to 120s
        assert queue.should_attempt("k", 21.0, now=t, drifted=True)
        queue.mark_attempted("k", now=t)
        queue.mark_succeeded("k")
    # The device now agrees.
    assert not queue.should_attempt("k", 21.0, now=300, drifted=False)
    # Much later it drifts again: paced from the first step, not the last.
    assert queue.should_attempt("k", 21.0, now=10_000, drifted=True)
    queue.mark_attempted("k", now=10_000)
    queue.mark_succeeded("k")
    assert not queue.should_attempt("k", 21.0, now=10_029, drifted=True)
    assert queue.should_attempt("k", 21.0, now=10_030, drifted=True)


def test_command_queue_mark_applied_records_a_value_the_device_already_holds():
    queue = CommandQueue()
    queue.mark_applied("k", 21.0)
    assert not queue.should_attempt("k", 21.0, now=0)
    assert queue.pending_count() == 0
    # A different wish is still sent right away.
    assert queue.should_attempt("k", 22.0, now=1)


def test_command_queue_mark_applied_settles_a_command_that_was_failing():
    # e.g. "set heat" on a TRV that is already in heat never gets an answer.
    queue = CommandQueue()
    queue.should_attempt("k", True, now=0)
    queue.mark_attempted("k", now=0)
    queue.mark_attempted("k", now=31)
    assert queue.pending_count() == 1
    queue.mark_applied("k", True)
    assert queue.pending_count() == 0
    assert not queue.should_attempt("k", True, now=400)


def test_command_queue_tracks_multiple_keys_independently():
    queue = CommandQueue()
    assert queue.should_attempt("a", 1, now=0)
    assert queue.should_attempt("b", 2, now=0)
    queue.mark_attempted("a", now=0)
    assert queue.pending_count() == 2
    assert not queue.should_attempt("a", 1, now=1)
    assert queue.should_attempt("b", 2, now=1)  # "b" never failed - still fresh


# -- schedule_choice_from_state / schedule_state_from_choice ----------------

KNOWN = {"werkdag", "weekend"}


def _choice(*, enabled, follows_shared, shared_id=None, has_own=False):
    return schedule_choice_from_state(
        enabled=enabled,
        follows_shared=follows_shared,
        shared_entry_id=shared_id,
        known_shared_entry_ids=KNOWN,
        has_own_schedule=has_own,
    )


def test_choice_off_reads_as_none_whatever_the_source_says():
    for follows_shared, shared_id in ((False, None), (True, "werkdag"), (True, None)):
        for has_own in (False, True):
            assert (
                _choice(
                    enabled=False,
                    follows_shared=follows_shared,
                    shared_id=shared_id,
                    has_own=has_own,
                )
                == SCHEDULE_CHOICE_NONE
            )


def test_choice_enabled_own_with_a_stored_schedule_reads_as_own():
    assert _choice(enabled=True, follows_shared=False, has_own=True) == SCHEDULE_CHOICE_OWN


def test_choice_enabled_own_with_nothing_stored_reads_as_none():
    # A room on its own source with no schedule of its own runs nothing, and
    # there is no "own" entry to offer for it - so the dropdown says "none".
    assert _choice(enabled=True, follows_shared=False, has_own=False) == SCHEDULE_CHOICE_NONE


def test_choice_enabled_following_known_schedule_reads_as_its_entry_id():
    for has_own in (False, True):
        assert (
            _choice(enabled=True, follows_shared=True, shared_id="werkdag", has_own=has_own)
            == "werkdag"
        )


def test_choice_following_a_missing_or_unpicked_schedule_reads_as_none():
    # Deleted target, and the "source says shared but nothing was picked"
    # case: the control loop treats both as "no schedule", so the dropdown
    # must not pretend otherwise.
    for shared_id in ("gone", None, ""):
        assert (
            _choice(enabled=True, follows_shared=True, shared_id=shared_id, has_own=True)
            == SCHEDULE_CHOICE_NONE
        )


def test_state_from_choice_covers_none_own_and_a_shared_schedule():
    assert schedule_state_from_choice(SCHEDULE_CHOICE_NONE) == (False, None)
    assert schedule_state_from_choice(SCHEDULE_CHOICE_OWN) == (True, None)
    assert schedule_state_from_choice("werkdag") == (True, "werkdag")


def test_choice_round_trips_through_state():
    for choice in (SCHEDULE_CHOICE_NONE, SCHEDULE_CHOICE_OWN, "werkdag", "weekend"):
        enabled, shared_id = schedule_state_from_choice(choice)
        assert (
            _choice(
                enabled=enabled,
                follows_shared=shared_id is not None,
                shared_id=shared_id,
                has_own=True,
            )
            == choice
        )
