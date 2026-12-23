import logging
from datetime import timedelta
from typing import Literal

from homeassistant.components.binary_sensor import BinarySensorEntity, BinarySensorEntityDescription
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform, STATE_ON, STATE_OFF
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import slugify

from . import TibberLocalDataUpdateCoordinator, TibberLocalEntity
from .const import (
    DOMAIN,
    BINARY_SENSOR_TYPES,
    OBIS_DATA_KEY,
    NODES_KEY,
    METRICS_KEY,
    INTERNAL,
    GUARD_KEY,
)
from .tibber_client import GUARD_OK_HOLD_S, GUARD_OK_STALE_S

_LOGGER = logging.getLogger(__name__)

async def async_setup_entry(hass: HomeAssistant, config_entry: ConfigEntry, async_add_entities):
    coordinator = hass.data[DOMAIN][config_entry.entry_id]
    entities = []
    obis_values = coordinator.data.get(OBIS_DATA_KEY, {}) if coordinator.data else {}
    nodes_values = coordinator.data.get(NODES_KEY, {}) if coordinator.data else {}
    metrics_values = coordinator.data.get(METRICS_KEY, {}) if coordinator.data else {}

    for description in BINARY_SENSOR_TYPES:
        if description.tag is None:
            _LOGGER.warning(f"no tag found for binary_sensor description key: {description.key} - please create a issue on github!")
            continue

        should_add = False
        if description.tag.section == GUARD_KEY:
            # LOCAL PATCH - always available
            entities.append(TibberLocalDataReliableBinarySensor(coordinator, description))
            continue
        if description.tag.section == NODES_KEY:
            should_add = bool(nodes_values)

        elif description.tag.section == METRICS_KEY:
            should_add = bool(metrics_values)

        elif description.tag.section == INTERNAL:
            # internal tags should be always added
            should_add = True

        if should_add:
            entities.append(TibberLocalBinarySensor(coordinator, description))

    async_add_entities(entities)


class TibberLocalBinarySensor(TibberLocalEntity, BinarySensorEntity):
    def __init__(
            self,
            coordinator: TibberLocalDataUpdateCoordinator,
            description: BinarySensorEntityDescription
    ):
        """Initialize a singular value sensor."""
        super().__init__(coordinator=coordinator, description=description)

        key = self.entity_description.key.lower()
        self.entity_id = f"{Platform.BINARY_SENSOR}.{slugify(self.coordinator.config_entry.title)}_{key}".lower()

        # we use the "key" also as our internal translation-key - and EXTREMELY important we have
        self._attr_translation_key = key

        self._attr_icon = self.entity_description.icon
        self._attr_icon_off = None
        if hasattr(self.entity_description, "icon_off"):
            self._attr_icon_off = self.entity_description.icon_off

    @property
    def is_on(self) -> bool:
        if self.coordinator.data is not None:
            a_val = self.coordinator.get_sensor_value(self.entity_description.tag)
            if a_val:
                if isinstance(a_val, bool):
                    return a_val

                str_val = str(a_val).lower()
                return str_val in ["true", "on", "t", "connected"]

        return None

    @property
    def state(self) -> Literal["on", "off"] | None:
        """Return the state."""
        if (is_on := self.is_on) is None:
            return None
        return STATE_ON if is_on else STATE_OFF

    @property
    def icon(self):
        """Return the icon of the sensor."""
        if self._attr_icon_off is not None and self.state == STATE_OFF:
            return self._attr_icon_off
        else:
            return self._attr_icon


# LOCAL PATCH - OK/NOK signal for consumers like a zero-export controller.
# on  = the current values come from a recent package that passed the plausibility guard
# off = no data yet / no valid package for GUARD_OK_STALE_S / a package was discarded within GUARD_OK_HOLD_S
# While 'off', the power sensors still show the LAST VALID values (frozen) - do not regulate on them.
class TibberLocalDataReliableBinarySensor(TibberLocalBinarySensor):
    def __init__(self, coordinator: TibberLocalDataUpdateCoordinator, description: BinarySensorEntityDescription):
        super().__init__(coordinator=coordinator, description=description)
        self._last_status: tuple[bool, str] | None = None
        # with polling the packages arrive only every scan interval - do not report 'stale' in between
        self._stale_s = GUARD_OK_STALE_S
        if not getattr(coordinator, "_use_websocket_in_config", True):
            interval = getattr(coordinator, "_integration_update_interval_in_seconds", 0) or 0
            self._stale_s = max(GUARD_OK_STALE_S, 2.5 * float(interval))

    def _status(self) -> tuple[bool, str]:
        try:
            return self.coordinator.bridge.guard_status(stale_s=self._stale_s)
        except Exception as exc:
            _LOGGER.debug(f"data_reliable: could not evaluate guard status - {type(exc).__name__} {exc}")
            return False, "no_data"

    @property
    def available(self) -> bool:
        # once loaded never 'unavailable': if the integration has problems the signal must be a clear 'off' (fail-safe)
        # [this does not cover a setup that is still being retried (bridge unreachable at HA start): then this entity
        # does not exist yet - consumers must treat everything except 'on' as not reliable]
        return True

    @property
    def is_on(self) -> bool:
        return self._status()[0]

    @property
    def extra_state_attributes(self):
        return {"reason": self._status()[1], "hold_s": GUARD_OK_HOLD_S, "stale_s": self._stale_s}

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        # re-evaluate every second - also when no package arrives at all (otherwise 'stale' would never show up)
        self.async_on_remove(async_track_time_interval(self.hass, self._async_tick, timedelta(seconds=1)))

    @callback
    def _async_tick(self, _now) -> None:
        status = self._status()
        if status != self._last_status:
            self._last_status = status
            self.async_write_ha_state()
