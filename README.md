# EAS Bridge — ALPHA

> **Alpha build 0.2.0-alpha1** — pre-release line. Expect rough edges;
> the stable line lives on `main`.

> **Alpha branch — v0.1.0-alpha1 pre-release.** This is the testing line. Stable releases live on `main`; alpha builds land here first and are published as GitHub pre-releases.

**Emergency alerts for your home TV.** When a real emergency alert is issued
for your area, every live channel in Jellyfin is taken over by the alert —
then returns to exactly the channel each viewer was watching. The server
owner can also push their own alerts (*“server going down in 10 minutes”*)
from a web page, with their own sounds.

![EAS Bridge hijack screen — a Required Weekly Test, mid-scroll](docs/images/hijack-test.png)

Built for a **Threadfin → Jellyfin** live TV setup. One Python file, no
dependencies beyond ffmpeg. Configured entirely from a web page.

---

## What it does

- 🌩️ **Real alerts, matched like real alerts.** Polls the National Weather
  Service CAP feed — `api.weather.gov`, the same data behind EAS weather
  alerts — every 60 seconds. Matching uses the alert's actual polygon (point
  query for your location) plus your SAME county code when the alert carries
  one. NWS updates, cancellations and expiries are honoured.
- 🎛️ **You decide what each alert does.** Rules map alerts to a scrolling
  **crawl**, a banner **overlay**, or a full-screen **hijack**. Event rules
  beat severity rules beat the default — all editable on the Settings page.
- 🔊 **Your sounds, in real EAS order.** Upload any `.wav` / `.mp3` /
  `.m4a` / `.ogg`, preview it in the browser, and assign a **starting tone**
  and an **ending tone** per alert kind. Hijack audio is *starting tone →
  short pause → the alert read aloud (TTS) → ending tone*. Built-ins
  include the classic two-tone attention signal plus synthesized **SAME
  header bursts** (`same.wav`) and the **end-of-message sign-off**
  (`eom.wav`) a real EAS encoder sends.
- 🖥️ **Looks like a real EAS page.** The hijack screen is styled on an
  actual encoder page — black `EMERGENCY ALERT SYSTEM` header band, the
  event name, the message **scrolling up the page** while it's read aloud,
  and a footer band naming who issued it.
- ⚡ **Instant issue.** Issuing an alert never waits on a render: channels
  get the crawl immediately and cut to the full-screen video the moment
  it's ready.
- 🎬 **Your own videos.** Upload a video and broadcast it to every channel
  instead of the generated page — recorded announcements, station IDs,
  anything pre-made.
- ☝️ **Run once.** Per-alert option: each viewer sees the alert one full
  time, then gets their channel back (new viewers still get it). The
  built-in test alert works this way.
- 🔄 **Automatic updates.** Like Media Watchtower: EAS Bridge checks its
  GitHub channel (stable or alpha, your pick) on a schedule and updates
  itself in place — config, sounds and videos are never touched.
- 📣 **Owner alerts.** One-tap templates on the dashboard — server going
  down, back online, restarting, household announcement, movie night,
  outage — plus a manual form for anything else.
- ↩️ **It gives the channel back.** The takeover happens *inside* the
  viewer's existing stream. Nobody retunes, so when the alert ends they're
  simply watching their channel again.

## The three presentations

| Mode | What the viewer sees | Default for |
|---|---|---|
| **Crawl** | Scrolling text bar over the picture, channel audio continues, alert sound mixed in once | Watches, advisories, minor alerts |
| **Overlay** | Crawl + full-width colour banner across the top | Moderate alerts, owner notices |
| **Hijack** | Full-screen EAS page (tones + spoken alert + scrolling details) on *every* channel until the alert ends — or exactly once per viewer with **Run once** | Warnings (tornado, flash flood, severe thunderstorm), server-down, tests |

Colours follow the broadcast standard: **red** warning · **orange** severe
warning · **yellow** watch · **blue** advisory · **purple** test.

