#!/usr/bin/env python3
"""
EAS Bridge — emergency alerts + graphic overlays for Threadfin / Jellyfin live TV.

Stdlib-only web app (Pillow used for overlay PNGs when available, ffmpeg does
all video work). Three pieces in one process:

  1. Poller   — polls the real National Weather Service CAP feed
                (api.weather.gov, the same data behind EAS weather alerts),
                normalizes + dedupes alerts, applies your rules.
  2. Assets   — for the current primary alert, renders crawl.txt, an overlay
                PNG, and a full-screen alert video (ffmpeg drawtext + flite
                TTS) in the standard EAS/NWS colour scheme.
  3. Proxy    — serves a rewritten Threadfin M3U to Jellyfin. Each channel
                stream is, live and per-viewer:
                  * passthrough            (no alert)
                  * transcode + crawl/bug  (crawl / overlay alerts)
                  * spliced alert video    (hijack alerts)
                When the alert ends the splice switches back to the exact
                channel the viewer was already on — they never retune.

Run:  python3 app.py            (config in data/config.json)
"""
import copy, html, json, os, queue, re, subprocess, sys, threading, time
import urllib.request, urllib.error
from datetime import datetime, timezone, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

BASE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(BASE, "data")
CUR = os.path.join(DATA, "alerts", "current")
os.makedirs(CUR, exist_ok=True)
CONFIG_PATH = os.path.join(DATA, "config.json")
HISTORY_PATH = os.path.join(DATA, "alerts", "history.jsonl")
FONT_BOLD = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"

ACTION_RANK = {"ignore": 0, "crawl": 1, "overlay": 2, "hijack": 3}
SEVERITY_RANK = {"Extreme": 4, "Severe": 3, "Moderate": 2, "Minor": 1, "Unknown": 0}

# Standard broadcast colour language: red = warning/take action now,
# orange = severe warning, yellow = watch, blue = advisory/statement,
# purple/grey = test. Matched by event name first, severity second.
EVENT_COLORS = [
    ("tornado warning", "#c00000"), ("flash flood warning", "#c00000"),
    ("extreme wind warning", "#c00000"), ("tsunami warning", "#c00000"),
    ("severe thunderstorm warning", "#e65c00"), ("snow squall warning", "#e65c00"),
    ("warning", "#c00000"),
    ("tornado watch", "#d9a400"), ("watch", "#d9a400"),
    ("advisory", "#1f5fa6"), ("statement", "#1f5fa6"),
    ("test", "#5b5bd6"),
]

def now_iso():
    return datetime.now(timezone.utc).isoformat()

def load_config():
    with open(os.path.join(BASE, "config.default.json")) as f:
        defaults = json.load(f)
    if not os.path.exists(CONFIG_PATH):
        save_config(defaults)
        return defaults
    with open(CONFIG_PATH) as f:
        cfg = json.load(f)
    # fill in any keys added by newer versions (sounds, templates, ...)
    for k, val in defaults.items():
        if k not in cfg:
            cfg[k] = val
        elif isinstance(val, dict):
            for k2, v2 in val.items():
                cfg[k].setdefault(k2, v2)
    return cfg

def save_config(cfg):
    os.makedirs(DATA, exist_ok=True)
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(cfg, f, indent=2)
    os.replace(tmp, CONFIG_PATH)

CFG = load_config()

def color_for(alert):
    ev = (alert.get("event") or "").lower()
    for needle, col in EVENT_COLORS:
        if needle in ev:
            return col
    return "#c00000" if alert.get("action") == "hijack" else "#1f5fa6"

def evaluate_action(alert, cfg):
    """Rules: explicit event rules first (in order), then severity map,
    then default. status=test alerts never hijack unless a rule says so."""
    ev = (alert.get("event") or "").lower()
    for rule in cfg.get("event_rules", []):
        if rule.get("match", "").lower() and rule["match"].lower() in ev:
            return rule["action"]
    if (alert.get("status") or "").lower() == "test":
        return "crawl"
    return cfg.get("severity_actions", {}).get(alert.get("severity") or "Unknown",
                                               cfg.get("default_action", "crawl"))

# ---------------------------------------------------------------- state
class State:
    def __init__(self):
        self.lock = threading.Lock()
        self.nws_alerts = {}       # id -> alert (action already applied)
        self.manual_alerts = {}    # id -> alert
        self.suppressed = set()    # nws ids the admin cleared early
        self.primary = None        # alert dict currently driving the streams
        self.primary_key = None    # id+action fingerprint, for change detect
        self.last_poll = None
        self.last_poll_error = None
        self.last_nws_title = None
        self.channels = {}         # idx -> {"name":..., "url":...}
        self.channels_fetched = None
        self.started = now_iso()
        self.log_lines = []

    def note(self, msg):
        line = f"{datetime.now().strftime('%H:%M:%S')}  {msg}"
        with self.lock:
            self.log_lines = (self.log_lines + [line])[-200:]
        print(line, flush=True)

    def all_active(self):
        with self.lock:
            alerts = [a for a in list(self.nws_alerts.values()) + list(self.manual_alerts.values())
                      if a["id"] not in self.suppressed and a.get("action") != "ignore"]
        alerts.sort(key=lambda a: (ACTION_RANK.get(a.get("action"), 0),
                                   SEVERITY_RANK.get(a.get("severity"), 0),
                                   a.get("sent") or ""), reverse=True)
        return alerts

    def refresh_primary(self):
        active = self.all_active()
        primary = active[0] if active else None
        key = None if not primary else f"{primary['id']}|{primary['action']}|{primary.get('headline','')}"
        changed = key != self.primary_key
        with self.lock:
            self.primary, self.primary_key = primary, key
        if changed:
            if primary:
                self.note(f"PRIMARY -> [{primary['action'].upper()}] {primary.get('event')} ({primary.get('source')})")
                Assets.build(primary)
                log_history("active", primary)
            else:
                self.note("PRIMARY -> none (all channels back to normal)")
                Assets.clear()
        return primary

STATE = State()

def log_history(kind, alert):
    try:
        with open(HISTORY_PATH, "a") as f:
            f.write(json.dumps({"at": now_iso(), "kind": kind,
                                "id": alert.get("id"), "event": alert.get("event"),
                                "action": alert.get("action"), "source": alert.get("source"),
                                "headline": alert.get("headline")}) + "\n")
    except OSError:
        pass

def read_history(limit=50):
    try:
        with open(HISTORY_PATH) as f:
            lines = f.readlines()[-limit:]
        return [json.loads(x) for x in reversed(lines) if x.strip()]
    except OSError:
        return []

