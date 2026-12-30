# ELRO Connects Real-time Home Assistant Integration
[![GitHub Release][releases-shield]][releases]
[![GitHub Activity][commits-shield]][commits]
[![License][license-shield]](LICENSE)
[![hacs][hacsbadge]][hacs]

[![CI](https://github.com/dib0/ha-elro-connects-realtime/actions/workflows/ci.yml/badge.svg)](https://github.com/dib0/ha-elro-connects-realtime/actions/workflows/ci.yml)

A custom Home Assistant integration for ELRO Connects K1 and K2 security devices with **real-time event processing**. This integration provides direct communication with your ELRO Connects hub (K1 and K2), offering instant alarm notifications and device state changes.

K2 hubs (SF50GA) are handled by [elro-connects-k2-protocol][k2lib], the library by
[@ldebruijn][ldebruijn] that does all K2 wire work: XOR framing, command routing, status
decoding and the device profile registry. K1 hubs keep using this integration's own
plain-text UDP implementation. If you only have K2 hardware, also have a look at
[elro-connects-k2-ha][k2ha] - the integration written around that same library.

## ✨ Key Features

- **🚀 Real-time Events**: Maintains persistent connection for instant alarm notifications
- **🔗 Direct Communication**: Communicates directly with the ELRO Connects hub via UDP, allowing events to be processed directly.
- **🔋 Battery Monitoring**: Track battery levels of wireless devices
- **🏠 Multiple Device Types**: Supports various ELRO Connects devices
- **🛠️ Service Calls**: Test alarms and sync devices via Home Assistant services
- **🔄 Auto Discovery**: Automatic device discovery and naming
- **📡 Hub Discovery (K2)**: K2 hubs are found on the network, so their IP address and Device ID do not have to be looked up by hand
- **🐞 Debug Logging Toggle**: Log every UDP frame from the integration options, no YAML needed

## Supported Devices

### K1 hubs

| Device Type | Device Class | Features |
|-------------|--------------|----------|
| Door/Window Sensor | `door` | Open/Closed status, Battery level |
| Fire Alarm | `safety` | Alarm status, Battery level |
| Smoke Alarm | `safety` | Alarm status, Battery level |
| CO Alarm | `safety` | Alarm status, Battery level |
| Gas Alarm | `safety` | Alarm status, Battery level |
| Heat Alarm | `safety` | Alarm status, Battery level |
| Water Alarm | `safety` | Alarm status, Battery level |
| Temperature Sensor | – | Recognised, battery level only: its measurements are not decoded yet |

A K1 reports several type codes per kind of device (a heat alarm can be `0003`, `0011`
and others); all of them are recognised. A device whose code is not known gets a battery
sensor only, and a warning in the log names the code — please report it.

### K2 hubs

Entities come from the device profile registry in [elro-connects-k2-protocol][k2lib], so a
device gets one entity per hazard it actually reports plus battery and signal:

| Device Type | Entities |
|-------------|----------|
| Smoke alarm (GS530D, GS559A, GS592A, GS556) | `smoke` |
| CO alarm (GS816A, GS818A, GS827W) | `carbon_monoxide` |
| Gas alarm (GS870W, GS871A) | `gas` |
| CO + Gas combi (GS891A) | `carbon_monoxide` + `gas` |
| Heat alarm (GS412D/A) | `heat` |
| Water alarm (GS156D/A) | `moisture` |
| CO2/Temperature/Humidity (GS241A) | CO2, temperature and humidity sensors |
| Door/Window sensor (GS320D) | `door` |
| PIR motion sensor | `motion` |
| Radiator thermostat (GS361) | valve, open-window, setpoint, temperature, mode |
| Sockets, sirens, buttons, repeaters | battery and signal only |

Every K2 device also gets a battery sensor (skipped for mains-powered devices) and a signal
sensor (disabled by default; enable it in the entity settings when you need it).

## Installation

<!--### HACS (Recommended)

1. Make sure [HACS](https://hacs.xyz/) is installed
2. In the HACS panel, go to "Integrations"
3. Click the "+" button and search for "ELRO Connects Real-time"
4. Install the integration
5. Restart Home Assistant
6. Go to Configuration → Integrations
7. Click "+" and search for "ELRO Connects Real-time"
8. Follow the configuration steps
-->
### Manual Installation

1. Download the latest release from the [releases page][releases]
2. Extract the archive
3. Copy the `elro_connects_realtime` directory to your `custom_components` directory
4. Restart Home Assistant
5. Go to Configuration → Integrations
6. Click "+" and search for "ELRO Connects Real-time"
7. Follow the configuration steps

## Configuration

### Prerequisites

Before setting up the integration, you need:

1. **ELRO Connects Hub**: A functioning ELRO Connects hub connected to your network
2. **Hub IP Address**: The local IP address of your hub (e.g., `192.168.1.100`)
3. **Device ID**: The unique identifier of your hub (usually starts with `ST_`)
4. **Unrestricted outbound access for the hub** — see the warning below

Items 2 and 3 are filled in for you when the hub is a K2 and the network scan finds it;
see [Automatic hub discovery (K2)](#automatic-hub-discovery-k2).

> [!WARNING]
> **The hub needs to reach the internet, including servers in China.** Although this
> integration talks to the hub locally, the hub itself appears to go quiet when it cannot
> reach the ELRO cloud: it stops answering local requests, or answers but reports no
> devices. One user's "no devices in Home Assistant" turned out to be a firewall rule that
> blocked Chinese address space — removing the rule fixed it.
>
> This has not been confirmed independently, so treat it as the first thing to rule out
> rather than a certainty. If you geo-block, use a restrictive egress policy, or put the
> hub on an IoT VLAN with no internet access, allow the hub out and reload the integration.

### Automatic hub discovery (K2)

When you add the integration it first broadcasts the K2 discovery request
(`IOT_KEY?` with `devID: NULL`) on UDP port 1025 and lists every hub that answers, with
its Device ID and address. Pick one and it is configured straight away: a hub that answers
that broadcast is by definition a K2, so there is nothing left to detect and nothing left
to type.

The scan takes about four seconds and is sent to `255.255.255.255` as well as to the
broadcast address of every interface Home Assistant knows about, so it also reaches a hub
on the far side of a second NIC or a VPN. It cannot cross a router, so the hub has to be on
the same subnet as Home Assistant (or on a network that forwards the broadcast to it).

The scan is skipped, and the form for entering the details by hand is shown instead, when:

- **the hub is a K1.** A K1 does not speak the XOR-framed protocol, and its own plain-text
  `IOT_KEY?` has to name the hub — which is the very thing discovery would be finding. K1
  hubs are always set up by hand.
- **a hub is already configured.** A K2 session owns UDP port 1025; a scan running next to
  it would be handed some of the datagrams meant for it, an alarm push among them. Adding a
  second hub is therefore done by hand.
- **something else holds UDP port 1025** — a second copy of this integration, or
  `elro_test_tool.py` on the same host.

Nothing answering is not an error either: the manual form appears and the sections below
explain where to find the two values it asks for.

### Finding Your Hub Information

#### Method 1: Router/Network Scanner
- Check your router's device list for "ELRO" or similar device
- Use a network scanner app to find devices on port 1025

#### Method 2: ELRO Connects Mobile App
- Open the ELRO Connects mobile app
- Go to hub settings to find the Device ID
- The IP address can be found in your router's DHCP client list

#### Method 3: Network Traffic Analysis
- Use Wireshark or similar tool to capture UDP traffic on port 1025
- Look for messages containing device identifiers starting with `ST_`

### Setup Steps

1. Go to **Configuration** → **Integrations**
2. Click the **"+"** button
3. Search for **"ELRO Connects Real-time"**
4. If your hub is a K2 and the scan found it, pick it from the list and you are done — the
   remaining fields are only asked for when you choose *Enter the hub details manually*, or
   when the scan came up empty (see
   [Automatic hub discovery (K2)](#automatic-hub-discovery-k2)).
5. Enter your hub information:
   - **IP Address**: Your hub's local IP address
   - **Device ID**: Your hub's device identifier (e.g., `ST_ab4f224febfd` (This is case sensitive. For the K2 it has to be uppercase: `ST_AB4F224FEBFD`))
   - **Hub protocol**: Leave on `Auto-detect` unless detection picks the wrong one. The
     probe sends the K2 handshake and falls back to K1 when there is no K2 answer; the
     result is stored in the config entry, so it only runs once per hub. Pick `K1`/`K2`
     explicitly to skip it.
   - **Control Key**: Leave as default (`0`) unless specified otherwise (K1 only)
   - **App ID**: Leave as default (`0`) unless specified otherwise (K1 only)
6. Click **Submit**

The integration will automatically discover and configure your devices.

## Usage

### Entities

After setup, you'll see entities for each of your ELRO Connects devices:

#### Binary Sensors
- **Door/Window Sensors**: Show as `binary_sensor.device_name_door_window`
  - State: `on` (open) / `off` (closed)
- **Alarm Devices**: Show as `binary_sensor.device_name_alarm`
  - State: `on` (alarm triggered) / `off` (normal)
  - **A test is not an alarm.** While a detector sounds because of its test button or the
    `test_alarm` service, the entity stays `off` and its `alarm_state` attribute reads
    `TEST` (K2) or `test_alarm` (K1). One exception: a K1 hub announces a sounding
    detector with a separate alarm message that is not known to tell a test from a real
    alarm, so on a K1 a test can still turn the entity on.
  - Attributes: `state_code` is the raw state byte of the last status, and on a K2
    `last_alarm_code` is the state byte of the last alarm frame.

#### Buttons
- **Silence**: `button.device_name_silence`, on every device that sounds an alarm. It
  sends the command the ELRO app uses to silence a sounding detector. This command comes
  from the app and from [jbouwh/lib-elro-connects][jbouwh-lib]; it has not been
  confirmed on hardware by this integration, so please report how it behaves.

[jbouwh-lib]: https://github.com/jbouwh/lib-elro-connects

#### Sensors
- **Battery Levels**: Show as `sensor.device_name_battery`
  - Value: Battery percentage (0-100%). A detector's reading wanders by a few percent
    from one poll to the next, so the value shown is the median of the last five.
  - Every K2 sub-device gets one. Mains-powered devices without backup cells
    (smart sockets, lighting modules, the outdoor siren) report `unknown`
    instead of a misleading 0%.
- **K2 only** — signal strength (`sensor.device_name_signal`, 1-4 bars, disabled by
  default) plus any measurements the device reports, such as
  `sensor.device_name_co2`, `sensor.device_name_temperature` and
  `sensor.device_name_humidity`

### Alarm event

Every alarm frame a hub sends is also fired as an `elro_connects_realtime_alarm` event.
An alarm is a short pulse, which an event catches more reliably than a state change.

| Field | Meaning |
|---|---|
| `hub_id` | Device ID of the hub (`ST_...`) |
| `sub_id` | Number of the device on that hub |
| `name` | Name of the device |
| `device_type` | Type code of the device |
| `code` | State byte of the frame, K2 only: `19`, `22`, `18`, `55` alarm; `17`, `BB` test; `1B`, `15`, `50` silenced; `AA` clear |
| `state` | What the integration made of it: `alarm`, `test_alarm`, `normal` or `unknown` |
| `payload` | The frame as the hub sent it |

```yaml
automation:
  - alias: "Real alarm on any detector"
    trigger:
      - platform: event
        event_type: elro_connects_realtime_alarm
        event_data:
          state: alarm
    action:
      - service: notify.mobile_app_your_phone
        data:
          title: "ALARM"
          message: "{{ trigger.event.data.name }} is sounding"
```

Codes `19`, `17` and `1B` were captured from K2 smoke alarms; `18` and `22` come from
the table in [jbouwh/lib-elro-connects][jbouwh-lib] and have not been seen by this
integration. A state byte nobody has a name for leaves the entity `off` with
`alarm_state: UNKNOWN` — if a detector of yours sounds and the entity stays off, please
open an issue with the `code` from this event.

### Services

The integration provides several services for device management:

#### `elro_connects_realtime.test_alarm`
Sound the test alarm of a device. Name the device by targeting one of its entities
(or the device itself):

```yaml
service: elro_connects_realtime.test_alarm
target:
  entity_id: binary_sensor.smoke_detector_alarm
```

or by its sub-device number, which is the `device_id` attribute of its entities:

```yaml
service: elro_connects_realtime.test_alarm
data:
  device_id: 3
```

Sub-device numbers restart at 1 on every hub, so with more than one hub use a target.

#### `elro_connects_realtime.sync_devices`
Force synchronization of all devices.

```yaml
service: elro_connects_realtime.sync_devices
```

#### `elro_connects_realtime.get_device_names`
Refresh device names from every configured hub. Takes no fields.

```yaml
service: elro_connects_realtime.get_device_names
```

#### `elro_connects_realtime.remove_stale_devices`
Delete devices and entities the hub no longer reports — for example the K1
sub-devices left behind after switching a hub over to the K2 protocol. Devices
the hub currently reports are never touched, so run it while the hub is online
and after a successful sync.

```yaml
service: elro_connects_realtime.remove_stale_devices
```

Individual devices can also be deleted from their device page in
**Settings → Devices & services → ELRO Connects Real-time**. The **Delete**
button is refused for devices the hub still reports, since those would reappear
on the next update.

> **Multiple hubs:** sub-device IDs restart at 1 on every hub, so entity unique
> IDs and device identifiers now include the hub's device ID. Existing
> registry entries are renamed in place on the next start — entity IDs, history
> and customisations are kept. Where two hubs had collided on the same ID, one
> hub's entry is left behind as a duplicate; `remove_stale_devices` clears it.

### Automation Examples

#### Fire Alarm Notification
```yaml
automation:
  - alias: "Fire Alarm Triggered"
    trigger:
      - platform: state
        entity_id: binary_sensor.fire_alarm_alarm
        to: "on"
    action:
      - service: notify.mobile_app_your_phone
        data:
          title: "🔥 FIRE ALARM!"
          message: "Fire alarm has been triggered!"
          data:
            priority: high
            ttl: 0
```

#### Door/Window Monitor
```yaml
automation:
  - alias: "Door Left Open"
    trigger:
      - platform: state
        entity_id: binary_sensor.front_door_door_window
        to: "on"
        for: "00:05:00"
    action:
      - service: notify.persistent_notification
        data:
          title: "Door Alert"
          message: "Front door has been open for 5 minutes"
```

#### Low Battery Alert
```yaml
automation:
  - alias: "Low Battery Alert"
    trigger:
      - platform: numeric_state
        entity_id: 
          - sensor.smoke_detector_battery
          - sensor.door_sensor_battery
        below: 20
    action:
      - service: notify.mobile_app_your_phone
        data:
          title: "Low Battery"
          message: "{{ trigger.to_state.attributes.friendly_name }} battery is at {{ trigger.to_state.state }}%"
```

## Troubleshooting

### Common Issues

#### K2: port 1025 already in use
The K2 only answers requests that come from local UDP port 1025, so the integration binds
it. Nothing else on the Home Assistant host may hold that port — including a second copy of
this integration or `elro_test_tool.py` running on the same machine.

#### K2: an alarm does not reach Home Assistant

The hub announces a sounding detector with a frame that carries no `CMD_CODE`
at all — just a `deviceID` and an `alarmMessage` hex payload. Since
`elro-connects-k2-protocol` dispatches on `CMD_CODE`, it decodes that frame,
acknowledges it and drops it, so the integration picks it out by field name and
decodes the payload itself (see `_decode_alarm_message` in `k2_hub.py`).

Press the test button; the log should show
`K2 alarm frame for device <id> (<name>): TEST (state byte 17)` (or `BB`). A real alarm
shows `ALARM! K2 device <id> (<name>) reports ALARM`.
If it instead shows `K2 alarm frame payload not understood` or
`names unknown sub-device`, that line carries the raw payload — please open an
issue with it. The detector usually reports itself clear again a second later, so
expect a brief pulse rather than a sustained `on` state.

To see every frame the hub sends, including the ones the library drops:

```bash
python3 elro_test_tool.py --host <hub-ip> --device-id <ST_...> --monitor 120 -v
```

Frames the library does not route are logged as warnings with their full
payload, and counted as `Frames not routed` in the closing statistics.

#### Entities belong to the wrong detector after re-pairing

A hub numbers its devices, and entity IDs are built from the name a device had when it
was first seen. Re-pairing detectors can hand out the numbers in a different order, so
an entity that was created for the kitchen may now follow the detector on the landing.
The entity's friendly name follows the hub's name for the device; the entity ID does
not. Rename the entity IDs in Home Assistant, or delete the devices and reload the
integration to have them created afresh.

#### Connection Failed
- Verify the hub IP address is correct
- Ensure the hub is powered on and connected to your network
- Check that port 1025 is not blocked by your firewall
- Try pinging the hub IP address from your Home Assistant host

#### No devices appear in Home Assistant

The integration raises a notification in **Settings → Repairs** when a hub reports no
devices, and names which of three things it is seeing. It carries the UDP traffic tally,
links here, and clears itself as soon as the hub reports a device. It appears about a
minute after setup, and also while an entry is stuck retrying.

| Notification | What the hub is doing | Where to look |
| --- | --- | --- |
| *… is not answering* | Nothing has arrived at all | The network: hub internet access, UDP 1025, container networking, the IP address |
| *… is ignoring Home Assistant* | Frames arrive, but the hub never acknowledges the activation ping, so it drops every command | The Device ID first — it must match the hub character for character |
| *… reports no devices* | The hub answers normally with an empty device list | Pairing, battery and range of the detectors |

In order of likelihood:

- **The hub cannot reach the internet.** See the warning under
  [Prerequisites](#prerequisites): a hub that cannot reach the ELRO cloud (hosted in China)
  stops serving its device list, and a firewall or VLAN that blocks that traffic looks
  exactly like a broken integration. This is the reported cause of at least one case, and
  it is the cheapest thing to rule out.
- **The Device ID does not match.** A K2 arms its session only for a request that names it
  exactly, and until it does it ignores commands without a word — which looks identical to
  an empty hub. `elro-connects-k2-protocol` 0.1.1 waits for the hub's acknowledgement and
  retries the sync when it never came, so this now shows up as *is ignoring Home
  Assistant* instead of as silence.
- **UDP port 1025 is taken or blocked** — see the port note above.
- **Home Assistant cannot reach the hub directly.** In a container, host networking is
  required; on its own bridge network the hub's replies never come back.
- **The devices are not paired with this hub**, or are out of range or out of battery: a
  sub-device the hub has lost is left out of the list. Confirm in the ELRO Connects app,
  then call `elro_connects_realtime.sync_devices` to ask again.

Enable [debug logging](#debug-logging) to see every frame; the traffic tally on the
`K2 sync returned no devices` warning is the quickest split between "nothing arrives" and
"frames arrive but say nothing".

#### Devices Show as Unavailable
- Check device battery levels
- Verify devices are within range of the hub
- Use the `elro_connects_realtime.sync_devices` service to ask the hub again
- Restart the integration if issues persist

### Debug Logging

**Settings → Devices & services → ELRO Connects Real-time → Configure → Enable debug logging.**

This raises both `custom_components.elro_connects_realtime` and the
`elro_connects_k2_protocol` library to `DEBUG`. It takes effect immediately - no
restart, no reload - and turning it off restores the level the loggers had. With
several hubs configured the option only needs ticking on one of them, since
logger levels are global.

What it adds, in the order it is useful when a hub is not working:

| Log line | What it tells you |
| --- | --- |
| `Detected k1/k2 protocol for hub ...: <reason>` | Whether detection saw a real K2 answer, or fell back to K1 because nothing came back |
| `Cannot bind UDP port 1025 ...` (warning) | Something else on the host holds the port a K2 needs; a K2 cannot work in this state |
| `K2 socket bound to ..., talking to ... (local route: ...)` | Which local address the hub is reachable from - a source address on a different subnet than the hub means the replies will not come back |
| `K2 --> <ip>:1025 {...}` | Every frame sent, including the activation ping and keepalives |
| `K2 <-- <ip>:<port> {...}` | Every frame received, with the port the hub answered from |
| `K2 <-- ... did not decode` (warning) | The hub answered with something that is not a K2 frame - the hex dump is on the same line |
| `Gateway ... activated in <n> ms` | The hub acknowledged the activation ping, so it is accepting commands; a `did not acknowledge any of 3 activation pings` warning instead means it is ignoring us, and the Device ID is the first suspect |
| `K2 sync returned no devices ...` (warning) | Ends with a traffic tally: how many frames went out, how many came back, when the last one arrived, and whether the session was ever armed |
| `K2 frame ... CMD_CODE <n> not routed by the library` | The hub is talking, but about something the library does not decode |

If devices still do not appear, the tally on the `no devices` warning is the
quickest split: **nothing received at all** points at the network or at port 1025
(firewall, hub on another subnet, a Docker bridge in between), while **frames
received but no devices** points at the protocol and is worth an issue report.

Debug logging can also be switched on in `configuration.yaml` instead, which
covers the initial setup of an entry before the option is reachable:

```yaml
logger:
  default: info
  logs:
    custom_components.elro_connects_realtime: debug
    elro_connects_k2_protocol: debug   # K2 wire-level decoding
```

### Diagnostic Tools

Both tools talk to the hub outside Home Assistant. Stop Home Assistant first when testing a
K2 hub, or run them from another machine — see the port note above.

Use `python3` explicitly - on some systems `python` is still Python 2, which cannot parse
these files - and note that the K2 library needs Python 3.12 or newer.

```bash
python3 -m pip install --user elro-connects-k2-protocol==0.1.1

# Connectivity test, protocol auto-detected
python3 elro_test_tool.py --host 192.168.0.100 --device-id ST_2342400722 --test

# Watch live events for 5 minutes
python3 elro_test_tool.py --host 192.168.0.100 --device-id ST_2342400722 --monitor 300

# Interactive: sync, names, gateway info, alarm test/silence, pairing
python3 elro_test_tool.py --host 192.168.0.100 --device-id ST_2342400722 --interactive -v

# Minimal K2-only smoke test (edit HUB_IP / DEVICE_ID at the top of the file)
python3 test_elro_k2.py
```

On a distro-managed Python (Debian/Ubuntu), `pip` refuses to install with a PEP 668
"externally-managed-environment" error. Either add `--break-system-packages` to the command
above, use a virtualenv (`apt install python3-venv` first if `python3 -m venv` fails), or
skip installing altogether and point `PYTHONPATH` at a checkout of the library:

```bash
git clone https://github.com/ldebruijn/elro-connects-k2-protocol.git
PYTHONPATH=./elro-connects-k2-protocol python3 elro_test_tool.py --host 192.168.0.100 \
    --device-id ST_2342400722 --test
```

Home Assistant itself is unaffected: it installs the library from `manifest.json` into its
own environment.

### Network Requirements

- **Protocol**: UDP
- **Port**: 1025
- **Network**: Hub and Home Assistant must be on the same local network
- **Firewall**: Ensure UDP port 1025 is not blocked
- **Hub internet access**: The hub needs to reach the ELRO cloud (servers in China) or it
  stops reporting devices — see the warning under [Prerequisites](#prerequisites)

## Development

### Setting Up Development Environment

1. Clone this repository
2. Create a virtual environment: `python3 -m venv venv` (Python 3.13.2 or newer, which is
   what the pinned Home Assistant needs)
3. Activate it: `source venv/bin/activate` (Linux/Mac) or `venv\Scripts\activate` (Windows)
4. Install dependencies: `pip install -r requirements_dev.txt`
5. Run tests: `pytest`
6. Run the same checks as CI:
   ```bash
   black --check custom_components/ elro_test_tool.py tests/
   isort --check-only custom_components/ elro_test_tool.py tests/
   mypy custom_components/ elro_test_tool.py
   ```
   The tests in `tests/` need no hardware: they run the integration against fake K1 and
   K2 hubs on loopback UDP ports. `pytest` fails below 90 % coverage.
7. CI also runs the tests against a newer Home Assistant (`requirements_latest.txt`,
   Python 3.14.2 or newer), because the device registry API differs between the two;
   `compat.py` in the integration bridges them.
   The lint pins in `requirements_dev.txt` match `.github/workflows/ci.yml`; keep them in
   sync so local runs and CI agree.

### Contributing

1. Fork the repository
2. Create a feature branch: `git checkout -b feature-name`
3. Make your changes and add tests
4. Ensure all tests pass: `pytest`
5. Submit a pull request

## Protocol Documentation

This integration is based on reverse engineering of the ELRO Connects mobile app. Both hub
generations communicate using UDP on port 1025 with JSON messages.

### K1 message format
Plain UTF-8 JSON:
```json
{
  "msgId": 1,
  "action": "appSend",
  "params": {
    "devTid": "ST_deviceid",
    "ctrlKey": "0",
    "appTid": "0",
    "data": {
      "cmdId": 29,
      "device_status": ""
    }
  }
}
```

### K2 message format
The same JSON, XOR-framed (byte 0 is a random seed, every following byte is XORed with
`seed ^ 0x23`) and wrapped in the `APP_SEND`/`CMD_CODE` envelope. All of that is
implemented in [elro-connects-k2-protocol][k2lib]; its
[protocol reference](https://github.com/ldebruijn/elro-connects-k2-protocol/blob/main/docs/protocol_reference.md)
documents the full command set.

## License

This project is licensed under the MIT License - see the [LICENSE](LICENSE) file for details.

## Acknowledgments

- **Many thanks to [@ldebruijn][ldebruijn]** for reverse engineering the K2 protocol,
  documenting it and publishing it as a reusable library. All K2 communication in this
  integration runs on that work, and the K2 support here would not exist without it:
  - [elro-connects-k2-protocol][k2lib] - the local K2 (SF50GA) UDP protocol library this
    integration depends on, including its
    [protocol reference](https://github.com/ldebruijn/elro-connects-k2-protocol/blob/main/docs/protocol_reference.md)
    and [research notes](https://github.com/ldebruijn/elro-connects-k2-protocol/blob/main/docs/research.md)
  - [elro-connects-k2-ha][k2ha] - a K2-only Home Assistant integration built on the same
    library, and the reference implementation the K2 code here was modelled on
- **[@jbouw](https://github.com/jbouw)** for the excellent foundation work:
  - [ha-elro-connects](https://github.com/jbouwh/ha-elro-connects) - Original Home Assistant integration
  - [lib-elro-connects](https://github.com/jbouwh/lib-elro-connects) - Core ELRO Connects library
- This is my original reverse engineering and implementation with thanks for **[@hildensia](https://github.com/hildensia)** for taking the code to a much higher level:
  - [elro_connects](https://github.com/dib0/elro_connects) - Original UDP communication implementation
- Home Assistant community for integration development guidelines
- ELRO for creating an accessible IoT ecosystem

## Support

- [Issues][issues]: Report bugs or request features
- [Discussions](https://github.com/dib0/ha-elro-connects-realtime/discussions): Ask questions or share ideas
- [Home Assistant Community](https://community.home-assistant.io/): General Home Assistant support

---

**Disclaimer**: This integration is not officially supported by ELRO. Use at your own risk.

[releases-shield]: https://img.shields.io/github/release/dib0/ha-elro-connects-realtime.svg?style=for-the-badge
[releases]: https://github.com/dib0/ha-elro-connects-realtime/releases
[commits-shield]: https://img.shields.io/github/commit-activity/y/dib0/ha-elro-connects-realtime.svg?style=for-the-badge
[commits]: https://github.com/dib0/ha-elro-connects-realtime/commits/main
[license-shield]: https://img.shields.io/github/license/dib0/ha-elro-connects-realtime.svg?style=for-the-badge
[hacs]: https://github.com/hacs/integration
[hacsbadge]: https://img.shields.io/badge/HACS-Default-orange.svg?style=for-the-badge
[issues]: https://github.com/dib0/ha-elro-connects-realtime/issues
[k2lib]: https://github.com/ldebruijn/elro-connects-k2-protocol
[k2ha]: https://github.com/ldebruijn/elro-connects-k2-ha
[ldebruijn]: https://github.com/ldebruijn
