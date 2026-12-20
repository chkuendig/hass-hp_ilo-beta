"""DataUpdateCoordinator for HP iLO integration."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
import logging
import time
from typing import Any
from xml.etree import ElementTree

import hpilo

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
)

from .redfish import (
    IloRedfishClient,
    IloRedfishError,
    async_redfish_available,
)

_LOGGER = logging.getLogger(__name__)

# Update interval - all entities will share this single refresh cycle
UPDATE_INTERVAL = timedelta(seconds=60)
# Per-request timeout. It must stay well below the update interval, so a hung
# connection cannot stall a whole cycle or block shutdown.
ILO_TIMEOUT = 20
# Redfish has no power-on time, so it is read over RIBCL. iLO logs every RIBCL
# request as a login in its event log, so read it only this often (and retry a
# failed read sooner). In between it counts up while the server is seen on.
POWER_ON_TIME_INTERVAL = timedelta(hours=24)
POWER_ON_TIME_RETRY = timedelta(minutes=15)
# Longest gap between two polls that is still counted as powered-on time.
POWER_ON_MAX_GAP = timedelta(minutes=5)

SYSTEM = "/redfish/v1/Systems/1/"
THERMAL = "/redfish/v1/Chassis/1/Thermal/"
POWER = "/redfish/v1/Chassis/1/Power/"
MANAGER = "/redfish/v1/Managers/1/"
MANAGER_NICS = "/redfish/v1/Managers/1/EthernetInterfaces/"
NETWORK_ADAPTERS = "/redfish/v1/Systems/1/NetworkAdapters/"  # iLO 4
BASE_NETWORK_ADAPTERS = "/redfish/v1/Systems/1/BaseNetworkAdapters/"  # iLO 5+
RESET_ACTION = "/redfish/v1/Systems/1/Actions/ComputerSystem.Reset/"


@dataclass
class HpIloData:
    """Class to hold all HP iLO data fetched in a single update cycle."""

    # Readings keyed by sensor label, as reported (iLO may report "N/A")
    temperatures: dict[str, Any] = field(default_factory=dict)
    fans: dict[str, Any] = field(default_factory=dict)

    # Power status ("ON" or "OFF")
    power_status: str | None = None

    # Power on time in minutes
    power_on_time: int | None = None

    server_name: str | None = None

    # Device information
    model: str | None = None
    bios_version: str | None = None
    firmware_version: str | None = None

    # Power readings in Watts (present, average, minimum, maximum)
    power_readings: dict[str, Any] | None = None

    # NIC information (keyed by "{port_description} {network_port} ({mac_suffix})")
    nic_information: dict[str, dict[str, Any]] | None = None


def _power_state(system: dict[str, Any]) -> str | None:
    """Map Redfish PowerState to the "ON"/"OFF" that RIBCL reports."""
    return {"on": "ON", "poweringon": "ON", "off": "OFF", "poweringoff": "OFF"}.get(
        str(system.get("PowerState", "")).lower()
    )


def _absent(resource: dict[str, Any]) -> bool:
    status = resource.get("Status") or {}
    return str(status.get("State", "")).lower() == "absent"


def _nic_status(resource: dict[str, Any]) -> str:
    """Map a Redfish NIC to the status strings iLO uses over RIBCL."""
    status = resource.get("Status") or {}
    if str(status.get("State", "")).lower() == "disabled":
        return "Disabled"
    if str(resource.get("LinkStatus", "")).lower() == "linkdown":
        return "Link Down"
    health = status.get("Health")
    if isinstance(health, str) and health:
        return "OK" if health.lower() == "ok" else health
    return "Unknown"


def _nic_entry(
    mac: str, port_description: str, network_port: str, resource: dict[str, Any]
) -> tuple[str, dict[str, Any]]:
    mac = mac.lower()
    addresses = resource.get("IPv4Addresses") or [{}]
    ip = (addresses[0] or {}).get("Address")
    if not ip or ip == "0.0.0.0":
        ip = "Unknown"
    key = f"{port_description} {network_port} ({mac.replace(':', '')[-4:].upper()})"
    return key, {
        "mac_address": mac,
        "port_description": port_description,
        "network_port": network_port,
        "location": "Embedded",
        "status": _nic_status(resource),
        "ip_address": ip,
    }


def _oem(resource: dict[str, Any]) -> dict[str, Any]:
    """Return the HP OEM block: "Hp" on iLO 4, "Hpe" on iLO 5 and later."""
    oem = resource.get("Oem") or {}
    return oem.get("Hpe") or oem.get("Hp") or {}


def _power_readings(power: dict[str, Any]) -> dict[str, Any] | None:
    """Return the power meter readings, or None if there is no meter.

    Servers without a power meter (e.g. MicroServer Gen8) report 0 W for both
    the capacity and the consumption.
    """
    control = (power.get("PowerControl") or [{}])[0] or {}
    present = control.get("PowerConsumedWatts", power.get("PowerConsumedWatts"))
    capacity = control.get("PowerCapacityWatts", power.get("PowerCapacityWatts"))
    if not present and not capacity:
        return None
    metrics = control.get("PowerMetrics") or power.get("PowerMetrics") or {}
    readings = {"present_power_reading": present}
    for key, name in (
        ("average_power_reading", "AverageConsumedWatts"),
        ("maximum_power_reading", "MaxConsumedWatts"),
        ("minimum_power_reading", "MinConsumedWatts"),
    ):
        if name in metrics:
            readings[key] = metrics[name]
    return readings


class HpIloDataUpdateCoordinator(DataUpdateCoordinator[HpIloData]):
    """Coordinator to manage fetching HP iLO data from a single endpoint."""

    config_entry: ConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
    ) -> None:
        """Initialize the coordinator."""
        self.host = entry.data["host"]
        self.port = int(entry.data["port"])
        self.username = entry.data["username"]
        self.password = entry.data["password"]
        # Set by _async_setup; stays None if the iLO has no Redfish (RIBCL is used).
        self.redfish: IloRedfishClient | None = None
        self._device_info: dict[str, str | None] | None = None
        self._ilo_name: str | None = None
        self._power_on_time: int | None = None
        self._power_on_time_due = 0.0
        self._powered_on_seconds = 0.0
        self._last_seen_on: float | None = None

        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"HP iLO ({self.host})",
            update_interval=UPDATE_INTERVAL,
        )

    def _ribcl_client(self) -> hpilo.Ilo:
        return hpilo.Ilo(
            hostname=self.host,
            login=self.username,
            password=self.password,
            port=self.port,
            timeout=ILO_TIMEOUT,
        )

    async def _async_setup(self) -> None:
        """Use Redfish if the iLO offers it, RIBCL otherwise."""
        session = async_get_clientsession(self.hass, verify_ssl=False)
        try:
            available = await async_redfish_available(
                session, self.host, self.port, ILO_TIMEOUT
            )
        except IloRedfishError as err:
            raise UpdateFailed(f"Cannot reach iLO: {err}") from err
        if available:
            self.redfish = IloRedfishClient(
                session, self.host, self.port, self.username, self.password, ILO_TIMEOUT
            )
        else:
            _LOGGER.warning(
                "%s has no Redfish service, using RIBCL. iLO logs every RIBCL "
                "request as a login in its event log",
                self.host,
            )

    async def async_shutdown(self) -> None:
        """Stop polling and delete the Redfish session."""
        await super().async_shutdown()
        if self.redfish is not None:
            await self.redfish.async_logout()

    async def _async_update_data(self) -> HpIloData:
        """Fetch data from HP iLO.

        This is called by the coordinator at the configured interval.
        All entities will receive the same data from this single fetch.
        """
        if self.redfish is not None:
            try:
                return await self._async_fetch_redfish(self.redfish)
            except IloRedfishError as err:
                raise UpdateFailed(f"iLO error: {err}") from err
        try:
            # Run the blocking iLO calls in the executor
            return await self.hass.async_add_executor_job(self._fetch_ribcl)
        except hpilo.IloLoginFailed as err:
            raise UpdateFailed(f"Authentication failed: {err}") from err
        except hpilo.IloCommunicationError as err:
            raise UpdateFailed(f"Communication error: {err}") from err
        except hpilo.IloError as err:
            raise UpdateFailed(f"iLO error: {err}") from err

    # Redfish

    async def _async_fetch_redfish(self, client: IloRedfishClient) -> HpIloData:
        system = await client.async_get(SYSTEM)
        thermal = await client.async_get(THERMAL)
        data = HpIloData()

        data.power_status = _power_state(system)
        data.server_name = system.get("HostName")

        for sensor in thermal.get("Temperatures") or []:
            if sensor.get("Name") and not _absent(sensor):
                data.temperatures[sensor["Name"]] = sensor.get(
                    "ReadingCelsius", sensor.get("CurrentReading")
                )
        for fan in thermal.get("Fans") or []:
            name = fan.get("FanName") or fan.get("Name")
            units = fan.get("Units") or fan.get("ReadingUnits")
            if name and not _absent(fan) and units != "RPM":
                data.fans[name] = fan.get("CurrentReading", fan.get("Reading"))

        if self._device_info is None:
            manager = await self._async_get_optional(client, MANAGER) or {}
            firmware = manager.get("FirmwareVersion")  # e.g. "iLO 4 v2.82"
            self._ilo_name = firmware.split(" v")[0] if firmware else None
            bios = _oem(system).get("Bios", {}).get("Current", {})
            self._device_info = {
                "model": (system.get("Model") or "").strip() or None,
                "bios_version": system.get("BiosVersion") or bios.get("VersionString"),
                "firmware_version": firmware,
            }
        data.model = self._device_info["model"]
        data.bios_version = self._device_info["bios_version"]
        data.firmware_version = self._device_info["firmware_version"]

        if (power := await self._async_get_optional(client, POWER)) is not None:
            data.power_readings = _power_readings(power)
        data.nic_information = await self._async_redfish_nics(client)
        data.power_on_time = await self._async_power_on_time(data.power_status == "ON")
        return data

    async def _async_get_optional(
        self, client: IloRedfishClient, path: str
    ) -> dict[str, Any] | None:
        """GET a resource some iLOs lack. Connection errors still fail the update."""
        try:
            return await client.async_get(path)
        except IloRedfishError as err:
            if err.status is None:
                raise
            _LOGGER.debug("Could not read %s: %s", path, err)
            return None

    async def _async_get_members_optional(
        self, client: IloRedfishClient, path: str
    ) -> list[dict[str, Any]]:
        try:
            return await client.async_get_members(path)
        except IloRedfishError as err:
            if err.status is None:
                raise
            _LOGGER.debug("Could not read %s: %s", path, err)
            return []

    async def _async_redfish_nics(
        self, client: IloRedfishClient
    ) -> dict[str, dict[str, Any]] | None:
        nics: dict[str, dict[str, Any]] = {}
        for nic in await self._async_get_members_optional(client, MANAGER_NICS):
            if nic.get("MacAddress"):
                key, value = _nic_entry(
                    nic["MacAddress"],
                    self._ilo_name or "iLO",
                    f"Port {nic.get('Id', '')}",
                    nic,
                )
                nics[key] = value
        adapters = await self._async_get_members_optional(client, NETWORK_ADAPTERS)
        if not adapters:
            adapters = await self._async_get_members_optional(
                client, BASE_NETWORK_ADAPTERS
            )
        for adapter in adapters:
            description = (adapter.get("Name") or "").strip() or "NIC"
            for number, port in enumerate(adapter.get("PhysicalPorts") or [], 1):
                if port.get("MacAddress"):
                    key, value = _nic_entry(
                        port["MacAddress"], description, f"Port {number}", port
                    )
                    nics[key] = value
        return nics or None

    async def _async_power_on_time(self, on: bool) -> int | None:
        """Return the power-on time in minutes.

        It is read over RIBCL once a day; in between, the time between two
        polls that both saw the server on is added.
        """
        now = time.monotonic()
        if self._last_seen_on is not None and on:
            gap = now - self._last_seen_on
            if gap <= POWER_ON_MAX_GAP.total_seconds():
                self._powered_on_seconds += gap
        self._last_seen_on = now if on else None

        if now >= self._power_on_time_due:
            try:
                minutes = await self.hass.async_add_executor_job(
                    self._read_power_on_time
                )
            except (hpilo.IloError, OSError) as err:
                _LOGGER.debug("Could not get power on time: %s", err)
                self._power_on_time_due = now + POWER_ON_TIME_RETRY.total_seconds()
            else:
                self._power_on_time = minutes
                self._powered_on_seconds = 0.0
                self._power_on_time_due = now + POWER_ON_TIME_INTERVAL.total_seconds()
        if self._power_on_time is None:
            return None
        return self._power_on_time + int(self._powered_on_seconds // 60)

    def _read_power_on_time(self) -> int:
        return self._ribcl_client().get_server_power_on_time()

    # RIBCL (iLOs without Redfish)

    @staticmethod
    def _parse_nic_information(ilo: hpilo.Ilo, element: ElementTree.Element) -> dict[str, dict[str, Any]]:
        """Parse NIC information from embedded health XML.

        The upstream python-hpilo library returns a list, which its process()
        function then converts to a dict keyed by 'location'. When multiple
        NICs share the same location (e.g. "Embedded"), only the last one
        survives. By returning a dict here, process() leaves it untouched.
        """
        result: dict[str, dict[str, Any]] = {}
        for elt in element:
            nic = ilo._element_children_to_dict(elt)
            mac = nic.get("mac_address", "")
            mac_suffix = mac.replace(":", "")[-4:].upper() if mac else ""
            port_desc = nic.get("port_description", "Unknown")
            net_port = nic.get("network_port", "Unknown")
            key = f"{port_desc} {net_port} ({mac_suffix})"
            result[key] = nic
        return {"nic_information": result}

    def _fetch_ribcl(self) -> HpIloData:
        """Fetch all data over RIBCL (runs in executor thread)."""
        _LOGGER.debug("Fetching data from HP iLO at %s:%s", self.host, self.port)
        ilo = self._ribcl_client()
        data = HpIloData()

        def optional(name: str, call: Callable[[], Any]) -> Any:
            try:
                return call()
            except (hpilo.IloError, hpilo.IloFeatureNotSupported) as err:
                _LOGGER.debug("Could not get %s: %s", name, err)
                return None

        # Monkey-patch NIC parser to return a dict instead of a list.
        # This prevents the upstream process() from collapsing multiple
        # NICs that share the same 'location' value into one entry.
        nic_parser = lambda element: self._parse_nic_information(ilo, element)  # noqa: E731
        ilo._parse_get_embedded_health_data_nic_information = nic_parser
        ilo._parse_get_embedded_health_data_nic_infomation = nic_parser

        if health := optional("embedded health", ilo.get_embedded_health):
            for sensor in (health.get("temperature") or {}).values():
                if sensor.get("status") != "Not Installed":
                    reading = sensor.get("currentreading")
                    if isinstance(reading, (list, tuple)):
                        reading = reading[0] if reading else None
                    data.temperatures[sensor["label"]] = reading
            for fan in (health.get("fans") or {}).values():
                speed = fan.get("speed")
                if isinstance(speed, (list, tuple)):
                    speed = speed[0] if speed else None
                data.fans[fan["label"]] = speed
            data.firmware_version = (health.get("firmware_information") or {}).get("iLO")
            data.nic_information = health.get("nic_information")

        data.power_status = optional("power status", ilo.get_host_power_status)
        data.power_on_time = optional("power on time", ilo.get_server_power_on_time)
        data.server_name = optional("server name", ilo.get_server_name)
        data.power_readings = optional("power readings", ilo.get_power_readings)
        for smbios in optional("host data", ilo.get_host_data) or []:
            if smbios.get("type") == 0:  # BIOS Information
                data.bios_version = f"{smbios.get('Family', '')} {smbios.get('Date', '')}"
            if smbios.get("type") == 1:  # System Information
                data.model = smbios.get("Product Name")

        _LOGGER.debug("Successfully fetched data from HP iLO")
        return data

    # Power actions

    async def _async_action(
        self, description: str, reset_type: str, ribcl: Callable[[hpilo.Ilo], Any]
    ) -> None:
        """Send a power action: Redfish ComputerSystem.Reset, or RIBCL."""
        try:
            if self.redfish is not None:
                await self.redfish.async_post(RESET_ACTION, {"ResetType": reset_type})
            else:
                await self.hass.async_add_executor_job(
                    lambda: ribcl(self._ribcl_client())
                )
        except (IloRedfishError, hpilo.IloError) as err:
            raise HomeAssistantError(f"Failed to {description}: {err}") from err
        _LOGGER.info("Sent %s to %s", description, self.host)
        await self.async_request_refresh()

    async def async_press_power_button(self) -> None:
        """Press the power button (graceful shutdown when on, power on when off)."""
        await self._async_action(
            "press the power button", "PushPowerButton", lambda ilo: ilo.press_pwr_btn()
        )

    async def async_hold_power_button(self) -> None:
        """Hold the power button: immediate hard power off."""
        await self._async_action(
            "hold the power button", "ForceOff", lambda ilo: ilo.hold_pwr_btn()
        )

    async def async_reset_server(self) -> None:
        """Reset the server (warm reboot)."""
        await self._async_action(
            "reset the server", "ForceRestart", lambda ilo: ilo.reset_server()
        )

    async def async_set_power(self, on: bool) -> None:
        """Turn the server on, or off with a power button press (graceful)."""
        if self.redfish is not None:
            # Over Redfish "off" is a button press, which would turn an off
            # server on: act on the current state, not the last poll.
            try:
                state = _power_state(await self.redfish.async_get(SYSTEM))
            except IloRedfishError as err:
                raise HomeAssistantError(f"Failed to read the power state: {err}") from err
            if state is None or state == ("ON" if on else "OFF"):
                _LOGGER.debug("Not changing power, server is %s", state)
                return
        if on:
            await self._async_action(
                "power on the server", "On", lambda ilo: ilo.set_host_power(True)
            )
        else:
            await self._async_action(
                "power off the server",
                "PushPowerButton",
                lambda ilo: ilo.set_host_power(False),
            )