# ---------------------------------------------------------------- NWS
def normalize_nws(feature, cfg):
    p = feature.get("properties", {}) or {}
    geo = p.get("geocode", {}) or {}
    same = geo.get("SAME", []) or []
    cfg_same = set(cfg["location"].get("same_codes", []))
    # Point query already follows the real alert polygon. If the alert also
    # carries SAME codes and none of ours match, it's not for our county.
    if same and cfg_same and not (set(same) & cfg_same):
        return None
    alert = {
        "id": p.get("id") or feature.get("id"),
        "source": "NWS",
        "event": p.get("event"), "severity": p.get("severity") or "Unknown",
        "certainty": p.get("certainty"), "urgency": p.get("urgency"),
        "status": p.get("status"), "message_type": p.get("messageType"),
        "headline": p.get("headline") or p.get("event"),
        "description": p.get("description") or "",
        "instruction": p.get("instruction") or "",
        "area": p.get("areaDesc") or "",
        "sender": p.get("senderName") or "National Weather Service",
        "sent": p.get("sent"), "onset": p.get("onset"), "expires": p.get("expires"),
        "same": same, "zones": geo.get("UGC", []) or [],
    }
    alert["action"] = evaluate_action(alert, cfg)
    alert["color"] = color_for(alert)
    return alert

