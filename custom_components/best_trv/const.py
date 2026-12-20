"""Constants for Best TRV."""
from __future__ import annotations

DOMAIN = "best_trv"

# Two kinds of best_trv config entries share this one integration domain:
# a "room" (a physical TRV setup - everything this integration did before
# nested schedule templates existed) and a "template" (a named, shareable
# schedule node with no TRVs of its own - see sensor.py). Absent on every
# entry created before this distinction existed, which is exactly why the
# fallback below is "room": every pre-existing installation keeps working
# unchanged, no migration needed.
CONF_ENTRY_TYPE = "entry_type"
DEFAULT_ENTRY_TYPE = "room"
ENTRY_TYPE_ROOM = "room"
ENTRY_TYPE_TEMPLATE = "template"

# Which HA platform(s) to forward each entry kind to - see __init__.py.
PLATFORMS_BY_ENTRY_TYPE = {
    ENTRY_TYPE_ROOM: ["climate"],
    ENTRY_TYPE_TEMPLATE: ["sensor"],
}

# -- config keys ------------------------------------------------------------

CONF_TRV_CLIMATE_ENTITIES = "trv_climate_entities"
CONF_TRV_MAPPING = "trv_mapping"
CONF_EXTERNAL_TEMP_NUMBER = "external_temperature_number_entity_id"
CONF_SENSOR_SELECT = "sensor_select_entity_id"
CONF_ROOM_SENSOR = "room_sensor_entity_id"
CONF_CHANGEOVER_SENSOR = "changeover_sensor_entity_id"
CONF_COOLING_ACTIVE_VALUE = "cooling_active_value"

CONF_HEAT_MIN_TEMP = "heat_min_temp"
CONF_HEAT_MAX_TEMP = "heat_max_temp"
CONF_HEAT_STEP = "heat_step"
CONF_COOL_MIN_TEMP = "cool_min_temp"
CONF_COOL_MAX_TEMP = "cool_max_temp"
CONF_COOL_STEP = "cool_step"

CONF_MIN_DELTA = "min_delta"
CONF_FORCED_REFRESH_SECONDS = "forced_refresh_seconds"
CONF_DEBOUNCE_SECONDS = "debounce_seconds"

# Optional "stand down" input: any entity whose state, when it equals
# suspend_active_value, means something else is already actively
# conditioning this room (a portable/split AC unit, or - the same idea,
# not yet wired up as its own thing - an open window/door sensor) and
# Best TRV should get out of its way rather than fight it. An empty
# suspend_sensor_entity_id ("" - not None, to keep every stored option a
# plain JSON-safe string) means the feature is simply unused, which is
# also the default for every existing installation.
CONF_SUSPEND_SENSOR = "suspend_sensor_entity_id"
CONF_SUSPEND_ACTIVE_VALUE = "suspend_active_value"

# Schedule: a per-day list of {"time": "HH:MM:SS", "temperature": float}
# slots, JSON-safe for config-entry storage. See controller.ScheduleSlot /
# get_active_schedule_slot for how it's interpreted, and DAY_KEYS there for
# the canonical day ordering/keys ("mon".."sun"). For a "template" entry, a
# day key's absence means "inherit from the parent template" rather than
# "no slots" - see controller.resolve_effective_schedule_raw.
CONF_SCHEDULE_ENABLED = "schedule_enabled"
CONF_SCHEDULE = "schedule"

# A template entry's parent, stored as another best_trv entry's entry_id
# (not an entity_id - so renaming the entity later can't silently break
# the chain). Absent means "this is a root template."
CONF_TEMPLATE_PARENT_ENTRY_ID = "template_parent_entry_id"

# A room either keeps its own schedule (default, today's behaviour,
# unchanged) or follows a template entry's live, resolved schedule.
CONF_SCHEDULE_SOURCE = "schedule_source"
DEFAULT_SCHEDULE_SOURCE = "own"
SCHEDULE_SOURCE_OWN = "own"
SCHEDULE_SOURCE_TEMPLATE = "template"
CONF_SCHEDULE_TEMPLATE_ENTRY_ID = "schedule_template_entry_id"

# The one dropdown in a room's Configure -> Schedule step. A form field only,
# never stored: submitting it is translated into the three stored keys above
# (see controller.schedule_state_from_choice and config_flow.py).
CONF_SCHEDULE_CHOICE = "schedule_choice"

# -- defaults -----------------------------------------------------------

