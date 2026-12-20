"""Tests for the Redfish transport (one reused session)."""
from http import HTTPStatus
from unittest.mock import MagicMock, patch

import pytest
from homeassistant import config_entries, data_entry_flow
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.helpers import device_registry as dr, entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMockResponse,
)

from custom_components.hp_ilo.coordinator import POWER_ON_TIME_RETRY
from custom_components.hp_ilo.sensor import DOMAIN

from .const import MOCK_CONFIG_AUTH_INPUT, MOCK_CONFIG_FULL, MOCK_CONFIG_USER_INPUT

BASE = "https://192.168.1.100:443"
SESSION = "/redfish/v1/SessionService/Sessions/administrator0123456789/"
TOKEN = "token-1"
UID = MOCK_CONFIG_FULL["unique_id"]

# Trimmed from a ProLiant MicroServer Gen8 with iLO 4 v2.82.
SYSTEM = {
    "Model": "ProLiant MicroServer Gen8",
    "HostName": "Parklife",
    "PowerState": "On",
    "BiosVersion": "J06 04/04/2019",
    "SerialNumber": "CZ1234567      ",
}
THERMAL = {
    "Fans": [
        {"FanName": "Fan 1", "CurrentReading": 25, "Units": "Percent",
         "Status": {"Health": "OK", "State": "Enabled"}},
    ],
    "Temperatures": [
        {"Name": "01-Inlet Ambient", "CurrentReading": 21, "ReadingCelsius": 21,
         "Status": {"Health": "OK", "State": "Enabled"}},
        {"Name": "02-CPU", "CurrentReading": 40, "ReadingCelsius": 40,
         "Status": {"Health": "OK", "State": "Enabled"}},
        {"Name": "04-HD Max", "CurrentReading": 0, "ReadingCelsius": 0,
         "Status": {"State": "Absent"}},
    ],
}
POWER_NO_METER = {
    "PowerCapacityWatts": 0,
    "PowerConsumedWatts": 0,
    "PowerControl": [{"PowerCapacityWatts": 0, "PowerConsumedWatts": 0}],
}
POWER_METERED = {
    "PowerControl": [{
        "PowerCapacityWatts": 500,
        "PowerConsumedWatts": 108,
        "PowerMetrics": {"AverageConsumedWatts": 106, "MaxConsumedWatts": 157,
                         "MinConsumedWatts": 106},
    }],
}
MANAGER = {"FirmwareVersion": "iLO 4 v2.82"}
MANAGER_NICS = {
    "Items": [
        {"Id": "1", "MacAddress": "3C:A8:2A:A0:BF:F6",
         "IPv4Addresses": [{"Address": "192.168.1.100"}],
         "Status": {"Health": "OK", "State": "Enabled"}},
        {"Id": "2", "MacAddress": "3C:A8:2A:A0:BF:F7",
         "IPv4Addresses": [{"Address": "0.0.0.0"}],
         "Status": {"Health": None, "State": "Disabled"}},
    ],
    "Members": [
        {"@odata.id": "/redfish/v1/Managers/1/EthernetInterfaces/1/"},
        {"@odata.id": "/redfish/v1/Managers/1/EthernetInterfaces/2/"},
    ],
}
ADAPTERS = {"Members": [{"@odata.id": "/redfish/v1/Systems/1/NetworkAdapters/1/"}]}
ADAPTER = {
    "Name": "NIC ",
    "PhysicalPorts": [
        {"MacAddress": "3C:A8:2A:A0:BF:F4", "IPv4Addresses": [{"Address": None}]},
        {"MacAddress": "3C:A8:2A:A0:BF:F5", "IPv4Addresses": [{"Address": None}]},
    ],
}


def _calls(aioclient_mock, method, path):
    return [
        c for c in aioclient_mock.mock_calls
        if c[0].lower() == method and c[1].path == path
    ]


