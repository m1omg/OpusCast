"""OpusCast sound processing: evening out the sound and an equalizer, done to the sound itself.

Video is copied unless the TV needs H.264 conversion. The optional sound filters run in ffmpeg:

  1. channels  - films with surround sound become stereo with the voices forward (the centre channel
                 louder than the effects), unless "keep surround" is on (a soundbar or receiver)
  2. cleanup   - a high-pass under the lowest bass, rumble that only uses up headroom
  3. equalizer - 10 bands, 31 Hz to 16 kHz, before the dynamics so they measure what is heard
  4. leveler   - looks a few seconds ahead and brings each scene to the same level: loud scenes
                 down, quiet ones up (not silence, not without limit), smoothly
  5. compressor- explosions and shots within a scene, faster than the leveler can be
  6. limiter   - look-ahead peak limiter, nothing ever clips

The TV's volume is the user's and is never touched. Standard library only; needs ffmpeg/ffprobe.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import threading

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
from opuscast_i18n import _  # noqa: E402

LEVELS = ("off", "light", "normal", "night")
BANDS = (31, 63, 125, 250, 500, 1000, 2000, 4000, 8000, 16000)  # Hz, an octave apart
EQ_RANGE = 12.0  # dB up or down per band

EQ_PRESETS = {  # name -> dB per band
    "flat": (0, 0, 0, 0, 0, 0, 0, 0, 0, 0),
    "dialogue": (-4, -3, -2, 0, 0, 1, 3, 3, 1, 0),
    "small": (-6, -6, -2, 2, 2, 1, 0, 0, 0, 0),
    "bass": (5, 4, 3, 1, 0, 0, 0, 0, 0, 0),
    "treble": (0, 0, 0, 0, 0, 0, 1, 3, 4, 4),
}

# leveler (dynaudnorm): frame (ms) and how many frames it smooths over (it looks half of them ahead),
# the most it turns a quiet scene up (times) and the level it brings scenes to (RMS, 0.1 = -20 dBFS);
# compressor: threshold (dBFS), ratio, attack and release (ms) and makeup (dB after it, so the
# presets sound about as loud as each other); centre: extra dB for the voices in the stereo downmix.
# Tuned on a test "film" (dialogue, a scene 17 dB louder, one 13 dB quieter, 30 dB between the
# loudest and quietest moments): Light leaves about 8 dB of that, Normal 3.5 dB, Night 1 dB; all three
# end up about as loud (-21 LUFS) and never over -1 dBFS.
DYNAMICS = {
    "light": {"frame": 250, "smooth": 21, "boost": 3, "rms": 0.08, "threshold": -14, "ratio": 2, "attack": 10,
              "release": 250, "makeup": 0, "centre": 0},
    "normal": {"frame": 250, "smooth": 21, "boost": 6, "rms": 0.1, "threshold": -18, "ratio": 3, "attack": 5,
               "release": 200, "makeup": 0, "centre": 0},
    "night": {"frame": 200, "smooth": 15, "boost": 8, "rms": 0.12, "threshold": -22, "ratio": 4, "attack": 3,
              "release": 150, "makeup": 2.5, "centre": 2},
}
# the desktop is live: nothing may look ahead (a leveler holding the sound back half a second made ffmpeg
# hold the pictures too, and the TV got them in fits). Instead a slow, linked compressor rides the level
# (threshold dBFS, ratio, attack and release ms, makeup dB) before the fast one. Same test film: Light
# leaves about 9 dB, Normal 3, Night 1.5, about as loud as the files, with no delay at all.
LIVE_LEVELER = {
    "light": (-35, 4, 300, 2500, 12),
    "normal": (-40, 8, 300, 2500, 18),
    "night": (-45, 10, 200, 2000, 22),
}
CEILING = -1.0  # dBFS the limiter holds the peaks under


def have_ffmpeg():
    return shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


def have_x264():
    """Some distributions ship ffmpeg without the libx264 encoder."""
    try:
        result = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True,
                                timeout=5, **_no_window())
        return b"libx264" in result.stdout.split()
    except (OSError, subprocess.SubprocessError):
        return False


def preset_names():
    """{key: name to show} for the equalizer presets, in order; 'custom' is the user's own."""
    return {"flat": _("Flat"), "dialogue": _("Clear voices"), "small": _("Small TV speakers"),
            "bass": _("More bass"), "treble": _("More treble"), "custom": _("Custom")}


