"""Appliance fault history polling and fault metadata lookup."""

import logging
from datetime import timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import ApiError, ApplianceFault, RateLimited, SubZeroClient
from .auth import InvalidAuth
from .const import DOMAIN, FAULT_METADATA_APPLIES_TO_BY_SERIES
from .controls import appliance_type
from .coordinator import SubZeroCoordinator

_LOGGER = logging.getLogger(__name__)


class SubZeroFaultsCoordinator(DataUpdateCoordinator[list[ApplianceFault]]):
    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: SubZeroClient,
        appliance: SubZeroCoordinator,
        metadata: dict[tuple[str, str], dict | None],
    ):
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} {appliance.device['name']} faults",
            update_interval=timedelta(minutes=30),
        )
        self.client = client
        self.appliance = appliance
        self._metadata = metadata
        self._service_required: bool | None = None
        self._changed = False
        self._refresh_on_change = Debouncer(
            hass, _LOGGER, cooldown=2, immediate=False, function=self._async_refresh_if_polling
        )
        entry.async_on_unload(self._refresh_on_change.async_shutdown)
        entry.async_on_unload(appliance.async_add_event_listener(self._handle_event))
        entry.async_on_unload(appliance.async_add_listener(self._handle_state))

    @callback
    def _handle_event(self, event: dict) -> None:
        if event["code"] in {105, 217, 305, 400}:
            self._schedule_fault_refresh()

    @callback
    def _handle_state(self) -> None:
        required = self.appliance.data.get("service_required")
        if isinstance(required, bool):
            if self._service_required is not None and self._service_required != required:
                self._schedule_fault_refresh()
            self._service_required = required

    @callback
    def _schedule_fault_refresh(self) -> None:
        self._changed = True
        self._refresh_on_change.async_schedule_call()

    async def _async_refresh_if_polling(self) -> None:
        # The debouncer drops a call that comes due while this one runs, so a change
        # seen during a read is picked up here with another read.
        while self._changed and not self.appliance.entry.pref_disable_polling:
            self._changed = False
            await self.async_refresh()

    def series_name(self) -> str | None:
        parts = appliance_type(self.appliance.data)
        if parts is None:
            return None
        return FAULT_METADATA_APPLIES_TO_BY_SERIES.get(parts[1])

    def metadata(self, code: str | None) -> dict | None:
        series = self.series_name()
        if not code or not series:
            return None
        return self._metadata.get((code, series))

    async def _async_update_data(self) -> list[ApplianceFault]:
        try:
            faults = await self.client.appliance_faults(self.appliance.device_id)
        except InvalidAuth as error:
            raise ConfigEntryAuthFailed(str(error)) from error
        except RateLimited as error:
            raise UpdateFailed(str(error), retry_after=error.retry_after) from error
        except ApiError as error:
            raise UpdateFailed(str(error)) from error
        series = self.series_name()
        if series is not None:
            for fault in faults:
                key = (fault.code, series)
                if fault.active and fault.code and key not in self._metadata:
                    metadata = await self.client.fault_metadata(fault.code, series)
                    if isinstance(metadata, dict):
                        self._metadata[key] = metadata
        return faults
