"""Adapter for an Aqara E1 (SRTS-A01) exposed through Zigbee2MQTT.

Strategy 1 from the project spec: never touch valve position ourselves.
Let the Aqara's own heat-only firmware controller do the work, and steer it
by writing to the two auxiliary entities Zigbee2MQTT creates for this
device's `sensor` and `external_temperature_input` exposes:

    select.<device>_sensor                      -> must be "external"
    number.<device>_external_temperature_input  -> the value we mirror

`system_mode` (this device only has `off`/`heat`, no `cool`) is controlled
through the device's own climate entity via the standard
`climate.set_hvac_mode` service - EBT's virtual `cool` mode still leaves the
physical TRV in `heat`, just fed a mirrored temperature.

Confirmed against the Zigbee2MQTT device page for SRTS-A01:
external_temperature_input accepts 0-55 degC.

No official documentation gives an exact timeout for the on-device
fallback to the internal sensor, but it is a confirmed real-world failure
mode: at least one user reported (Z2M discussion #19357/blueprint thread)
their unit silently reverted `sensor` from `external` to `internal` after
several days with no interaction. Whether the E1 reports such a revert by
itself is not proven, so the control loop watches the TRV's own report
(`reported_sensor_external`, `reported_feed_temperature`) and sends again
as soon as that disagrees with what was sent, and keeps a slow safety-net
refresh underneath (climate.py). `async_push_feed_temperature` therefore
writes the `sensor` select only when the TRV does not report `external`
already (or when asked to re-assert it), not on every push. Separately,
writes to external_temperature_input are known to intermittently fail with
a "Value not found" zigbee-herdsman-converters error until the device is
re-paired (Z2M issue #21397).

None of the three command methods below ever raise: each swallows and
logs its own `HomeAssistantError` and reports success/failure back as a
bool instead, so `climate.py`'s `CommandQueue` can decide when it's worth
retrying a failed command rather than the caller crashing or silently
never trying again.
"""
from __future__ import annotations

import logging

from homeassistant.components.climate.const import HVACMode
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from ..const import AQARA_E1_FEED_STEP, DEFAULT_FEED_MAX, DEFAULT_FEED_MIN

_LOGGER = logging.getLogger(__name__)

_EXTERNAL_SENSOR_OPTION = "external"