def level_names():
    return {"off": _("Off"), "light": _("Light"), "normal": _("Normal"), "night": _("Night")}


def _clamp_gain(v):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return 0.0
    return round(max(-EQ_RANGE, min(EQ_RANGE, v)), 1)


class Sound:
    """What to do to the sound: even (one of LEVELS), eq (dB per band) and keep_surround."""

    __slots__ = ("even", "eq", "keep_surround")

    def __init__(self, even="off", eq=None, keep_surround=False):
        self.even = even if even in LEVELS else "off"
        gains = list(eq or ())[:len(BANDS)]
        self.eq = tuple(_clamp_gain(g) for g in gains + [0] * (len(BANDS) - len(gains)))
        self.keep_surround = bool(keep_surround)

    def __eq__(self, other):
        return isinstance(other, Sound) and self.key() == other.key()

    def __hash__(self):
        return hash(self.key())

    def __repr__(self):
        return f"Sound({self.even!r}, eq={self.eq!r}, keep_surround={self.keep_surround})"

    @property
    def active(self):
        """Is there anything to do? If not, the file goes to the TV as it is."""
        return self.even != "off" or any(self.eq)

    def key(self):
        return f"{self.even}|{','.join(f'{g:g}' for g in self.eq)}|{int(self.keep_surround)}"

    def eq_preset(self):
        """The preset these gains are, or 'custom'."""
        for name, gains in EQ_PRESETS.items():
            if tuple(float(g) for g in gains) == self.eq:
                return name
        return "custom"

    @classmethod
    def from_config(cls, cfg):
        """The settings saved in the config; the earlier on/off switch (true) is 'normal' now."""
        even = cfg.get("even_sound")
        even = "normal" if even is True else even if even in LEVELS else "off"
        eq = cfg.get("eq") if isinstance(cfg.get("eq"), dict) else {}
        gains = eq.get("gains")
        if not gains and eq.get("preset") in EQ_PRESETS:
            gains = EQ_PRESETS[eq["preset"]]
        return cls(even, gains, cfg.get("keep_surround", False))

    def to_config(self, cfg):
        cfg["even_sound"] = self.even
        cfg["eq"] = {"preset": self.eq_preset(), "gains": list(self.eq)}
        cfg["keep_surround"] = self.keep_surround
        return cfg


def parse_eq(text):
    """--eq: a preset name or ten dB values separated by commas. Raises ValueError."""
    text = (text or "").strip().lower()
    if text in EQ_PRESETS:
        return EQ_PRESETS[text]
    parts = [p for p in re.split(r"[,\s]+", text) if p]
    if len(parts) != len(BANDS):
        raise ValueError(text)
    return tuple(float(p) for p in parts)


# ---------------------------------------------------------------- the filter chain

# channel names in ffmpeg's order for the layouts films come in
LAYOUTS = {
    "mono": ("FC",), "stereo": ("FL", "FR"), "2.1": ("FL", "FR", "LFE"), "3.0": ("FL", "FR", "FC"),
    "3.0(back)": ("FL", "FR", "BC"), "3.1": ("FL", "FR", "FC", "LFE"), "4.0": ("FL", "FR", "FC", "BC"),
    "quad": ("FL", "FR", "BL", "BR"), "quad(side)": ("FL", "FR", "SL", "SR"),
    "4.1": ("FL", "FR", "FC", "LFE", "BC"), "5.0": ("FL", "FR", "FC", "BL", "BR"),
    "5.0(side)": ("FL", "FR", "FC", "SL", "SR"), "5.1": ("FL", "FR", "FC", "LFE", "BL", "BR"),
    "5.1(side)": ("FL", "FR", "FC", "LFE", "SL", "SR"), "6.0": ("FL", "FR", "FC", "BC", "SL", "SR"),
    "6.1": ("FL", "FR", "FC", "LFE", "BC", "SL", "SR"), "7.0": ("FL", "FR", "FC", "BL", "BR", "SL", "SR"),
    "7.1": ("FL", "FR", "FC", "LFE", "BL", "BR", "SL", "SR"),
    "7.1(wide)": ("FL", "FR", "FC", "LFE", "BL", "BR", "FLC", "FRC"),
    "7.1(wide-side)": ("FL", "FR", "FC", "LFE", "FLC", "FRC", "SL", "SR"),
}


