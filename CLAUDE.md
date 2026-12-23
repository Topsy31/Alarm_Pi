# CLAUDE.md - AGSHome + O-KAM Security Integration

## Project Overview

A Python toolkit for controlling an AGSHome alarm hub and O-KAM camera from a single Windows application on the local network.

## Tech Stack

- **Language:** Python 3.9+
- **Alarm:** TinyTuya (Tuya local API, encrypted)
- **Camera:** OpenCV (RTSP stream), Pillow (image conversion)
- **GUI:** tkinter (desktop), Flask + vanilla HTML/JS (mobile)
- **System tray:** pystray (Windows)
- **Platform:** Windows (local network only)

## Key Files

| File | Purpose |
|------|---------|
| `tray.py` | System tray launcher — starts server + hub connection |
| `server.py` | Flask REST API for mobile alarm control |
| `templates/mobile.html` | Mobile-optimised control page (served by Flask) |
| `dashboard.py` | Desktop GUI — alarm controls + sensor monitoring (tkinter) |
| `camera.py` | O-KAM camera RTSP wrapper (connect, stream, snapshot, motion detection) |
| `discover_camera.py` | Network scanner to find camera and test RTSP URLs |
| `config_template.json` | Template config — copy to `config.json` and fill in keys |
| `requirements.txt` | Python dependencies |

## Build / Run Commands

```bash
pip install -r requirements.txt          # Install dependencies
python -m tinytuya wizard                # One-time: get Tuya device keys
python discover_camera.py                # Find camera on network
python tray.py                           # Launch system tray app (mobile control)
python server.py                         # Run Flask server standalone (testing)
python dashboard.py                      # Launch desktop GUI dashboard
python dashboard.py --headless           # Headless monitoring mode
```

## Conventions

- **British English** in all documentation and comments
- Config secrets (`config.json`, `devices.json`) are gitignored — never commit
- `config_template.json` is the safe-to-commit template
- Snapshots saved to `snapshots/` directory (gitignored)

## Architecture Notes

- All communication is local network only — no cloud dependency at runtime
- Camera stream uses RTSP over TCP (port 10555 for O-KAM, fallbacks to 554/8554)
- Alarm hub uses Tuya encrypted local protocol (UDP discovery + TCP control)
- Desktop dashboard connects in background threads; GUI updates via `root.after()`
- Mobile control via Flask server + system tray icon (pystray)
- `agshome/` package provides hub control (hub.py) and DPS mapping (dps_map.py)
- Monitor mode: two re-arm strategies — silent (direct DPS writes, no beeps) and normal (disarm/re-arm cycle, hub beeps)
- Hub connection: `AGSHomeHub` runs one worker thread that owns the only socket — one persistent session, heartbeat every 10s, push events queued for the monitor loop, status/writes run on the same session, reconnect with backoff forever. Never open a second `tinytuya.Device` to the hub; many short-lived connections wedge its local server (it then resets every TCP connection until power-cycled)
- Err 914 means any failed handshake or timeout, not "key rotated" — DPS writes do not change the key; only re-pairing the hub in the app does. Check with a raw TCP probe before chasing keys
- `soak_test.py` — standalone persistent-connection test (stop the service first)
- ntfy push: `send_ntfy()` in server.py retries dropped connections, timeouts, 429 and 5xx (2/5/15/30s); other 4xx are logged and dropped. Alarm alerts and every mode confirmation carry Disarm / Away / Silent night action buttons when `ntfy.action_base_url` is set in config.json
- Remote control: action buttons POST from the phone straight to the Pi's Flask API over Tailscale. The API has no auth — the tailnet is the auth layer, so never port-forward 5000. If buttons stop working, check `tailscale status` on the Pi first (it was found logged out once; key expiry should be disabled for it in the admin console)
- ntfy.sh free tier (since 2026-11-27) caps Firebase pushes: 10/hour per topic after a burst of 10, 5 burst then 1/min per sender. Over-limit messages still return 200 and show in-app but push nothing — iPhone (always Firebase) goes silent; Android with Instant delivery is unaffected. If phones stop alerting, count recent topic messages before debugging code, and never burst-test against the live topic
- `/api/away` silences a triggered hub before re-arming (a triggered hub ignores volume writes), so Away doubles as "silence and stay armed"

## Raspberry Pi Deployment

The production service runs on a Raspberry Pi on the local network.

- **Hostname:** `agshome` (192.168.0.56, Tailscale 100.78.82.37)
- **User:** `pi`
- **Install path:** `/home/pi/agshome/`
- **Service name:** `agshome` (systemd)

### Deploy commands (run from `e:\Vibe Coding\Alarm\` on Windows)

```bash
scp agshome/hub.py pi@agshome:/home/pi/agshome/agshome/hub.py
scp server.py pi@agshome:/home/pi/agshome/server.py
scp pi_service.py pi@agshome:/home/pi/agshome/pi_service.py
scp templates/mobile.html pi@agshome:/home/pi/agshome/templates/mobile.html
scp templates/service.html pi@agshome:/home/pi/agshome/templates/service.html
```

### Restart service (in SSH session on Pi)

```bash
sudo systemctl restart agshome
```

### View logs (in SSH session on Pi)

```bash
sudo journalctl -u agshome -n 100 --no-pager
sudo journalctl -u agshome -f          # live tail
```

## Network Requirements

- UDP 6666, 6667, 7000 (Tuya discovery)
- TCP 6668 (Tuya control)
- TCP 5000 (Flask web server for mobile app)
- TCP 10555 (O-KAM RTSP, may vary)