def poll_nws_once():
    cfg = CFG
    if not cfg["sources"].get("nws_enabled", True):
        return
    loc = cfg["location"]
    url = f"https://api.weather.gov/alerts/active?point={loc['lat']},{loc['lon']}"
    req = urllib.request.Request(url, headers={
        "User-Agent": cfg["sources"].get("user_agent", "EASBridge/0.1"),
        "Accept": "application/geo+json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            payload = json.load(r)
    except Exception as e:  # keep last good state on a failed poll
        with STATE.lock:
            STATE.last_poll, STATE.last_poll_error = now_iso(), str(e)
        STATE.note(f"NWS poll failed: {e}")
        return
    seen = {}
    for feat in payload.get("features", []):
        a = normalize_nws(feat, cfg)
        if a and a["id"]:
            if a["message_type"] == "cancel":  # a cancel kills the referenced alert
                continue
            seen[a["id"]] = a
    with STATE.lock:
        new_ids = set(seen) - set(STATE.nws_alerts)
        STATE.nws_alerts = seen
        STATE.last_poll, STATE.last_poll_error = now_iso(), None
        STATE.last_nws_title = payload.get("title")
    for i in new_ids:
        STATE.note(f"NWS new: {seen[i].get('event')} -> {seen[i]['action']}")
        log_history("seen", seen[i])
    STATE.refresh_primary()

def poller_loop():
    while True:
        poll_nws_once()
        # expire manual alerts on schedule too
        t = datetime.now(timezone.utc)
        with STATE.lock:
            dead = [k for k, a in STATE.manual_alerts.items()
                    if a.get("_expires_dt") and a["_expires_dt"] < t]
            for k in dead:
                STATE.note(f"Manual/test alert expired: {STATE.manual_alerts[k].get('event')}")
                del STATE.manual_alerts[k]
        if dead:
            STATE.refresh_primary()
        time.sleep(max(10, int(CFG["sources"].get("poll_interval_sec", 60))))

# ---------------------------------------------------------------- assets
def wrap(text, width=62):
    out = []
    for para in (text or "").split("\n"):
        para = para.strip()
        if not para:
            out.append("")
            continue
        while len(para) > width:
            cut = para.rfind(" ", 0, width)
            cut = cut if cut > 20 else width
            out.append(para[:cut]); para = para[cut:].lstrip()
        out.append(para)
    return "\n".join(out)

# ---------------------------------------------------------------- sounds
SOUNDS_DIR = os.path.join(DATA, "sounds")
os.makedirs(SOUNDS_DIR, exist_ok=True)
SOUND_EXTS = (".wav", ".mp3", ".m4a", ".ogg", ".flac", ".aac")

def list_sounds():
    out = []
    for name in sorted(os.listdir(SOUNDS_DIR)):
        if name.lower().endswith(SOUND_EXTS):
            p = os.path.join(SOUNDS_DIR, name)
            out.append({"name": name, "size": os.path.getsize(p),
                        "builtin": name in ("attention.wav", "chime.wav", "beep.wav")})
    return out

def sound_path(name):
    if not name:
        return None
    name = os.path.basename(name)
    p = os.path.join(SOUNDS_DIR, name)
    return p if os.path.exists(p) else None

def resolve_sound(alert):
    """alert's own sound (template/manual pick) wins, then the per-kind
    assignment in Settings -> Sounds."""
    assign = CFG.get("sounds_assign", {})
    if alert.get("sound"):
        p = sound_path(alert["sound"])
        if p: return p
    if alert.get("source") == "Test":
        key = "test"
    elif alert.get("source") in ("Manual", "Template"):
        key = alert.get("action") if alert.get("action") in ("hijack",) else "manual"
    else:
        key = alert.get("action", "crawl")
    return sound_path(assign.get(key))

def ensure_sounds():
    """Generate the three built-in sounds with ffmpeg if they're missing.
    attention = classic two-tone (853+960 Hz), chime = 3 soft notes,
    beep = short double beep. Owners can replace/upload their own."""
    jobs = {
        "attention.wav": ["ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", "sine=frequency=853:sample_rate=44100",
            "-f", "lavfi", "-i", "sine=frequency=960:sample_rate=44100",
            "-filter_complex", "[0:a][1:a]amix=inputs=2:duration=first,volume=0.5,atrim=0:2.5",
            "-t", "2.5"],
        "chime.wav": ["ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", "sine=frequency=880:sample_rate=44100",
            "-f", "lavfi", "-i", "sine=frequency=1174:sample_rate=44100",
            "-f", "lavfi", "-i", "sine=frequency=1568:sample_rate=44100",
            "-filter_complex", "[0:a]atrim=0:0.35[a0];[1:a]atrim=0:0.35,adelay=350[a1];[2:a]atrim=0:0.6,adelay=700[a2];[a0][a1][a2]amix=inputs=3:duration=longest,volume=0.6",
            "-t", "1.4"],
        "beep.wav": ["ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", "sine=frequency=1000:sample_rate=44100",
            "-filter_complex", "volume=0.5,atrim=0:0.9,afade=t=out:st=0.7:d=0.2",
            "-t", "0.9"],
    }
    for name, cmd in jobs.items():
        p = os.path.join(SOUNDS_DIR, name)
        if not os.path.exists(p):
            try:
                subprocess.run(cmd + [p], capture_output=True, timeout=60)
            except (FileNotFoundError, OSError):
                print("!! ffmpeg not found — built-in sounds skipped. "
                      "Install it:  sudo apt install ffmpeg", flush=True)
                return

class Assets:
    """Renders everything the stream layer needs for the primary alert:
    crawl.txt (drawtext reload), overlay.png (top banner), alert.mp4/.ts
    (full-screen hijack video with optional flite TTS)."""

    @staticmethod
    def clear():
        for name in ("crawl.txt", "alert.mp4", "alert.ts"):
            try: os.remove(os.path.join(CUR, name))
            except OSError: pass

    @staticmethod
    def build(alert):
        pres = CFG["presentation"]
        w, h = int(pres.get("video_width", 1280)), int(pres.get("video_height", 720))
        color = alert.get("color") or "#c00000"
        crawl = (f"*** {alert.get('event','Emergency Alert')} *** "
                 f"{alert.get('headline','')}  "
                 f"{alert.get('instruction','') or alert.get('description','')[:400]}  "
                 f"— {alert.get('sender','')} — Effective until {alert.get('expires') or 'further notice'} ***   ")
        crawl = re.sub(r"\s+", " ", crawl).strip()
        with open(os.path.join(CUR, "crawl.txt"), "w") as f:
            f.write(crawl)
        with open(os.path.join(CUR, "crawl_display.txt"), "w") as f:
            f.write(wrap(f"{alert.get('event','')}\n\n{alert.get('headline','')}\n\n"
                         f"{alert.get('description','')[:1100]}\n\n"
                         f"{alert.get('instruction','')}", 58))
        sp = resolve_sound(alert)
        alert["sound_file"] = os.path.basename(sp) if sp else None
        Assets.overlay_png(alert, color, w, h)
        Assets.alert_video(alert, color, w, h)

    @staticmethod
    def overlay_png(alert, color, w, h):
        try:
            from PIL import Image, ImageDraw, ImageFont
        except ImportError:
            return
        img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        rgb = tuple(int(color[i:i+2], 16) for i in (1, 3, 5))
        bar = max(54, h // 9)
        d.rectangle([0, 0, w, bar], fill=rgb + (235,))
        try:
            f1 = ImageFont.truetype(FONT_BOLD, max(22, h // 22))
        except Exception:
            f1 = ImageFont.load_default()
        d.text((18, bar // 2), (alert.get("event") or "EMERGENCY ALERT").upper(),
               font=f1, fill="white", anchor="lm")
        img.save(os.path.join(CUR, "overlay.png"))

    @staticmethod
    def alert_audio(alert, speech):
        """Hijack audio track: [owner's sound] + 0.5s gap + [TTS reading].
        Either part can be off/absent; falls back to silence."""
        assign = CFG.get("sounds_assign", {})
        vol = float(assign.get("sound_volume", 0.9))
        max_intro = float(assign.get("max_intro_sec", 15))
        parts, tmp = [], []
        sp = resolve_sound(alert)
        if sp:
            intro = os.path.join(CUR, "_intro.wav")
            subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", sp,
                            "-ar", "44100", "-ac", "2", "-t", str(max_intro),
                            "-af", f"volume={vol}", intro],
                           capture_output=True, timeout=60)
            if os.path.exists(intro): parts.append(intro); tmp.append(intro)
        use_tts = alert.get("tts", CFG["presentation"].get("hijack_tts", True))
        if use_tts and speech:
            tts = os.path.join(CUR, "_tts.wav")
            subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
                            "-i", f"flite=text='{speech}':voice=slt",
                            "-ar", "44100", "-ac", "2", tts],
                           capture_output=True, timeout=120)
            if os.path.exists(tts): parts.append(tts); tmp.append(tts)
        out = os.path.join(CUR, "alert_audio.wav")
        if not parts:
            subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
                            "-i", "anullsrc=r=44100:cl=stereo", "-t", "5", out],
                           capture_output=True, timeout=60)
            return out
        if len(parts) == 1:
            subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", parts[0], out],
                           capture_output=True, timeout=60)
            return out
        # concat demuxer: sound, then a short silence gap, then the TTS
        gap = os.path.join(CUR, "_gap.wav")
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
                        "-i", "anullsrc=r=44100:cl=stereo", "-t", "0.5", gap],
                       capture_output=True, timeout=60)
        lst = os.path.join(CUR, "_concat.txt")
        seq = [parts[0], gap] + parts[1:]
        with open(lst, "w") as f:
            for p in seq: f.write(f"file '{p}'\n")
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0",
                        "-i", lst, "-ar", "44100", "-ac", "2", out],
                       capture_output=True, timeout=60)
        return out

    @staticmethod
    def alert_video(alert, color, w, h):
        pres = CFG["presentation"]
        hexcol = color.replace("#", "0x")
        body = os.path.join(CUR, "crawl_display.txt")
        vf = (
            f"drawbox=x=0:y=0:w=iw:h=ih:color={hexcol}:t=fill,"
            f"drawbox=x=0:y=0:w=iw:h={max(70, h//7)}:color=black@0.35:t=fill,"
            f"drawtext=fontfile={FONT_BOLD}:text='{(alert.get('event') or 'EMERGENCY ALERT').upper().replace(chr(39),'')}':"
            f"fontsize={max(30, h//16)}:fontcolor=white:x=(w-text_w)/2:y={max(18, h//28)},"
            f"drawtext=fontfile={FONT}:textfile={body}:fontsize={max(19, h//30)}:"
            f"fontcolor=white:line_spacing=10:x=40:y={max(110, h//5)}"
        )
        speech = re.sub(r"\s+", " ", (
            f"{alert.get('event')}. {alert.get('headline','')} "
            f"{alert.get('instruction','') or alert.get('description','')[:500]}"))[:900]
        speech = speech.replace("'", "").replace('"', "")
        mp4 = os.path.join(CUR, "alert.mp4")
        audio = Assets.alert_audio(alert, speech)
        cmd = ["ffmpeg", "-y", "-v", "error",
               "-f", "lavfi", "-i", f"color=c={hexcol}:s={w}x{h}:r=30:d=60",
               "-i", audio]
        cmd += ["-vf", vf, "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-shortest", "-t", "60", mp4]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        if r.returncode != 0 or not os.path.exists(mp4):
            STATE.note(f"alert video render failed: {r.stderr.strip()[:300]}")
            # fallback: plain colour slate, still hijackable
            subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
                            "-i", f"color=c={hexcol}:s={w}x{h}:r=30:d=30",
                            "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo",
                            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
                            "-shortest", mp4], capture_output=True, timeout=120)
        if os.path.exists(mp4):
            subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", mp4,
                            "-c", "copy", "-f", "mpegts", os.path.join(CUR, "alert.ts")],
                           capture_output=True, timeout=60)
            STATE.note("alert video rendered (alert.mp4 / alert.ts)")