def _g(x):
    return f"{x:.3f}".rstrip("0").rstrip(".")


def downmix(layout, centre_db=0.0):
    """A pan filter making stereo with the voices forward: the centre 3 dB over the front speakers,
    the surrounds 3 dB under them, no LFE (TV speakers can't play it). None if the layout is unknown."""
    chans = LAYOUTS.get(layout)
    if not chans:
        return None
    c = 0.707 * 10 ** (centre_db / 20)
    sides = {"L": [ch for ch in chans if ch in ("BL", "SL")], "R": [ch for ch in chans if ch in ("BR", "SR")]}
    wides = {"L": "FLC" if "FLC" in chans else None, "R": "FRC" if "FRC" in chans else None}
    out = []
    for s in ("L", "R"):
        terms = []
        if "FC" in chans:
            terms.append(f"{_g(c)}*FC")
        if f"F{s}" in chans:
            terms.append(f"0.5*F{s}")
        if wides[s]:
            terms.append(f"0.4*{wides[s]}")
        for ch in sides[s]:
            terms.append(f"{_g(0.35 / len(sides[s]))}*{ch}")
        if "BC" in chans:
            terms.append("0.25*BC")
        out.append(f"F{s}=" + "+".join(terms))
    return "pan=stereo|" + "|".join(out)


def _db(x):
    return 10 ** (x / 20)


def equalizer(gains):
    """One octave-wide peaking band for each band that isn't 0 dB (the top one a high shelf, the bottom
    a low shelf, so the ends don't ring)."""
    parts = []
    for i, (f, g) in enumerate(zip(BANDS, gains)):
        if not g:
            continue
        if i == 0:
            parts.append(f"lowshelf=f={f * 1.4:g}:t=s:w=0.7:g={g:g}")
        elif i == len(BANDS) - 1:
            parts.append(f"highshelf=f={f / 1.4:g}:t=s:w=0.7:g={g:g}")
        else:
            parts.append(f"equalizer=f={f}:t=o:w=1:g={g:g}")
    return parts


def output_channels(sound, channels, layout):
    """How many channels go to the TV: 2 (or 1 for mono), or up to 6 with keep_surround."""
    if channels <= 2:
        return max(1, channels)
    return min(6, channels) if sound.keep_surround else 2


def build_chain(sound, channels=2, layout="stereo", live=False):
    """The ffmpeg -af graph for this sound. live: for the desktop, where nothing may hold the sound back
    (the limiter's 5 ms aside)."""
    parts = []
    dyn = DYNAMICS.get(sound.even)
    out_ch = output_channels(sound, channels, layout)
    if channels > 2 and out_ch == 2:
        mix = downmix(layout, dyn["centre"] if dyn else 0.0)
        parts.append(mix or "aformat=channel_layouts=stereo")
    elif channels > 6 and out_ch == 6:
        parts.append("aformat=channel_layouts=5.1")
    parts.append("highpass=f=35:p=2")
    parts += equalizer(sound.eq)
    if dyn and live:
        threshold, ratio, attack, release, makeup = LIVE_LEVELER[sound.even]
        parts.append(f"acompressor=threshold={_db(threshold):.4f}:ratio={ratio}:attack={attack}:release={release}:"
                     f"knee=6:detection=rms:link=maximum:makeup={_db(makeup):.3f}")
    elif dyn:
        parts.append(f"dynaudnorm=f={dyn['frame']}:g={dyn['smooth']}:p=0.9:m={dyn['boost']}:r={dyn['rms']}")
    if dyn:
        parts.append(f"acompressor=threshold={_db(dyn['threshold']):.4f}:ratio={dyn['ratio']}:"
                     f"attack={dyn['attack']}:release={dyn['release']}:knee=2.8:detection=rms:link=maximum:"
                     f"makeup={_db(dyn['makeup']):.3f}")
    parts.append(f"alimiter=limit={_db(CEILING):.4f}:attack=5:release=60:level=false")
    if not live:
        parts.append("aresample=48000")
    return ",".join(parts)