def _mock_ilo(
    aioclient_mock,
    power=POWER_NO_METER,
    system=SYSTEM,
    system_side_effect=None,
    login_side_effect=None,
):
    aioclient_mock.get(f"{BASE}/redfish/v1/", json={"SessionService": {}})
    aioclient_mock.post(
        f"{BASE}/redfish/v1/SessionService/Sessions/",
        status=HTTPStatus.CREATED,
        json={},
        headers={"X-Auth-Token": TOKEN, "Location": f"{BASE}{SESSION}"},
        side_effect=login_side_effect,
    )
    aioclient_mock.delete(f"{BASE}{SESSION}", json={})
    aioclient_mock.get(
        f"{BASE}/redfish/v1/Systems/1/", json=system, side_effect=system_side_effect
    )
    aioclient_mock.get(f"{BASE}/redfish/v1/Chassis/1/Thermal/", json=THERMAL)
    aioclient_mock.get(f"{BASE}/redfish/v1/Chassis/1/Power/", json=power)
    aioclient_mock.get(f"{BASE}/redfish/v1/Managers/1/", json=MANAGER)
    aioclient_mock.get(
        f"{BASE}/redfish/v1/Managers/1/EthernetInterfaces/", json=MANAGER_NICS
    )
    aioclient_mock.get(f"{BASE}/redfish/v1/Systems/1/NetworkAdapters/", json=ADAPTERS)
    aioclient_mock.get(f"{BASE}/redfish/v1/Systems/1/NetworkAdapters/1/", json=ADAPTER)


@pytest.fixture(name="gen8")
def gen8_fixture(aioclient_mock):
    """A MicroServer Gen8 (iLO 4, no power meter)."""
    _mock_ilo(aioclient_mock)


@pytest.fixture(name="ribcl")
def ribcl_fixture():
    """RIBCL client, used over Redfish only for the power-on time."""
    with patch("hpilo.Ilo") as ilo_class:
        ilo = MagicMock()
        ilo.get_server_power_on_time.return_value = 5700976
        ilo_class.return_value = ilo
        yield ilo_class


async def _setup(hass):
    entry = MockConfigEntry(domain=DOMAIN, data=MOCK_CONFIG_FULL, unique_id=UID)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def _state(hass, platform, unique_id):
    entity_id = er.async_get(hass).async_get_entity_id(platform, DOMAIN, unique_id)
    assert entity_id is not None, unique_id
    return hass.states.get(entity_id)


async def test_entities_from_redfish(hass, aioclient_mock, gen8, ribcl):
    """Sensors keep their unique IDs and read Redfish values."""
    entry = await _setup(hass)

    assert _state(hass, "sensor", f"{UID}_02-CPU").state == "40"
    assert _state(hass, "sensor", f"{UID}_01-Inlet Ambient").state == "21"
    assert _state(hass, "sensor", f"{UID}_Fan 1").state == "25"
    assert _state(hass, "binary_sensor", f"{UID}_server_power").state == "on"
    assert _state(hass, "sensor", f"{UID}_Server Power On time") is not None

    registry = er.async_get(hass)
    assert registry.async_get_entity_id("sensor", DOMAIN, f"{UID}_04-HD Max") is None
    # No power meter on this server: no power or energy sensors.
    assert registry.async_get_entity_id("sensor", DOMAIN, f"{UID}_energy") is None
    nics = {
        e.unique_id: e.original_name
        for e in er.async_entries_for_config_entry(registry, entry.entry_id)
        if "_nic_" in e.unique_id
    }
    assert nics == {
        f"{UID}_nic_3ca82aa0bff6": "NIC iLO 4 Port 1",
        f"{UID}_nic_3ca82aa0bff7": "NIC iLO 4 Port 2",
        f"{UID}_nic_3ca82aa0bff4": "NIC NIC Port 1",
        f"{UID}_nic_3ca82aa0bff5": "NIC NIC Port 2",
    }

    nic_calls = _calls(
        aioclient_mock, "get", "/redfish/v1/Managers/1/EthernetInterfaces/"
    )
    assert nic_calls[0][1].query.get("$expand") == "."

    (device,) = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert device.model == "ProLiant MicroServer Gen8"
    assert device.sw_version == "iLO 4 v2.82"
    assert device.hw_version == "J06 04/04/2019"


async def test_nic_status_and_ip(hass, aioclient_mock, gen8, ribcl):
    """NIC data uses the status strings and attributes of the RIBCL version."""
    entry = await _setup(hass)
    nics = hass.data[DOMAIN][entry.entry_id].data.nic_information
    assert nics["iLO 4 Port 1 (BFF6)"]["status"] == "OK"
    assert nics["iLO 4 Port 1 (BFF6)"]["ip_address"] == "192.168.1.100"
    assert nics["iLO 4 Port 2 (BFF7)"]["status"] == "Disabled"
    assert nics["iLO 4 Port 2 (BFF7)"]["ip_address"] == "Unknown"
    assert nics["NIC Port 1 (BFF4)"]["status"] == "Unknown"
    assert nics["NIC Port 1 (BFF4)"]["mac_address"] == "3c:a8:2a:a0:bf:f4"


