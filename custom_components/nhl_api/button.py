"""Diagnostic button entities for NHL API."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import NHLConfigEntry
from .entity import NHLEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: NHLConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up NHL API buttons from a config entry."""
    async_add_entities([NHLRefreshButton(entry, "refresh")])


class NHLRefreshButton(NHLEntity, ButtonEntity):
    """Manual refresh button for the NHL API integration."""

    _attr_has_entity_name = True
    _attr_name = "Refresh"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def available(self) -> bool:
        """Keep the manual recovery button available during API failures."""
        return True

    async def async_press(self) -> None:
        """Trigger an on-demand refresh."""
        await self.coordinator.async_manual_refresh()
