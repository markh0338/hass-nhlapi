"""NHL team scoreboard and diagnostic sensors."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
)
from homeassistant.const import CONF_NAME, EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DEFAULT_NAME
from .coordinator import NHLConfigEntry, NHLDataUpdateCoordinator
from .entity import NHLEntity


@dataclass(frozen=True, slots=True, kw_only=True)
class NHLDiagnosticSensorDescription(SensorEntityDescription):
    """A diagnostic and its source on the coordinator."""

    value_fn: Callable[[NHLDataUpdateCoordinator], Any]
    entity_category: EntityCategory = EntityCategory.DIAGNOSTIC
    entity_registry_enabled_default: bool = False
    has_entity_name: bool = True


def _diagnostic(
    key: str,
    name: str,
    value: Callable[[NHLDataUpdateCoordinator], Any],
    *,
    timestamp: bool = False,
) -> NHLDiagnosticSensorDescription:
    return NHLDiagnosticSensorDescription(
        key=key,
        name=name,
        value_fn=value,
        device_class=SensorDeviceClass.TIMESTAMP if timestamp else None,
        entity_registry_enabled_default=not timestamp,
    )


DIAGNOSTIC_SENSORS = (
    _diagnostic(
        "goal_feed_available", "Goal Feed Available", lambda c: c.goal_feed_available
    ),
    _diagnostic("api_last_error", "API Last Error", lambda c: c.api.last_error),
    _diagnostic("api_error_count", "API Error Count", lambda c: c.api.error_count),
    _diagnostic(
        "api_timeout_count", "API Timeout Count", lambda c: c.api.timeout_count
    ),
    _diagnostic(
        "api_last_success",
        "API Last Success",
        lambda c: c.api.last_success,
        timestamp=True,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant, entry: NHLConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up a scoreboard and its diagnostics."""
    async_add_entities(
        [NHLSensor(entry)]
        + [NHLDiagnosticSensor(entry, desc) for desc in DIAGNOSTIC_SENSORS]
    )


class NHLSensor(NHLEntity, SensorEntity):
    """The tracked team's scoreboard."""

    _attr_icon = "mdi:hockey-sticks"

    def __init__(self, entry: NHLConfigEntry) -> None:
        super().__init__(entry, "state")
        self._attr_name = str(
            entry.options.get(CONF_NAME, entry.data.get(CONF_NAME)) or DEFAULT_NAME
        )

    @property
    def native_value(self) -> str | None:
        return self.coordinator.data.state if self.coordinator.data else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return self.coordinator.data.attrs if self.coordinator.data else {}

    @property
    def available(self) -> bool:
        return super().available and self.coordinator.data is not None


class NHLDiagnosticSensor(NHLEntity, SensorEntity):
    """Keep diagnostics available during outages and avoid unchanged state writes."""

    entity_description: NHLDiagnosticSensorDescription

    def __init__(
        self, entry: NHLConfigEntry, description: NHLDiagnosticSensorDescription
    ) -> None:
        super().__init__(entry, description.key)
        self.entity_description = description
        self._last_published_value: Any = None

    @property
    def native_value(self) -> Any:
        return self.entity_description.value_fn(self.coordinator)

    @property
    def available(self) -> bool:
        return True

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._last_published_value = self.native_value

    @callback
    def _handle_coordinator_update(self) -> None:
        if (value := self.native_value) != self._last_published_value:
            self._last_published_value = value
            self.async_write_ha_state()