async def test_session_is_reused(hass, aioclient_mock, gen8, ribcl):
    """Refreshes reuse one session; RIBCL is used once a day only."""
    entry = await _setup(hass)
    coordinator = hass.data[DOMAIN][entry.entry_id]

    await coordinator.async_refresh()
    await coordinator.async_refresh()
    assert ribcl.call_count == 1
    coordinator._power_on_time_due = 0.0  # the daily re-read is due
    await coordinator.async_refresh()
    assert ribcl.call_count == 2

    assert len(_calls(aioclient_mock, "post", "/redfish/v1/SessionService/Sessions/")) == 1
    system_calls = _calls(aioclient_mock, "get", "/redfish/v1/Systems/1/")
    assert len(system_calls) == 4
    assert all(c[3]["X-Auth-Token"] == TOKEN for c in system_calls)
    # Static device data is read once.
    assert len(_calls(aioclient_mock, "get", "/redfish/v1/Managers/1/")) == 1


async def test_power_on_time_counts_up(hass, aioclient_mock, gen8, ribcl):
    """Between daily reads, the power-on time counts up while the server is on."""
    with patch("custom_components.hp_ilo.coordinator.time") as clock:
        clock.monotonic.return_value = 1000.0
        entry = await _setup(hass)
        coordinator = hass.data[DOMAIN][entry.entry_id]
        assert coordinator.data.power_on_time == 5700976

        clock.monotonic.return_value = 1000.0 + 150
        await coordinator.async_refresh()
        assert coordinator.data.power_on_time == 5700978
        # A gap longer than a few polls is not counted.
        clock.monotonic.return_value = 1000.0 + 150 + 3600
        await coordinator.async_refresh()
        assert coordinator.data.power_on_time == 5700978
    assert ribcl.call_count == 1


async def test_power_on_time_retried_after_failure(hass, aioclient_mock, gen8, ribcl):
    """A failed RIBCL read is retried after 15 minutes, not a day."""
    import hpilo

    ribcl.return_value.get_server_power_on_time.side_effect = hpilo.IloCommunicationError("x")
    with patch("custom_components.hp_ilo.coordinator.time") as clock:
        clock.monotonic.return_value = 1000.0
        entry = await _setup(hass)
        coordinator = hass.data[DOMAIN][entry.entry_id]
        assert coordinator.data.power_on_time is None

        ribcl.return_value.get_server_power_on_time.side_effect = None
        clock.monotonic.return_value = 1000.0 + POWER_ON_TIME_RETRY.total_seconds()
        await coordinator.async_refresh()
        assert coordinator.data.power_on_time == 5700976


async def test_relogin_after_401(hass, aioclient_mock, ribcl):
    """An expired session is replaced and the request retried with the new token."""
    statuses = iter([HTTPStatus.OK, HTTPStatus.UNAUTHORIZED])
    tokens = iter(["token-1", "token-2"])

    async def system(method, url, data):
        status = next(statuses, HTTPStatus.OK)
        return AiohttpClientMockResponse(method, url, status=status, json=SYSTEM)

    async def login(method, url, data):
        return AiohttpClientMockResponse(
            method, url, status=HTTPStatus.CREATED, json={},
            headers={"X-Auth-Token": next(tokens), "Location": f"{BASE}{SESSION}"},
        )

    _mock_ilo(aioclient_mock, system_side_effect=system, login_side_effect=login)
    entry = await _setup(hass)
    coordinator = hass.data[DOMAIN][entry.entry_id]

    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert coordinator.redfish.logins == 2
    system_calls = _calls(aioclient_mock, "get", "/redfish/v1/Systems/1/")
    assert [c[3]["X-Auth-Token"] for c in system_calls] == ["token-1", "token-1", "token-2"]


async def test_no_login_after_logout(hass, aioclient_mock, gen8, ribcl):
    """A request still running at unload cannot create a new session."""
    from custom_components.hp_ilo.redfish import IloRedfishError

    entry = await _setup(hass)
    client = hass.data[DOMAIN][entry.entry_id].redfish
    assert await hass.config_entries.async_unload(entry.entry_id)
    with pytest.raises(IloRedfishError):
        await client.async_get("/redfish/v1/Systems/1/")
    assert len(_calls(aioclient_mock, "post", "/redfish/v1/SessionService/Sessions/")) == 1


