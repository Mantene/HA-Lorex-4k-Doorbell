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

## Installation via HACS (Custom Repository)

1. Push or host this repository on GitHub.
2. In Home Assistant, open **HACS → Integrations**.
3. Click the three-dots menu (**⋮**) in the top-right corner → **Custom repositories**.
4. Add your GitHub repository URL and select category **Integration**.
5. Search for **Lorex 4K Doorbell** in HACS and click **Download**.
6. **Restart Home Assistant**.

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

### Send a notification with snapshot when the doorbell is pressed

```yaml
alias: Front Doorbell Pressed Notification
trigger:
  - trigger: state
    entity_id: event.the_front_door_doorbell
action:
  - action: camera.snapshot
    target:
      entity_id: camera.the_front_door_substream
    data:
      filename: /config/www/tmp/front_door_last.jpg
  - action: notify.mobile_app_your_phone
    data:
      title: Front Door
      message: Someone is at the front door!
      data:
        image: /local/tmp/front_door_last.jpg
```

### Turn on porch lights when a person is detected at night

```yaml
alias: Front Door Person Detected
trigger:
  - trigger: state
    entity_id: binary_sensor.the_front_door_person
    to: "on"
condition:
  - condition: sun
    after: sunset
action:
  - action: light.turn_on
    target:
      entity_id: light.front_porch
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