# ---------------------------------------------------------------- threadfin / proxy
def fetch_channels(force=False):
    if STATE.channels and not force:
        return STATE.channels
    tf = CFG["threadfin"]
    url = tf["base_url"].rstrip("/") + tf.get("m3u_path", "/m3u/threadfin.m3u")
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "EASBridge/0.1"})
        with urllib.request.urlopen(req, timeout=15) as r:
            text = r.read().decode("utf-8", "replace")
    except Exception as e:
        STATE.note(f"Threadfin M3U fetch failed ({url}): {e}")
        return STATE.channels
    channels, name = {}, None
    idx = 0
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#EXTINF"):
            name = line.rsplit(",", 1)[-1].strip() or f"Channel {idx+1}"
        elif line and not line.startswith("#"):
            idx += 1
            channels[str(idx)] = {"name": name or f"Channel {idx}", "url": line}
            name = None
    with STATE.lock:
        STATE.channels, STATE.channels_fetched = channels, now_iso()
    STATE.note(f"Threadfin: {len(channels)} channels loaded")
    return channels

def encoder_args():
    enc = CFG["presentation"].get("encoder", "libx264")
    if enc == "h264_nvenc":
        return ["-c:v", "h264_nvenc", "-preset", "p4", "-pix_fmt", "yuv420p"]
    return ["-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p"]

class Source:
    """One running source for a viewer: passthrough socket, an ffmpeg
    transcode (crawl/overlay), or an ffmpeg loop of the alert video."""
    def __init__(self, mode, chan_url):
        self.mode, self.proc, self.stream = mode, None, None
        pres = CFG["presentation"]
        if mode == "passthrough":
            req = urllib.request.Request(chan_url, headers={"User-Agent": "EASBridge/0.1"})
            self.stream = urllib.request.urlopen(req, timeout=20)
        elif mode == "hijack":
            mp4 = os.path.join(CUR, "alert.mp4")
            self.proc = subprocess.Popen(
                ["ffmpeg", "-v", "error", "-re", "-stream_loop", "-1", "-i", mp4,
                 "-c", "copy", "-f", "mpegts", "pipe:1"],
                stdout=subprocess.PIPE)
            self.stream = self.proc.stdout
        else:  # crawl / overlay
            vf_parts = []
            crawl = os.path.join(CUR, "crawl.txt")
            speed = int(pres.get("crawl_speed", 120))
            y = "h-56" if pres.get("crawl_position") != "top" else "16"
            if os.path.exists(crawl):
                vf_parts.append(
                    f"drawtext=fontfile={FONT_BOLD}:textfile={crawl}:reload=1:"
                    f"fontsize=30:fontcolor=white:box=1:boxcolor=black@0.75:boxborderw=10:"
                    f"x=w-mod(t*{speed}\\,w+tw):y={y}")
            png = os.path.join(CUR, "overlay.png")
            # Sound: the alert's sound is mixed once over the programme audio
            # when this ffmpeg starts (alert start, or a viewer tuning in).
            snd = resolve_sound(STATE.primary) if STATE.primary else None
            assign = CFG.get("sounds_assign", {})
            inputs = ["-i", chan_url]
            if snd:
                inputs += ["-i", snd]
            fc = []
            if vf_parts:
                fc.append("[0:v]" + ",".join(vf_parts) + "[bg]")
                vlabel = "[bg]"
            else:
                vlabel = "[0:v]"
            if mode == "overlay" and os.path.exists(png):
                fc = []
                base = "[0:v]" + (",".join(vf_parts) if vf_parts else "null")
                fc.append(base + "[bg];movie=" + png + "[ovx];[bg][ovx]overlay=0:0[v]")
            else:
                fc.append(f"{vlabel}null[v]" if not vf_parts else "[bg]null[v]")
            if snd:
                vol = float(assign.get("sound_volume", 0.9))
                fc.append(f"[0:a]aresample=44100[main];[1:a]atrim=0:20,aresample=44100,volume={vol}[snd];"
                          "[main][snd]amix=inputs=2:duration=first:dropout_transition=0[a]")
                amap = ["-map", "[a]"]
            else:
                amap = ["-map", "0:a?"]
            cmd = ["ffmpeg", "-v", "error"] + inputs + ["-filter_complex", ";".join(fc),
                                                        "-map", "[v]"] + amap
            cmd += encoder_args() + ["-c:a", "aac", "-f", "mpegts", "pipe:1"]
            self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            self.stream = self.proc.stdout

    def read(self, n=65536):
        return self.stream.read(n) if self.stream else b""

    def close(self):
        try:
            if self.proc: self.proc.kill()
        except Exception: pass
        try:
            if self.stream and not self.proc: self.stream.close()
        except Exception: pass

def effective_mode():
    p = STATE.primary
    if p:
        return p["action"]
    if CFG["presentation"].get("bug_enabled"):
        return "overlay"
    return "passthrough"

# ---------------------------------------------------------------- web UI
CSS = """
body{font-family:system-ui,sans-serif;background:#101418;color:#e8edf2;margin:0}
header{background:#171e26;padding:14px 22px;display:flex;gap:18px;align-items:center;flex-wrap:wrap}
header b{font-size:19px} nav a{color:#8ecbff;text-decoration:none;margin-right:14px}
main{max-width:1060px;margin:0 auto;padding:22px}
.card{background:#171e26;border:1px solid #2a343f;border-radius:10px;padding:16px 18px;margin-bottom:16px}
.badge{display:inline-block;padding:2px 10px;border-radius:20px;color:#fff;font-weight:600;font-size:13px}
input,select,textarea{background:#0d1114;color:#e8edf2;border:1px solid #39434e;border-radius:6px;padding:7px;width:100%;box-sizing:border-box}
label{display:block;margin:10px 0 4px;color:#aeb9c4;font-size:13px}
button{background:#1f6feb;color:#fff;border:0;border-radius:7px;padding:9px 16px;cursor:pointer;font-weight:600}
button.red{background:#c00000} button.grey{background:#39434e}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:0 22px}
table{width:100%;border-collapse:collapse} td,th{padding:7px 6px;border-bottom:1px solid #2a343f;text-align:left;vertical-align:top}
small{color:#8b98a5} pre{white-space:pre-wrap;word-break:break-word}
video{width:100%;border-radius:8px;background:#000}
"""

