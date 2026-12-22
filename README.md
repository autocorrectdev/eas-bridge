# EAS Bridge

> **Alpha branch — v0.1.0-alpha1 pre-release.** This is the testing line. Stable releases live on `main`; alpha builds land here first and are published as GitHub pre-releases.

Emergency alerts + graphic overlays for a home **Threadfin → Jellyfin** live TV setup.

Every channel gets taken over when a real emergency alert is issued for your
area — and returns to exactly the channel the viewer was watching when the
alert ends. The server owner can also issue their own alerts (server going
down, back online, announcements…) from a web page, with their own sounds.

## What it does

- **Real alerts, matched to real alerts.** Polls the National Weather Service
  CAP feed (`api.weather.gov/alerts/active?point=<lat>,<lon>` — the same data
  behind EAS weather alerts) every 60s (configurable). Alerts are filtered by
  the alert polygon via the point query, and by SAME county code when the
  alert carries one (default: Weld County, CO `008123`). Updates and
  cancellations from NWS are honoured; alerts expire on schedule.
- **Rules you control.** Event rules beat severity rules beat the default.
  Out of the box: Tornado / Flash Flood / Severe Thunderstorm Warnings =
  full-screen hijack, Watches and Winter Storm Warnings = scrolling crawl,
  everything else follows the severity map. All editable on the Settings page.
- **Three presentations**
  - `crawl` — scrolling text bar over the channel, channel audio continues,
    alert sound mixed in once at the start.
  - `overlay` — crawl + a full-width top banner in the alert's colour
    (red = warning, orange = severe, yellow = watch, blue = advisory,
    purple = test).
  - `hijack` — every channel switches to a generated full-screen alert
    video: **your sound → short pause → the alert read aloud (TTS)**,
    details and instructions on screen, looping. When it ends, the splice
    switches back — viewers never retune, so they land back on their channel.
- **Owner alerts & templates.** One-tap buttons on the dashboard:
  *Server going down, Server back online, Server restarting in 5,
  Household announcement, Movie night, Internet outage* — plus a manual
  form to write your own, pick the action, duration, sound and TTS.
  Edit templates in `data/config.json`.
- **Your sounds.** Sounds page: three built-ins (two-tone attention,
  chime, beep), upload your own `.wav/.mp3/.m4a/.ogg` (a sting, a voice
  note — anything), preview them in the browser, and assign a different
  sound per alert kind (hijack / crawl / overlay / owner / test).
- **Config web UI** on port 8090: dashboard with live mode + hijack video
  preview, settings, sounds, manual alert, history log.

## How it works

```
sources ──► Threadfin (channels + guide) ──► EAS Bridge ──► Jellyfin
                                              │  ├─ passthrough (no alert)
                                              │  ├─ ffmpeg + crawl/banner + sound
                                              │  └─ alert video splice (hijack)
                                              └─ polls api.weather.gov
```

Only channels actually being watched are transcoded, and only while an
alert that needs it is active. Normal viewing is a byte-for-byte passthrough.

## Install

Needs: Python 3.10+, ffmpeg (with libfreetype/drawtext, libflite for TTS,
libx264 — all in the standard ffmpeg build), Pillow (`pip install pillow`,
optional — only for banner PNGs).

```bash
./run.sh            # creates data/config.json from config.default.json
# open http://<this-box>:8090
```

Or Docker: `docker compose up -d --build`

## Wire it into Jellyfin

1. Settings page → set your Threadfin base URL (e.g. `http://192.168.1.10:34400`).
2. Jellyfin → Dashboard → Live TV → **Tuner devices**: delete the direct
   Threadfin tuner, add an **M3U tuner** with:
   `http://<eas-bridge-box>:8090/playlist.m3u`
3. **Guide data**: keep Jellyfin pointed at Threadfin's XMLTV
   (`http://<threadfin>:34400/xmltv/threadfin.xml`) — guide and channel
   numbers don't change.
4. Refresh guide data. Done.

Set your location (lat/lon + SAME codes) on the Settings page. The defaults
are Eaton/Galeton, CO.

## Notes & limits

- Test alerts are labelled and coloured as tests. Only use real alert tones
  inside your own home system.
- Crawl/overlay sound plays once per viewer tune-in (each viewer's transcode
  starts with the alert, so the sound starts with it).
- Hijack video rendering (sound + TTS + video) takes a few seconds when an
  alert first fires; the crawl appears immediately in the meantime for
  crawl-class alerts.
- No login on the web UI — run it on your LAN only, like Threadfin itself.
- Encoder: `libx264` by default; set `h264_nvenc` in Settings if the box
  has an NVIDIA GPU.