def audio_codec(out_channels):
    """ffmpeg encoder arguments: AAC for stereo, AC-3 (what soundbars take over ARC) for surround."""
    if out_channels > 2:
        return ["-c:a", "ac3", "-b:a", "640k", "-ac", str(out_channels)]
    return ["-c:a", "aac", "-b:a", "256k" if out_channels == 2 else "128k", "-ac", str(out_channels)]


# ---------------------------------------------------------------- what's in a file

_probe_cache = {}
_probe_lock = threading.Lock()

# video that MPEG-TS carries and TVs play from it; VP9 and AV1 go into Matroska instead
TS_VIDEO = ("h264", "hevc", "mpeg2video", "mpeg1video")
MKV_VIDEO = ("vp9", "av1", "vp8")


def _no_window():
    return {"creationflags": 0x08000000} if sys.platform == "win32" else {}


def probe(path):
    """{'video': codec or None, 'audio': [{'index', 'codec', 'channels', 'layout'}], 'duration': s or None,
    'start': s} for a file, None if ffprobe can't read it. Cached per file version."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    key = (path, st.st_size, st.st_mtime_ns)
    with _probe_lock:
        if key in _probe_cache:
            return _probe_cache[key]
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                              "format=duration,start_time:stream=index,codec_type,codec_name,channels,"
                              "channel_layout:stream_disposition=attached_pic", "-of", "json", path],
                             capture_output=True, text=True, timeout=30, **_no_window()).stdout
        data = json.loads(out or "{}")
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    info = {"video": None, "audio": [], "duration": None, "start": 0.0}
    for s in data.get("streams", []):
        if s.get("codec_type") == "video" and info["video"] is None \
                and not (s.get("disposition") or {}).get("attached_pic"):
            info["video"] = s.get("codec_name")
        elif s.get("codec_type") == "audio":
            info["audio"].append({"index": s.get("index"), "codec": s.get("codec_name"),
                                  "channels": int(s.get("channels") or 2),
                                  "layout": s.get("channel_layout") or ""})
    fmt = data.get("format") or {}
    for k, name in (("duration", "duration"), ("start", "start_time")):
        try:
            info[k] = float(fmt.get(name))
        except (TypeError, ValueError):
            pass
    with _probe_lock:
        _probe_cache[key] = info
    return info


def container_for(info, accepts=None):
    """('mpegts' or 'matroska', MIME) the processed video goes to the TV in, None if it can't be done
    (no sound to process, or a picture format that only plays in its own container). accepts(mime):
    the TV's answer to "do you play this?" (True / False / None)."""
    if not info or not info["audio"] or not info["video"]:
        return None
    if info["video"] in TS_VIDEO:
        return "mpegts", "video/mpeg"
    if info["video"] in MKV_VIDEO and (accepts is None or accepts("video/x-matroska") is not False):
        return "matroska", "video/x-matroska"
    return None