def page(title, body):
    return f"""<!doctype html><html><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>{html.escape(title)} — EAS Bridge</title><style>{CSS}</style></head>
<body><header><b>📡 EAS Bridge</b><nav>
<a href="/">Dashboard</a><a href="/settings">Settings</a>
<a href="/sounds">Sounds</a>
<a href="/manual">Manual alert</a><a href="/history">History</a>
<a href="/playlist.m3u">Playlist (give this to Jellyfin)</a>
</nav></header><main>{body}</main></body></html>"""

def alert_card(a, with_actions=False):
    col = a.get("color", "#444")
    sup = ""
    if with_actions and a.get("source") == "NWS":
        sup = (f"<form method=post action=/suppress style='display:inline'>"
               f"<input type=hidden name=id value='{html.escape(a['id'])}'>"
               f"<button class=grey>End early on my channels</button></form>")
    return f"""<div class=card>
<span class=badge style="background:{col}">{html.escape((a.get('event') or 'ALERT').upper())}</span>
<span class=badge style="background:#39434e">{html.escape(a.get('action',''))}</span>
<span class=badge style="background:#39434e">{html.escape(a.get('source',''))}</span>
<h3 style="margin:10px 0 4px">{html.escape(a.get('headline') or '')}</h3>
<small>{html.escape(a.get('sender') or '')} · severity {html.escape(a.get('severity') or '')}
· until {html.escape(a.get('expires') or '—')} · areas: {html.escape(a.get('area') or '')}</small>
<pre>{html.escape((a.get('description') or '')[:900])}</pre>
<pre><b>{html.escape(a.get('instruction') or '')}</b></pre>{sup}</div>"""

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, *a): pass

    def send_html(self, body, title="EAS Bridge"):
        data = page(title, body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers(); self.wfile.write(data)

    def send_json(self, obj):
        data = json.dumps(obj, indent=2, default=str).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers(); self.wfile.write(data)

    def redirect(self, to="/"):
        self.send_response(303); self.send_header("Location", to)
        self.send_header("Content-Length", "0"); self.end_headers()

    def form(self):
        n = int(self.headers.get("Content-Length", 0))
        return parse_qs(self.rfile.read(n).decode("utf-8", "replace"))

    def issue(self, alert, action, minutes, source):
        alert.update({"id": f"local-{int(time.time()*1000)}", "source": source,
                      "status": "test" if source == "Test" else "actual",
                      "area": CFG["location"]["name"], "sent": now_iso(),
                      "expires": (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat(),
                      "_expires_dt": datetime.now(timezone.utc) + timedelta(minutes=minutes),
                      "action": action})
        alert["color"] = "#5b5bd6" if source == "Test" else color_for(alert)
        with STATE.lock: STATE.manual_alerts[alert["id"]] = alert
        log_history("manual", alert)
        STATE.note(f"{source} alert issued: {alert.get('event')} -> {action} for {minutes} min")
        STATE.refresh_primary()
        return self.redirect("/")

    def sound_upload(self):
        """Minimal multipart/form-data parser for the one file field."""
        ctype = self.headers.get("Content-Type", "")
        m = re.search(r"boundary=(.+)$", ctype)
        n = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(n)
        if not m:
            return self.redirect("/sounds")
        boundary = ("--" + m.group(1).strip()).encode()
        filename, data = None, None
        for part in raw.split(boundary):
            if b"filename=" not in part: continue
            head, _, body = part.partition(b"\r\n\r\n")
            fm = re.search(rb'filename="([^"]+)"', head)
            if not fm: continue
            filename = os.path.basename(fm.group(1).decode("utf-8", "replace"))
            data = body.rsplit(b"\r\n", 1)[0]
            break
        if filename and data and filename.lower().endswith(SOUND_EXTS):
            safe = re.sub(r"[^A-Za-z0-9._-]", "_", filename)
            with open(os.path.join(SOUNDS_DIR, safe), "wb") as f:
                f.write(data)
            STATE.note(f"sound uploaded: {safe} ({len(data)//1024} KB)")
        return self.redirect("/sounds")

    # ---------------------------------------------------------- GET
    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/": return self.dashboard()
        if u.path == "/settings": return self.settings_page()
        if u.path == "/sounds": return self.sounds_page()
        if u.path.startswith("/sound-file/"):
            name = os.path.basename(u.path.split("/sound-file/", 1)[1])
            p = sound_path(name)
            if not p: return self.send_error(404)
            data = open(p, "rb").read()
            self.send_response(200)
            self.send_header("Content-Type", "audio/wav" if name.endswith(".wav") else "audio/mpeg")
            self.send_header("Content-Length", str(len(data))); self.end_headers()
            self.wfile.write(data); return
        if u.path == "/manual": return self.manual_page(parse_qs(u.query).get("template", [""])[0])
        if u.path == "/history": return self.history_page()
        if u.path == "/status.json":
            return self.send_json({"started": STATE.started, "last_poll": STATE.last_poll,
                "last_poll_error": STATE.last_poll_error, "mode": effective_mode(),
                "primary": STATE.primary, "active_count": len(STATE.all_active()),
                "channels": len(STATE.channels)})
        if u.path == "/alerts.json": return self.send_json(STATE.all_active())
        if u.path == "/playlist.m3u": return self.playlist()
        if u.path.startswith("/stream/"): return self.stream(u.path.split("/")[2])
        if u.path == "/assets/alert.mp4": return self.asset("alert.mp4", "video/mp4")
        if u.path == "/assets/overlay.png": return self.asset("overlay.png", "image/png")
        self.send_error(404)

    def asset(self, name, ctype):
        p = os.path.join(CUR, name)
        if not os.path.exists(p): return self.send_error(404)
        data = open(p, "rb").read()
        self.send_response(200); self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data))); self.end_headers()
        self.wfile.write(data)

    def dashboard(self):
        active = STATE.all_active()
        primary = STATE.primary
        mode = effective_mode()
        video = ""
        if primary and primary["action"] == "hijack" and os.path.exists(os.path.join(CUR, "alert.mp4")):
            video = "<div class=card><b>Hijack preview — this is what every channel shows:</b><video controls src='/assets/alert.mp4'></video></div>"
        elif primary and os.path.exists(os.path.join(CUR, "overlay.png")):
            video = f"<div class=card><b>Current overlay banner:</b><br><img src='/assets/overlay.png' style='width:100%;background:#222'></div>"
        cards = "".join(alert_card(a, with_actions=True) for a in active) or "<div class=card>No active alerts. Channels are normal.</div>"
        log = "\n".join(STATE.log_lines[-25:])
        body = f"""
<div class=card><b>Mode right now: {html.escape(mode.upper())}</b><br>
<small>Location: {html.escape(CFG['location']['name'])} ({CFG['location']['lat']}, {CFG['location']['lon']})
· SAME {html.escape(', '.join(CFG['location'].get('same_codes', [])))}
· Last NWS poll: {html.escape(str(STATE.last_poll))} {('· error: ' + html.escape(STATE.last_poll_error)) if STATE.last_poll_error else ''}
· Channels loaded: {len(STATE.channels)} · Threadfin: {html.escape(CFG['threadfin']['base_url'])}</small>
<p><form method=post action=/poll style="display:inline"><button>Poll NWS now</button></form>
<form method=post action=/test style="display:inline"><input type=hidden name=action value=crawl><button class=grey>Test crawl (3 min)</button></form>
<form method=post action=/test style="display:inline"><input type=hidden name=action value=hijack><button class=red>Test hijack (3 min)</button></form>
<form method=post action=/clear style="display:inline"><button class=grey>Clear test/manual</button></form></p></div>
{video}{cards}
<div class=card><b>Issue an owner alert — one tap, goes on every channel</b><p>
{''.join(f"<form method=post action=/issue_template style='display:inline'><input type=hidden name=id value='{html.escape(t['id'])}'><button class={'red' if t.get('action')=='hijack' else 'grey'}>{html.escape(t['name'])}</button></form> " for t in CFG.get('templates', []))}
</p><small>Templates are pre-written (server going down, back online, restart, announcement…). Edit their wording, action, sound and duration in <a href="/manual" style="color:#8ecbff">Manual alert</a> by picking the template there, or edit the list in data/config.json.</small></div>
<div class=card><b>Recent activity</b><pre>{html.escape(log)}</pre></div>
<div class=card><b>Wiring</b><br><small>Jellyfin → Live TV → Tuner: M3U URL
<code>http://&lt;this-box&gt;:{CFG['server']['port']}/playlist.m3u</code> ·
Guide/EPG stays on Threadfin XMLTV: <code>{html.escape(CFG['threadfin']['base_url'].rstrip('/') + CFG['threadfin'].get('xmltv_path','/xmltv/threadfin.xml'))}</code></small></div>"""
        self.send_html(body, "Dashboard")

    def settings_page(self):
        c, loc, src, pres = CFG, CFG["location"], CFG["sources"], CFG["presentation"]
        sev = CFG["severity_actions"]
        def sel(name, cur, opts):
            o = "".join(f"<option {'selected' if x==cur else ''}>{x}</option>" for x in opts)
            return f"<select name={name}>{o}</select>"
        rules = "\n".join(f"{r['match']}={r['action']}" for r in CFG.get("event_rules", []))
        sev_rows = "".join(f"<div><label>{s} severity</label>{sel('sev_'+s, sev.get(s,'crawl'), ['hijack','overlay','crawl','ignore'])}</div>" for s in ["Extreme","Severe","Moderate","Minor","Unknown"])
        body = f"""<form method=post action=/settings><div class=card><h3>Sources</h3>
<div class=grid><div><label>Threadfin base URL</label><input name=threadfin value="{html.escape(c['threadfin']['base_url'])}"></div>
<div><label>Poll interval (seconds)</label><input name=poll type=number value="{src.get('poll_interval_sec',60)}"></div>
<div><label><input type=checkbox name=nws {'checked' if src.get('nws_enabled') else ''} style="width:auto"> NWS alerts enabled (api.weather.gov — real CAP feed)</label></div></div></div>
<div class=card><h3>Location — what counts as “for us”</h3><div class=grid>
<div><label>Place name</label><input name=loc_name value="{html.escape(loc['name'])}"></div>
<div><label>SAME county codes (comma list) — Weld County is 008123</label><input name=same value="{html.escape(', '.join(loc.get('same_codes',[])))}"></div>
<div><label>Latitude</label><input name=lat value="{loc['lat']}"></div>
<div><label>Longitude</label><input name=lon value="{loc['lon']}"></div>
<div><label>NWS zones (comma list, info only)</label><input name=zones value="{html.escape(', '.join(loc.get('zones',[])))}"></div></div></div>
<div class=card><h3>What each alert does</h3><div class=grid>{sev_rows}
<div><label>Default action</label>{sel('default_action', c.get('default_action','crawl'), ['hijack','overlay','crawl','ignore'])}</div></div>
<label>Event rules — one per line, <code>text=action</code>, first match wins. These beat the severity map.</label>
<textarea name=rules rows=8>{html.escape(rules)}</textarea></div>
<div class=card><h3>Presentation</h3><div class=grid>
<div><label>Video encoder</label>{sel('encoder', pres.get('encoder','libx264'), ['libx264','h264_nvenc'])}</div>
<div><label>Crawl speed (px/s)</label><input name=crawl_speed type=number value="{pres.get('crawl_speed',120)}"></div>
<div><label>Crawl position</label>{sel('crawl_position', pres.get('crawl_position','bottom'), ['bottom','top'])}</div>
<div><label>Always-on bug text (blank = off unless an overlay alert is active)</label><input name=bug_text value="{html.escape(pres.get('bug_text',''))}"></div>
<div><label><input type=checkbox name=tts {'checked' if pres.get('hijack_tts') else ''} style="width:auto"> Read hijack alerts aloud (TTS)</label></div>
<div><label><input type=checkbox name=bug {'checked' if pres.get('bug_enabled') else ''} style="width:auto"> Always-on bug enabled</label></div>
</div><p><button>Save settings</button></p></div></form>"""
        self.send_html(body, "Settings")

    def sounds_page(self):
        assign = CFG.get("sounds_assign", {})
        sounds = list_sounds()
        def sel(name, cur):
            opts = "<option value=''>— none —</option>" + "".join(
                f"<option {'selected' if s['name']==cur else ''}>{html.escape(s['name'])}</option>" for s in sounds)
            return f"<select name={name}>{opts}</select>"
        rows = "".join(
            f"<tr><td>{html.escape(s['name'])}{' (built-in)' if s['builtin'] else ''}</td>"
            f"<td>{s['size']//1024} KB</td>"
            f"<td><audio controls preload=none src='/sound-file/{html.escape(s['name'])}' style='height:32px'></audio></td>"
            f"<td>{'' if s['builtin'] else '<form method=post action=/sounds/delete><input type=hidden name=name value=' + chr(34) + html.escape(s['name']) + chr(34) + '><button class=grey>Delete</button></form>'}</td></tr>"
            for s in sounds)
        body = f"""<div class=card><h3>Alert sounds</h3>
<p><small>Hijack alerts play: <b>sound → short pause → the alert read aloud</b> (if TTS is on).
Crawl/overlay alerts mix the sound once over the channel's own audio when the alert starts.
Upload any .wav / .mp3 / .m4a / .ogg — a station sting, a chime, your own recorded voice note, anything.</small></p>
<table><tr><th>Sound</th><th>Size</th><th>Preview</th><th></th></tr>{rows}</table>
<form method=post action=/sounds/upload enctype="multipart/form-data" style="margin-top:14px">
<input type=file name=file accept=".wav,.mp3,.m4a,.ogg,.flac,.aac" style="width:auto">
<button>Upload sound</button></form></div>
<form method=post action=/sounds/assign><div class=card><h3>Which sound for which alert</h3><div class=grid>
<div><label>Full hijack (warnings, server-down)</label>{sel('snd_hijack', assign.get('hijack',''))}</div>
<div><label>Crawl alerts</label>{sel('snd_crawl', assign.get('crawl',''))}</div>
<div><label>Overlay alerts</label>{sel('snd_overlay', assign.get('overlay',''))}</div>
<div><label>Owner / manual alerts</label>{sel('snd_manual', assign.get('manual',''))}</div>
<div><label>Test alerts</label>{sel('snd_test', assign.get('test',''))}</div>
<div><label>Sound volume (0–1)</label><input name=snd_vol type=number step=0.1 min=0 max=1 value="{assign.get('sound_volume',0.9)}"></div>
<div><label>Max intro length (seconds, longer files are trimmed)</label><input name=snd_max type=number value="{assign.get('max_intro_sec',15)}"></div>
</div><p><button>Save sound assignments</button></p></div></form>"""
        self.send_html(body, "Sounds")

    def manual_page(self, template_id=""):
        tpl = next((t for t in CFG.get("templates", []) if t.get("id") == template_id), None)
        t = tpl or {}
        tpl_links = " · ".join(
            f"<a href='/manual?template={html.escape(x['id'])}' style='color:#8ecbff'>{html.escape(x['name'])}</a>"
            for x in CFG.get("templates", []))
        sounds = list_sounds()
        snd_opts = "<option value=''>— use default for this kind —</option>" + "".join(
            f"<option {'selected' if t.get('sound')==s['name'] else ''}>{html.escape(s['name'])}</option>" for s in sounds)
        def selval(name, cur, opts):
            return f"<select name={name}>" + "".join(
                f"<option {'selected' if o==cur else ''}>{o}</option>" for o in opts) + "</select>"
        body = f"""<div class=card><b>Start from a template:</b> {tpl_links}</div>
<form method=post action=/manual><div class=card><h3>{'Template: ' + html.escape(t['name']) if tpl else 'Send my own alert'}</h3>
<label>Event name</label><input name=event value="{html.escape(t.get('event','Emergency Alert'))}" required>
<label>Headline</label><input name=headline value="{html.escape(t.get('headline',''))}" required>
<label>Details</label><textarea name=description rows=4>{html.escape(t.get('description',''))}</textarea>
<label>Instruction (what people should do)</label><textarea name=instruction rows=3>{html.escape(t.get('instruction',''))}</textarea>
<div class=grid><div><label>Action</label>{selval('action', t.get('action','crawl'), ['hijack','overlay','crawl'])}</div>
<div><label>Duration (minutes)</label><input name=minutes type=number value="{t.get('minutes',5)}"></div>
<div><label>Severity</label>{selval('severity', t.get('severity','Severe'), ['Extreme','Severe','Moderate','Minor'])}</div>
<div><label>Sound</label><select name=sound>{snd_opts}</select></div>
<div><label><input type=checkbox name=tts {'checked' if t.get('tts', True) else ''} style="width:auto"> Read it aloud on hijack (TTS)</label></div></div>
<p><button class=red>Put it on every channel</button></p></div></form>"""
        self.send_html(body, "Manual alert")

    def history_page(self):
        rows = "".join(f"<tr><td>{html.escape(str(h.get('at',''))[:19])}</td><td>{html.escape(h.get('kind',''))}</td>"
                       f"<td>{html.escape(h.get('event') or '')}</td><td>{html.escape(h.get('action') or '')}</td>"
                       f"<td>{html.escape(h.get('source') or '')}</td><td>{html.escape(h.get('headline') or '')}</td></tr>"
                       for h in read_history())
        self.send_html(f"<div class=card><table><tr><th>When (UTC)</th><th></th><th>Event</th><th>Action</th><th>Source</th><th>Headline</th></tr>{rows}</table></div>", "History")

    def playlist(self):
        channels = fetch_channels()
        host = self.headers.get("Host", f"127.0.0.1:{CFG['server']['port']}")
        lines = ["#EXTM3U"]
        for idx, ch in channels.items():
            lines.append(f'#EXTINF:-1 tvg-chno="{idx}",{ch["name"]}')
            lines.append(f"http://{host}/stream/{idx}")
        data = ("\n".join(lines) + "\n").encode()
        self.send_response(200); self.send_header("Content-Type", "application/x-mpegurl")
        self.send_header("Content-Length", str(len(data))); self.end_headers()
        self.wfile.write(data)

    # ---------------------------------------------------------- stream
    def stream(self, chan_id):
        channels = fetch_channels()
        ch = channels.get(chan_id)
        if not ch:
            return self.send_error(404)
        self.send_response(200)
        self.send_header("Content-Type", "video/mp2t")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        mode_key = None; src = None; q = None; alive = True
        def reader(s, qq):
            try:
                while True:
                    chunk = s.read(32768)
                    if not chunk: break
                    qq.put(chunk)
            except Exception: pass
            qq.put(None)
        try:
            while alive:
                cur_key = (effective_mode(), STATE.primary_key)
                if cur_key != mode_key or src is None:
                    if src: src.close()
                    mode_key = cur_key
                    src = Source(cur_key[0], ch["url"])
                    q = queue.Queue(maxsize=64)
                    threading.Thread(target=reader, args=(src, q), daemon=True).start()
                    STATE.note(f"stream ch {chan_id} ({ch['name']}): -> {cur_key[0]}")
                try:
                    chunk = q.get(timeout=0.5)
                except queue.Empty:
                    continue
                if chunk is None:  # source ended; loop restarts it (or mode check does)
                    src.close(); src = None; continue
                try:
                    self.wfile.write(chunk); self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    alive = False
        finally:
            if src: src.close()

    # ---------------------------------------------------------- POST
    def do_POST(self):
        u = urlparse(self.path)
        if u.path == "/sounds/upload":
            return self.sound_upload()
        f = self.form()
        def v(k, d=""): return (f.get(k, [d]) or [d])[0].strip()
        if u.path == "/poll":
            threading.Thread(target=poll_nws_once, daemon=True).start()
            time.sleep(0.3); return self.redirect("/")
        if u.path == "/suppress":
            with STATE.lock: STATE.suppressed.add(v("id"))
            STATE.refresh_primary(); return self.redirect("/")
        if u.path == "/clear":
            with STATE.lock: STATE.manual_alerts.clear()
            STATE.refresh_primary(); return self.redirect("/")
        if u.path == "/issue_template":
            tpl = next((t for t in CFG.get("templates", []) if t.get("id") == v("id")), None)
            if not tpl: return self.redirect("/")
            alert = {"event": tpl.get("event", "Alert"), "headline": tpl.get("headline", ""),
                     "description": tpl.get("description", ""), "instruction": tpl.get("instruction", ""),
                     "severity": tpl.get("severity", "Moderate"), "sender": "Server owner",
                     "sound": tpl.get("sound"), "tts": bool(tpl.get("tts", True))}
            return self.issue(alert, tpl.get("action", "crawl"),
                              max(1, int(tpl.get("minutes", 5))), source="Template")
        if u.path == "/sounds/assign":
            a = CFG.setdefault("sounds_assign", {})
            a.update({"hijack": v("snd_hijack"), "crawl": v("snd_crawl"),
                      "overlay": v("snd_overlay"), "manual": v("snd_manual"),
                      "test": v("snd_test"),
                      "sound_volume": float(v("snd_vol", "0.9") or 0.9),
                      "max_intro_sec": int(v("snd_max", "15") or 15)})
            save_config(CFG); STATE.note("sound assignments saved")
            return self.redirect("/sounds")
        if u.path == "/sounds/delete":
            p = sound_path(v("name"))
            if p and os.path.basename(p) not in ("attention.wav", "chime.wav", "beep.wav"):
                os.remove(p); STATE.note(f"sound deleted: {v('name')}")
            return self.redirect("/sounds")
        if u.path in ("/test", "/manual"):
            if u.path == "/test":
                action = v("action", "crawl")
                alert = {"event": "Required Weekly Test",
                         "headline": "This is a test of the Dillards Home Server Emergency Alert System. This is only a test.",
                         "description": ("The Dillards Home Server has issued a Required Weekly Test for the "
                                         "following area: Weld County, Colorado. This is a test of the Emergency "
                                         "Alert System. If this had been an actual emergency, the attention signal "
                                         "you just heard would have been followed by official information, news, "
                                         "or instructions. This test is conducted to make sure the alert system "
                                         "that serves this household is working properly, so that in a real "
                                         "emergency — severe weather, a public safety warning, or any urgent "
                                         "message carried on these channels — the alert would reach every "
                                         "television in the home. No action is required."),
                         "instruction": ("No action is required. This is only a test. Please do not call "
                                         "emergency services to ask about this test. If this had been an "
                                         "actual emergency, this message would have contained instructions "
                                         "for keeping you and your family safe. This concludes this test of "
                                         "the Dillards Home Server Emergency Alert System."),
                         "severity": "Severe", "sender": "Dillards Home Server"}
                minutes = 3
            else:
                action = v("action", "crawl")
                alert = {"event": v("event", "Emergency Alert"), "headline": v("headline"),
                         "description": v("description"), "instruction": v("instruction"),
                         "severity": v("severity", "Severe"), "sender": "Home alert (manual)",
                         "sound": v("sound") or None, "tts": "tts" in f}
                minutes = max(1, int(v("minutes", "5") or 5))
            return self.issue(alert, action, minutes,
                                source="Test" if u.path == "/test" else "Manual")
        if u.path == "/settings":
            CFG["threadfin"]["base_url"] = v("threadfin") or CFG["threadfin"]["base_url"]
            CFG["sources"]["poll_interval_sec"] = max(15, int(v("poll", "60") or 60))
            CFG["sources"]["nws_enabled"] = "nws" in f
            CFG["location"].update({
                "name": v("loc_name"), "lat": float(v("lat")), "lon": float(v("lon")),
                "same_codes": [x.strip() for x in v("same").split(",") if x.strip()],
                "zones": [x.strip() for x in v("zones").split(",") if x.strip()]})
            for s in ["Extreme", "Severe", "Moderate", "Minor", "Unknown"]:
                CFG["severity_actions"][s] = v("sev_" + s, "crawl")
            CFG["default_action"] = v("default_action", "crawl")
            rules = []
            for line in v("rules").splitlines():
                if "=" in line:
                    m, a = line.rsplit("=", 1)
                    if a.strip() in ACTION_RANK: rules.append({"match": m.strip(), "action": a.strip()})
            CFG["event_rules"] = rules
            CFG["presentation"].update({
                "encoder": v("encoder", "libx264"), "crawl_speed": int(v("crawl_speed", "120") or 120),
                "crawl_position": v("crawl_position", "bottom"), "bug_text": v("bug_text"),
                "bug_enabled": "bug" in f, "hijack_tts": "tts" in f})
            save_config(CFG)
            with STATE.lock: STATE.channels = {}
            STATE.note("settings saved")
            threading.Thread(target=poll_nws_once, daemon=True).start()
            return self.redirect("/settings")
        self.send_error(404)

def main():
    import shutil
    if not shutil.which("ffmpeg"):
        print("!! WARNING: ffmpeg is not installed. The web UI will run, but "
              "sounds, overlays and hijack video need ffmpeg.\n"
              "   Install it with:  sudo apt install ffmpeg python3-pil fonts-dejavu-core",
              flush=True)
    ensure_sounds()
    fetch_channels()
    threading.Thread(target=poller_loop, daemon=True).start()
    port = int(CFG["server"].get("port", 8090))
    srv = ThreadingHTTPServer((CFG["server"].get("host", "0.0.0.0"), port), Handler)
    print(f"EAS Bridge on http://0.0.0.0:{port}  —  playlist: /playlist.m3u", flush=True)
    srv.serve_forever()

if __name__ == "__main__":
    main()