async def test_unload_deletes_session(hass, aioclient_mock, gen8, ribcl):
    """Unloading the entry logs out."""
    entry = await _setup(hass)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    deletes = _calls(aioclient_mock, "delete", SESSION)
    assert len(deletes) == 1
    assert deletes[0][3]["X-Auth-Token"] == TOKEN


async def test_stop_deletes_session(hass, aioclient_mock, gen8, ribcl):
    """Stopping Home Assistant logs out."""
    await _setup(hass)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()
    assert len(_calls(aioclient_mock, "delete", SESSION)) == 1


async def test_power_meter(hass, aioclient_mock, ribcl):
    """A server with a power meter gets power and energy sensors."""
    _mock_ilo(aioclient_mock, power=POWER_METERED)
    await _setup(hass)
    assert _state(hass, "sensor", f"{UID}_present_power_reading").state == "108"
    assert _state(hass, "sensor", f"{UID}_maximum_power_reading").state == "157"
    assert _state(hass, "sensor", f"{UID}_energy") is not None


@pytest.mark.parametrize(
    ("action", "reset_type"),
    [
        ("async_press_power_button", "PushPowerButton"),
        ("async_hold_power_button", "ForceOff"),
        ("async_reset_server", "ForceRestart"),
    ],
)
async def test_power_actions(hass, aioclient_mock, gen8, ribcl, action, reset_type):
    """Buttons send ComputerSystem.Reset."""
    aioclient_mock.post(
        f"{BASE}/redfish/v1/Systems/1/Actions/ComputerSystem.Reset/", json={}
    )
    entry = await _setup(hass)
    await getattr(hass.data[DOMAIN][entry.entry_id], action)()
    resets = _calls(
        aioclient_mock, "post", "/redfish/v1/Systems/1/Actions/ComputerSystem.Reset/"
    )
    assert [c[2] for c in resets] == [{"ResetType": reset_type}]


@pytest.mark.parametrize(
    ("state", "on", "expected"),
    [
        ("On", False, [{"ResetType": "PushPowerButton"}]),
        ("On", True, []),
        ("Off", True, [{"ResetType": "On"}]),
        # A button press would turn an off server on.
        ("Off", False, []),
        ("Unknown", False, []),
    ],
)
async def test_power_switch(hass, aioclient_mock, ribcl, state, on, expected):
    """The switch only acts when the state differs."""
    _mock_ilo(aioclient_mock, system={**SYSTEM, "PowerState": state})
    aioclient_mock.post(
        f"{BASE}/redfish/v1/Systems/1/Actions/ComputerSystem.Reset/", json={}
    )
    entry = await _setup(hass)
    await hass.data[DOMAIN][entry.entry_id].async_set_power(on)
    resets = _calls(
        aioclient_mock, "post", "/redfish/v1/Systems/1/Actions/ComputerSystem.Reset/"
    )
    assert [c[2] for c in resets] == expected


async def test_ilo5_resources(hass, aioclient_mock, ribcl):
    """iLO 5 field names (Reading, ReadingUnits, expanded Members, Oem.Hpe)."""
    aioclient_mock.get(f"{BASE}/redfish/v1/", json={"SessionService": {}})
    aioclient_mock.post(
        f"{BASE}/redfish/v1/SessionService/Sessions/",
        json={},
        headers={"X-Auth-Token": TOKEN, "Location": f"{BASE}{SESSION}"},
    )
    aioclient_mock.delete(f"{BASE}{SESSION}", json={})
    aioclient_mock.get(
        f"{BASE}/redfish/v1/Systems/1/",
        json={"Model": "ProLiant DL380 Gen10", "PowerState": "On",
              "Oem": {"Hpe": {"Bios": {"Current": {"VersionString": "U30 v2.42"}}}}},
    )
    aioclient_mock.get(
        f"{BASE}/redfish/v1/Chassis/1/Thermal/",
        json={"Fans": [{"Name": "Fan 1", "Reading": 30, "ReadingUnits": "Percent",
                        "Status": {"Health": "OK", "State": "Enabled"}}],
              "Temperatures": [{"Name": "02-CPU 1", "ReadingCelsius": 44,
                                "Status": {"Health": "OK", "State": "Enabled"}}]},
    )
    aioclient_mock.get(f"{BASE}/redfish/v1/Chassis/1/Power/", json=POWER_METERED)
    aioclient_mock.get(
        f"{BASE}/redfish/v1/Managers/1/", json={"FirmwareVersion": "iLO 5 v2.72"}
    )
    aioclient_mock.get(
        f"{BASE}/redfish/v1/Managers/1/EthernetInterfaces/",
        json={"Members": [{"@odata.id": "/x/1/", "Id": "1",
                           "MacAddress": "94:40:C9:00:00:01", "LinkStatus": "LinkDown",
                           "Status": {"Health": "OK", "State": "Enabled"}}]},
    )
    aioclient_mock.get(
        f"{BASE}/redfish/v1/Systems/1/NetworkAdapters/",
        status=HTTPStatus.NOT_FOUND,
        json={},
    )
    aioclient_mock.get(
        f"{BASE}/redfish/v1/Systems/1/BaseNetworkAdapters/",
        json={"Members": [{"@odata.id": "/x/2/", "Id": "1", "Name": "HPE Ethernet 1Gb",
                           "PhysicalPorts": [{"MacAddress": "94:40:C9:00:00:10"}]}]},
    )
    entry = await _setup(hass)
    data = hass.data[DOMAIN][entry.entry_id].data
    assert data.fans == {"Fan 1": 30}
    assert data.temperatures == {"02-CPU 1": 44}
    assert data.bios_version == "U30 v2.42"
    assert data.nic_information["iLO 5 Port 1 (0001)"]["status"] == "Link Down"
    assert data.nic_information["HPE Ethernet 1Gb Port 1 (0010)"]["status"] == "Unknown"