def keyframe_at_or_before(path, t, info=None):
    """The time (seconds from the start, as -ss counts) of the last keyframe at or before t, so the
    picture and the TV's clock (and the subtitles going by it) start at the same moment. t if unknown."""
    if t <= 0.5:
        return 0.0
    start = (info or {}).get("start") or 0.0
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "V:0", "-skip_frame", "nokey",
                              "-show_entries", "frame=pts_time,pkt_dts_time", "-of", "csv=p=0",
                              "-read_intervals", f"{start + max(0.0, t - 20):.3f}%{start + t + 0.05:.3f}", path],
                             capture_output=True, text=True, timeout=10, **_no_window()).stdout
    except (OSError, subprocess.SubprocessError):
        return t
    best = None
    for line in out.splitlines():
        for field in line.split(","):
            try:
                v = float(field) - start
            except ValueError:
                continue
            if v <= t + 0.05 and (best is None or v > best):
                best = v
            break
    return max(0.0, best) if best is not None else t


def stream_command(path, info, sound, start=0.0, container="mpegts", track=0):
    """ffmpeg arguments for the video with its sound processed, from start seconds on, to stdout."""
    a = info["audio"][min(track, len(info["audio"]) - 1)]
    out_ch = output_channels(sound, a["channels"], a["layout"])
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-v", "error"]
    if start > 0:
        cmd += ["-ss", f"{start:.3f}"]
    video = ["-c:v", "copy"]
    if info.get("transcode_h264"):
        video = ["-c:v", "libx264", "-preset", "veryfast", "-threads", "4", "-pix_fmt", "yuv420p",
                 "-crf", "20", "-g", "48"]
    cmd += ["-i", path, "-map", "0:V:0", "-map", f"0:{a['index']}", *video,
            *audio_codec(out_ch), "-ar", "48000",
            "-sn", "-dn", "-max_muxing_queue_size", "4096", "-max_interleave_delta", "0"]
    if sound.active:
        cmd += ["-af", build_chain(sound, a["channels"], a["layout"])]
    if container == "mpegts":
        cmd += ["-muxdelay", "0", "-muxpreload", "0", "-f", "mpegts", "pipe:1"]
    else:
        cmd += ["-f", "matroska", "-live", "1", "pipe:1"]
    return cmd


class Stream:
    """One run of ffmpeg for one request of the TV: read() its output as the TV takes it (ffmpeg waits
    while the TV's buffer is full), close() when the TV hangs up."""

    def __init__(self, cmd):
        kw = _no_window()
        if sys.platform == "win32":
            kw["creationflags"] = 0x08004000  # no console window, below normal priority
        elif shutil.which("nice"):
            cmd = ["nice", "-n", "5", *cmd]
        self.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, bufsize=0, **kw)
        self.errors = []
        threading.Thread(target=self._read_errors, daemon=True, name="opuscast-sound-log").start()

    def _read_errors(self):
        for line in self.proc.stderr:
            self.errors = (self.errors + [line.decode(errors="replace").strip()])[-5:]

    def read(self, n=128 << 10):
        """Up to n bytes; b"" at the end."""
        return self.proc.stdout.read(n)

    def close(self):
        if self.proc.poll() is None:
            try:
                self.proc.kill()
            except OSError:
                pass
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        for f in (self.proc.stdout, self.proc.stderr):
            try:
                f.close()
            except OSError:
                pass


# ---------------------------------------------------------------- songs

def song_command(path, sound, out):
    """ffmpeg arguments for a song with its sound processed, to an MP3 file (songs are short: the
    whole song is done before it plays, so the TV can seek in it as in any file)."""
    info = probe(path) or {"audio": [{"index": 0, "channels": 2, "layout": "stereo"}]}
    a = (info["audio"] or [{"index": 0, "channels": 2, "layout": "stereo"}])[0]
    music = Sound(sound.even, sound.eq, False)  # MP3 is stereo
    chain = build_chain(music, a["channels"], a["layout"]) + ",aresample=44100"
    return ["ffmpeg", "-v", "error", "-nostdin", "-y", "-i", path, "-map", f"0:{a['index']}", "-vn",
            "-af", chain, "-c:a", "libmp3lame", "-b:a", "320k", "-ac", "2", "-ar", "44100", "-f", "mp3", out]
