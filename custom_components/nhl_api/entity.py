"""Shared identity and device metadata for a team's entities."""

from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, VERSION
from .coordinator import NHLConfigEntry, NHLDataUpdateCoordinator


class NHLEntity(CoordinatorEntity[NHLDataUpdateCoordinator]):
    """An entity belonging to one configured team."""

    def __init__(self, entry: NHLConfigEntry, key: str) -> None:
        super().__init__(entry.runtime_data)
        team = self.coordinator.team_abbrev
        self._attr_unique_id = f"{DOMAIN}_{entry.entry_id}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, team)},
            name=f"NHL {team}",
            manufacturer="NHL",
            model="Team Sensor",
            sw_version=VERSION,
            entry_type=DeviceEntryType.SERVICE,
        )
