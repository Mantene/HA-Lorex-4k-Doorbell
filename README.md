# Lorex 4K Doorbell (B862AJ) for Home Assistant

100% local push Home Assistant custom integration for the **Lorex 4K Wired Video Doorbell (`B862AJ`)** and compatible Lorex devices that disable HTTP CGI (`80`/`443`) and speak **Dahua DVR2 + embedded `0xF6` JSON-RPC over TCP port `35000`** alongside **RTSP on port `554`**.

No Lorex Cloud account, no NVR required, and zero third-party Python dependencies.

## Features

| Platform | Entity | Source |
| :--- | :--- | :--- |
| **Camera** | Main stream | RTSP `subtype=0` (high-res H.265 + audio) + on-demand JPEG snapshots |
| **Camera** | Substream | RTSP `subtype=1` (H.264 + audio, great for dashboards) + JPEG snapshots |
| **Event** | Doorbell | Fires `ring` on button press (`CallNoAnswered` / `VideoTalk` Invite, deduplicated) |
| **Binary Sensor** | Doorbell ringing | Active while ringing (~10s, with automatic fallback clear) |
| **Binary Sensor** | Motion | Real-time `VideoMotion` push events |
| **Binary Sensor** | Person | Real-time `CrossRegionDetection` (`Human`) & `SmartMotionHuman` push events |
| **Binary Sensor** | Night light | Tracks the doorbell's white night light (`LeFunctionStatusSync`) |
| **Switch** | Status LED | Controls `LightGlobal` on/off |
| **Switch** | Silence chime | Controls `DoorBellSound.SilenceEnable` |
| **Number** | Ring volume | Controls `DoorBellSound.RingVolume` (0–100%) |

## Installation

### Home Assistant Marketplace (2026.11 and newer)

[![Open your Home Assistant instance and open this repository in the Marketplace.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=Mantene&repository=HA-Lorex-4k-Doorbell&category=integration)

1. In Home Assistant, open **Settings → Marketplace**.
2. Search for **Lorex 4K Doorbell** and select **Download**.
   - Not in the catalog yet? Use the button above, or **⋮ → Add from link** with `https://github.com/Mantene/HA-Lorex-4k-Doorbell` (category **Integration**). Adding a custom repository requires connecting a GitHub account to the Marketplace.
3. **Restart Home Assistant**.

### HACS (Home Assistant 2026.10 and older)

1. Open **HACS → ⋮ → Custom repositories**.
2. Add `https://github.com/Mantene/HA-Lorex-4k-Doorbell` with category **Integration**.
3. Search for **Lorex 4K Doorbell**, select **Download**, then **restart Home Assistant**.

### Manual

Copy `custom_components/lorex_doorbell` into your Home Assistant `config/custom_components/` folder and restart.

## Compatibility

| Model | Status |
| :--- | :--- |
| Lorex 4K Wired Video Doorbell `B862AJ` | Tested |

Other Lorex doorbells that close ports `80`/`443` and expose TCP `35000` + RTSP `554` may work. If yours does (or doesn't), please [open an issue](https://github.com/Mantene/HA-Lorex-4k-Doorbell/issues) with the model number so this table can be updated.

## Configuration

1. Go to **Settings → Devices & Services → Add Integration**.
2. Search for **Lorex 4K Doorbell**.
3. Enter:
   - **Host / IP address**: Your doorbell's local IP (set a DHCP reservation in your router so it never changes).
   - **Control port (DVRIP)**: `35000` (default)
   - **RTSP port**: `554` (default)
   - **Username**: `admin` (default)
   - **Device password**: The local **Device Password** created during initial doorbell setup in **Lorex Classic** (*Doorbell Settings → Device Info → Device Password*) — **not** your Lorex Cloud account password.

## Example Automations

Entity IDs below are examples; yours depend on the name and area you give the doorbell.

### Send a notification with a snapshot when the doorbell is pressed

The image is fetched through Home Assistant's authenticated camera proxy. Avoid saving snapshots to `/config/www`: everything there is served publicly at `/local/` without a login.

```yaml
alias: Front Doorbell Pressed Notification
mode: single
triggers:
  - trigger: event.received
    target:
      entity_id: event.the_front_door_doorbell
    options:
      event_type:
        - ring
actions:
  - action: notify.mobile_app_your_phone
    data:
      title: Front Door
      message: Someone is at the front door!
      data:
        image: /api/camera_proxy/camera.the_front_door_main_stream
        entity_id: camera.the_front_door_main_stream
        push:
          interruption-level: time-sensitive
```

### Turn on the porch light when a person is detected after dark

```yaml
alias: Front Door Person Detected
mode: single
triggers:
  - trigger: occupancy.detected
    target:
      entity_id: binary_sensor.the_front_door_person
conditions:
  - condition: state
    entity_id: sun.sun
    state: below_horizon
  - condition: state
    entity_id: light.front_porch
    state: "off"
actions:
  - action: light.turn_on
    target:
      entity_id: light.front_porch
```

### Silence the indoor chime overnight

```yaml
alias: Doorbell chime quiet hours
triggers:
  - trigger: time
    at: "20:00:00"
  - trigger: time
    at: "07:00:00"
  - trigger: homeassistant
    event: start
actions:
  - if:
      - condition: time
        after: "20:00:00"
        before: "07:00:00"
    then:
      - action: switch.turn_on
        target:
          entity_id: switch.the_front_door_silence_chime
    else:
      - action: switch.turn_off
        target:
          entity_id: switch.the_front_door_silence_chime
```

## Protocol Notes

Unlike older Dahua/Amcrest cameras that expose `/cgi-bin/*.cgi` on port `80`, the Lorex `B862AJ` closes ports `80`, `443`, `5000`, and `37777` and exposes:
- **TCP `35000`**: Dahua DVR2 binary framing (`0xA0` two-step dual-MD5 challenge-response login) tunneling JSON-RPC over `0xF6` frames (`eventManager.attach`, `configManager.getConfig`/`setConfig`, `magicBox.*`) with `0xA1`/`0xB1` keepalives.
- **TCP `554`**: RTSP with RFC 2617 HTTP Digest authentication (`/cam/realmonitor?channel=1&subtype=0` and `subtype=1`).
- **UDP `37810`**: `DHDiscover` device info.

## Development & Tests

Run the unit test suite (no Home Assistant installation or hardware required):

```bash
python3 -m unittest discover -s tests -v
```

Every push and pull request also runs the HACS validation action, hassfest, and the unit tests (see `.github/workflows/`).

## Disclaimer

This is an independent community project. It is not affiliated with, endorsed by, or supported by Lorex Technology or Dahua. "Lorex" is a trademark of its owner and is used here only to describe compatibility.