# Matches the physical Aqara E1's own reported range (climate.thermo_*
# entities report min_temp: 5, max_temp: 30) - no reason for Best TRV to be
# more restrictive than the hardware it's driving.
DEFAULT_HEAT_MIN_TEMP = 5.0
DEFAULT_HEAT_MAX_TEMP = 24.0
DEFAULT_HEAT_STEP = 0.5
# Not a condensation safeguard - that lives at the heat pump, which decides
# the actual mix/supply water temperature. This is just a room-setpoint
# default; the mirrored math itself has no lower bound that matters here
# (see controller.compute_sensor_feed_temperature).
DEFAULT_COOL_MIN_TEMP = 15.0
DEFAULT_COOL_MAX_TEMP = 27.0
DEFAULT_COOL_STEP = 0.5

# Push threshold and safety-net refresh for external_temperature_input.
#
# The feed temperature is sent when it changes by DEFAULT_MIN_DELTA, and
# again as soon as the TRV itself reports that it lost the value (see
# FEED_ECHO_* below). The refresh is only a safety net underneath that: no
# official Aqara/Z2M documentation says whether the E1 reports a silent
# fall-back to its own probe, and a real-world report exists (Z2M discussion
# #19357) of the `sensor` select reverting from "external" to "internal"
# after several days idle. Three hours stays far below that days-scale
# failure while no longer flooding Zigbee2MQTT. Tune via the options flow.
DEFAULT_MIN_DELTA = 0.15
DEFAULT_FORCED_REFRESH_SECONDS = 10800
# What the refresh was before it became a safety net (every 90 s). Entries
# created back then still store it; the config-entry migration moves them to
# the new default (see __init__.async_migrate_entry).
LEGACY_FORCED_REFRESH_SECONDS = 90

# How the control loop notices that a TRV lost the feed temperature it was
# sent. The TRV echoes what it uses as `local_temperature` (the climate
# entity's current_temperature) and reports which `sensor` it reads.
#
# SETTLE: a TRV is a sleepy battery device, so right after a push its report
# is still the old one. Nothing is compared before this has passed, which
# also paces repeated pushes to a TRV that never takes the value.
# TOLERANCE: the TRV reports tenths; anything within this of what was sent
# counts as the same value.
FEED_ECHO_SETTLE_SECONDS = 120.0
FEED_ECHO_TOLERANCE = 0.11
DEFAULT_DEBOUNCE_SECONDS = 120
DEFAULT_COOLING_ACTIVE_VALUE = "1"
DEFAULT_SUSPEND_SENSOR = ""
DEFAULT_SUSPEND_ACTIVE_VALUE = "on"

# Assumed on-device hysteresis, used only to *estimate* hvac_action for
# display - the Aqara E1 exposes no valve position or running state.
DEFAULT_ASSUMED_DEADBAND = 0.5

# How often the control loop re-evaluates, independent of state-change events.
UPDATE_TICK_SECONDS = 30

# Fallback external_temperature_input bounds if a TRV's number entity
# doesn't (yet) expose min/max attributes.
DEFAULT_FEED_MIN = 0.0
DEFAULT_FEED_MAX = 55.0

# Resolution of the Aqara E1's external temperature input. Deliberately not
# read from the number entity's `step` attribute: Zigbee2MQTT declares no step
# for this value, so Home Assistant shows its own default of 1, and rounding
# to that threw away up to half a degree of the room-to-setpoint gap.
# Measured on a real SRTS-A01: a pushed 20.4 is reported back as 20.4
# (Zigbee2MQTT itself transmits hundredths).
AQARA_E1_FEED_STEP = 0.1

# How far a TRV's reported setpoint may sit from ours before it counts as
# changed. The TRV works in steps of 0.5, so a schedule value such as 20.3
# comes back as 20.5; that is the device rounding, not a change to correct.
SETPOINT_SYNC_TOLERANCE = 0.25

DEFAULT_SCHEDULE_ENABLED = False
# A day's slots grow one at a time via the "add another slot" toggle in the
# options flow - this is just a safety cap on the loop, not a fixed count
# shown upfront. 12 is generous for any realistic daily pattern.
MAX_SCHEDULE_SLOTS_PER_DAY = 12

# -- bundled dashboard card ---------------------------------------------

# Registered once (in __init__.async_setup) via HA's own
# add_extra_js_url/StaticPathConfig - the schedule card ships inside the
# integration itself, no separate HACS "plugin" install needed.
CARD_FILENAME = "best-trv-schedule-card.js"
CARD_URL = f"/best_trv_files/{CARD_FILENAME}"