class AqaraE1Z2MAdapter:
    """See module docstring."""

    def __init__(
        self,
        hass: HomeAssistant,
        *,
        climate_entity_id: str,
        external_temperature_number_entity_id: str,
        sensor_select_entity_id: str,
    ) -> None:
        self._hass = hass
        self.climate_entity_id = climate_entity_id
        self._number_entity_id = external_temperature_number_entity_id
        self._select_entity_id = sensor_select_entity_id

    @property
    def available(self) -> bool:
        # The physical TRV's own climate entity reflects real Zigbee
        # reachability - "unknown" there is as much a red flag as
        # "unavailable".
        climate_state = self._hass.states.get(self.climate_entity_id)
        if climate_state is None or climate_state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return False

        # The number/select entities are write targets WE command - a
        # fresh one reads "unknown" until we've ever pushed a value to it.
        # Treating that as "unavailable" would refuse to ever write the
        # first value, since the only way it stops being unknown is us
        # writing to it: a self-perpetuating deadlock confirmed on the real
        # installation. Only a missing entity or an explicit "unavailable"
        # (the underlying device is actually unreachable) blocks us here.
        for entity_id in (self._number_entity_id, self._select_entity_id):
            state = self._hass.states.get(entity_id)
            if state is None or state.state == STATE_UNAVAILABLE:
                return False
        return True

    @property
    def feed_temperature_bounds(self) -> tuple[float, float]:
        state = self._hass.states.get(self._number_entity_id)
        if state is None:
            return (DEFAULT_FEED_MIN, DEFAULT_FEED_MAX)
        attrs = state.attributes
        try:
            return (
                float(attrs.get("min", DEFAULT_FEED_MIN)),
                float(attrs.get("max", DEFAULT_FEED_MAX)),
            )
        except (TypeError, ValueError):
            return (DEFAULT_FEED_MIN, DEFAULT_FEED_MAX)

    @property
    def feed_temperature_step(self) -> float:
        # A hardware property, not the entity's `step` attribute - see
        # AQARA_E1_FEED_STEP for why that attribute is misleading here.
        return AQARA_E1_FEED_STEP

    @property
    def reported_setpoint(self) -> float | None:
        state = self._hass.states.get(self.climate_entity_id)
        if state is None:
            return None
        try:
            return float(state.attributes.get("temperature"))
        except (TypeError, ValueError):
            return None

    @property
    def reported_enabled(self) -> bool | None:
        state = self._hass.states.get(self.climate_entity_id)
        if state is None:
            return None
        if state.state == HVACMode.HEAT:
            return True
        if state.state == HVACMode.OFF:
            return False
        return None

    @property
    def reported_feed_temperature(self) -> float | None:
        # The TRV's own `local_temperature`, which Zigbee2MQTT exposes as the
        # climate entity's current temperature. With `sensor: external` it is
        # the value we fed it, echoed back in tenths.
        state = self._hass.states.get(self.climate_entity_id)
        if state is None:
            return None
        try:
            return float(state.attributes.get("current_temperature"))
        except (TypeError, ValueError):
            return None

    @property
    def reported_sensor_external(self) -> bool | None:
        state = self._hass.states.get(self._select_entity_id)
        if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return None
        return state.state == _EXTERNAL_SENSOR_OPTION

    async def async_ensure_external_sensor_selected(self, *, force: bool = False) -> None:
        """Make sure the TRV is reading `sensor: external`, not its own probe.

        Writes only when the select does not already say `external`, unless
        `force` (the select may show a stale `external` on a TRV that fell
        back without saying so).
        """
        state = self._hass.states.get(self._select_entity_id)
        if not force and state is not None and state.state == _EXTERNAL_SENSOR_OPTION:
            return
        try:
            await self._hass.services.async_call(
                "select",
                "select_option",
                {"entity_id": self._select_entity_id, "option": _EXTERNAL_SENSOR_OPTION},
                blocking=True,
            )
        except HomeAssistantError as err:
            _LOGGER.warning(
                "Failed to (re)select 'external' sensor on %s via %s: %s",
                self.climate_entity_id,
                self._select_entity_id,
                err,
            )

    async def async_set_enabled(self, enabled: bool) -> bool:
        try:
            await self._hass.services.async_call(
                "climate",
                "set_hvac_mode",
                {
                    "entity_id": self.climate_entity_id,
                    "hvac_mode": HVACMode.HEAT if enabled else HVACMode.OFF,
                },
                blocking=True,
            )
        except HomeAssistantError as err:
            _LOGGER.warning(
                "Failed to set %s enabled=%s: %s", self.climate_entity_id, enabled, err
            )
            return False
        return True

    async def async_set_setpoint(self, setpoint: float) -> bool:
        # Clamp to what the physical device itself accepts - its own
        # min/max may be wider than Best TRV's configured heat/cool range
        # (e.g. climate.trv reports 5-30 degC), but
        # should never be narrower than what we'd try to push.
        state = self._hass.states.get(self.climate_entity_id)
        if state is not None:
            device_min = state.attributes.get("min_temp")
            device_max = state.attributes.get("max_temp")
            if device_min is not None:
                setpoint = max(setpoint, float(device_min))
            if device_max is not None:
                setpoint = min(setpoint, float(device_max))

        try:
            await self._hass.services.async_call(
                "climate",
                "set_temperature",
                {"entity_id": self.climate_entity_id, "temperature": setpoint},
                blocking=True,
            )
        except HomeAssistantError as err:
            _LOGGER.warning(
                "Failed to sync setpoint %.1f to %s: %s", setpoint, self.climate_entity_id, err
            )
            return False
        return True

    async def async_push_feed_temperature(
        self, temperature: float, *, reassert_sensor: bool = False
    ) -> bool:
        # Only touches the select when the TRV does not already report
        # `external` (or on request): one number write per push, not two.
        await self.async_ensure_external_sensor_selected(force=reassert_sensor)

        # climate.py already rounds to feed_temperature_step before deciding
        # whether to push at all; this round() is just float-artifact
        # cleanup (e.g. 20.700000000000003), not step enforcement.
        value = round(temperature, 3)

        try:
            await self._hass.services.async_call(
                "number",
                "set_value",
                {"entity_id": self._number_entity_id, "value": value},
                blocking=True,
            )
        except HomeAssistantError as err:
            # Known intermittent zigbee-herdsman-converters failure on this
            # device ("Value not found") until it is re-paired.
            _LOGGER.warning(
                "Failed to push feed temperature %s to %s via %s: %s",
                value,
                self.climate_entity_id,
                self._number_entity_id,
                err,
            )
            return False

        _LOGGER.debug(
            "Pushed feed temperature %s to %s via %s",
            value,
            self.climate_entity_id,
            self._number_entity_id,
        )
        return True
