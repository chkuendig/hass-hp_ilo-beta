[![hacs_badge](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://github.com/hacs/integration)

# HP Integrated Lights-Out (iLO) Integration

_Custom component to integrate HP iLO servers with Home Assistant._

## Features

**This component will set up the following platforms.**

| Platform | Description |
|----------|-------------|
| `binary_sensor` | Server power state (ON/OFF) |
| `sensor` | Temperature sensors, fan speed sensors, power-on time, power readings, estimated energy (kWh) |
| `switch` | Server power control (turn on/off) |
| `button` | Power button press and hold |

## Installation

1. Click install
2. Restart Home Assistant
3. In the HA UI go to **Settings** → **Devices & Services** → click **+ Add Integration** and search for "HP iLO"

## Auto Discovery

iLO servers can be automatically discovered via SSDP if discovery is enabled in the iLO admin interface.

## How it talks to iLO

iLO logs every login in its event log, and RIBCL logs in on every request, so polling it every minute pushed real events out of the event log within hours. This integration uses one Redfish session that logs in once and is reused. Only the power-on time is still read over RIBCL, once a day. iLOs without Redfish (iLO 3, old iLO 4 firmware) fall back to RIBCL.

## Configuration

Configuration is done in the UI. You will need:
- iLO hostname or IP address
- Username and password with appropriate permissions

## ⚠️ Power Control Entities

Power control entities (switch and buttons) are **disabled by default** for safety. Enable them manually in the entity settings if needed.