async def test_no_redfish_uses_ribcl(hass, mock_hpilo):
    """iLOs without Redfish keep using RIBCL."""
    entry = await _setup(hass)
    assert hass.data[DOMAIN][entry.entry_id].redfish is None
    assert mock_hpilo.get_embedded_health.called


@pytest.mark.parametrize(
    ("status", "available"),
    [(HTTPStatus.NOT_FOUND, False), (HTTPStatus.FORBIDDEN, False), (HTTPStatus.OK, True)],
)
async def test_service_root_detection(hass, aioclient_mock, status, available):
    """Any 4xx on the service root means no Redfish."""
    from homeassistant.helpers.aiohttp_client import async_get_clientsession

    from custom_components.hp_ilo.redfish import async_redfish_available

    aioclient_mock.get(
        f"{BASE}/redfish/v1/", status=status, json={"SessionService": {}}
    )
    session = async_get_clientsession(hass)
    assert await async_redfish_available(session, "192.168.1.100", 443, 5) is available


async def test_service_root_server_error_is_retried(hass, aioclient_mock):
    """A 5xx on the service root is an error (setup is retried), not "no Redfish"."""
    from homeassistant.helpers.aiohttp_client import async_get_clientsession

    from custom_components.hp_ilo.redfish import IloRedfishError, async_redfish_available

    aioclient_mock.get(f"{BASE}/redfish/v1/", status=HTTPStatus.SERVICE_UNAVAILABLE)
    with pytest.raises(IloRedfishError):
        await async_redfish_available(async_get_clientsession(hass), "192.168.1.100", 443, 5)


async def _flow_to_auth(hass):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], user_input=MOCK_CONFIG_USER_INPUT
    )
    if result["step_id"] == "confirm":
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], user_input={}
        )
    assert result["step_id"] == "auth"
    return result


async def test_config_flow_redfish_login(hass, aioclient_mock, gen8):
    """The flow checks the login over Redfish and deletes the session."""
    with patch("custom_components.hp_ilo.async_setup_entry", return_value=True):
        result = await _flow_to_auth(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], user_input=MOCK_CONFIG_AUTH_INPUT
        )
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert len(_calls(aioclient_mock, "delete", SESSION)) == 1


async def test_config_flow_redfish_bad_login(hass, aioclient_mock):
    """A rejected Redfish login shows invalid_auth."""
    aioclient_mock.get(f"{BASE}/redfish/v1/", json={"SessionService": {}})
    aioclient_mock.post(
        f"{BASE}/redfish/v1/SessionService/Sessions/", status=HTTPStatus.UNAUTHORIZED
    )
    result = await _flow_to_auth(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], user_input=MOCK_CONFIG_AUTH_INPUT
    )
    assert result["type"] == data_entry_flow.FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_auth"}


async def test_power_entities_with_unknown_state(hass, aioclient_mock, ribcl):
    """The power entities exist even if the first poll sees no clear state."""
    _mock_ilo(aioclient_mock, system={**SYSTEM, "PowerState": "Reset"})
    await _setup(hass)
    assert _state(hass, "binary_sensor", f"{UID}_server_power").state == "unknown"
    registry = er.async_get(hass)
    assert registry.async_get_entity_id("switch", DOMAIN, f"{UID}_set_host_power")