![Crawl mode on a live channel](docs/images/crawl.png)

## How it works

```
 sources ──► Threadfin ──► EAS Bridge ──► Jellyfin
             (channels      │ ├─ passthrough            (no alert)
              + guide)      │ ├─ ffmpeg: crawl / banner + sound
                            │ └─ alert video splice     (hijack)
                            └─ polls api.weather.gov (NWS CAP)
```

Jellyfin points at EAS Bridge for its channel list; the TV guide still comes
straight from Threadfin, so channel numbers and guide data don't change.
Only channels actually being watched are transcoded, and only while an
alert needs it — the rest of the time streams pass through untouched.

## Quick start

Requirements: Python 3.10+, ffmpeg (standard build — drawtext, libflite and
libx264 included), and optionally Pillow for banner graphics
(`pip install pillow`).

```bash
git clone https://github.com/autocorrectdev/eas-bridge.git
cd eas-bridge
./run.sh
```

…or with Docker:

```bash
docker compose up -d --build
```

Then open **http://\<box\>:8090**.

## Wire it into Jellyfin

1. **Settings page** → set your Threadfin base URL
   (e.g. `http://192.168.1.10:34400`) and your location — latitude/longitude
   and SAME county codes (the defaults are Eaton/Galeton, CO, Weld County
   `008123`).
2. **Jellyfin** → Dashboard → Live TV → Tuner devices: remove the direct
   Threadfin tuner and add an **M3U tuner**:
   `http://<eas-bridge-box>:8090/playlist.m3u`
3. **Guide data** stays on Threadfin's XMLTV:
   `http://<threadfin>:34400/xmltv/threadfin.xml`
4. Refresh the guide. Done — test it with the **Test crawl** and
   **Test hijack** buttons on the dashboard.

## Configuration

Everything lives on the web UI (and in `data/config.json`):

- **Dashboard** — current mode, active alerts, hijack video preview,
  one-tap owner alerts, test buttons, activity log
- **Settings** — server name (used in test alerts and on the alert page),
  Threadfin URL, location + SAME codes, poll interval, what each severity
  does, event rules (`Tornado Warning=hijack`, one per line), encoder
  (libx264 / NVENC), crawl speed and position, TTS on/off and voice,
  automatic updates (channel + interval)
- **Sounds & Videos** — built-in tones (attention / chime / beep / SAME /
  EOM), upload your own sounds and broadcast videos, assign starting and
  ending tones per alert kind, volume and max intro length
- **Manual alert** — start from a template or write your own: wording,
  action, duration, sound, read-aloud, broadcast video, run-once
- **History** — every alert seen, issued and activated

Templates are plain entries in `data/config.json` — add your own
(a “dinner's ready” crawl is a legitimate use case).

## Branches & releases

- **`main`** — stable line. Current: v0.2.0.
- **`alpha`** — testing line. New builds land here first and are published
  as GitHub **pre-releases** (starting with
  [v0.1.0-alpha1](https://github.com/autocorrectdev/eas-bridge/releases/tag/v0.1.0-alpha1)).

## Notes & limits

- Alpha software. Live-tested end-to-end against a test channel
  (passthrough, crawl, overlay, hijack with sound + TTS, template issue,
  clear/return) — not yet run against a production stack.
- No login on the web UI, same as Threadfin itself — LAN only.
- Test alerts are clearly labelled and coloured as tests. Keep real alert
  tones inside your own home system.
- A hijack video takes a few seconds to render when an alert first fires;
  crawl-class alerts appear immediately.
- Crawl/overlay sound plays once per viewer tune-in — each viewer's
  transcode starts with the alert, so the sound starts with it.

## Project layout

```
app.py               the whole app: poller, rules, asset rendering, stream proxy, web UI
config.default.json  default configuration (copied to data/config.json on first run)
run.sh               start it
Dockerfile           python:3.12 + ffmpeg image
docker-compose.yml   one-service compose, ./data persisted
docs/images/         screenshots
```
