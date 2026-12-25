"""End-to-end check of the command-line OpusCast against a fake TV (tests/faketv.py), on any system
with Python and ffmpeg:  python tests/smoke.py [--desktop]

Songs (one in a format this TV doesn't list, so it's converted), a photo slideshow, OpusCast among the
TV's sources and, with --desktop, casting the screen: the TV leaves it and comes back (from its sources,
and with Enter). Exit status 0 when the TV got what it should have."""
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, ROOT)
from faketv import FakeTV  # noqa: E402

import opuscast_core as core  # noqa: E402

failures = []


def check(ok, what):
    print(("  ok    " if ok else "  FAIL  ") + what, flush=True)
    if not ok:
        failures.append(what)


def ffmpeg(*args):
    subprocess.run(["ffmpeg", "-v", "error", "-y", *args], check=True)


def run_cli(env, args, seconds=None):
    """The CLI until it ends (or, for what runs forever, for seconds)."""
    proc = subprocess.Popen([sys.executable, os.path.join(ROOT, "opuscast"), *args], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                            errors="replace")
    try:
        out, _err = proc.communicate(timeout=seconds or 120)
    except subprocess.TimeoutExpired:
        proc.terminate()
        out, _err = proc.communicate(timeout=15)
    print("    | " + "\n    | ".join(out.strip().splitlines()[-8:]), flush=True)
    return proc.returncode, out


class Cli:
    """The command line running in the background: its output as it comes, Enter on its keyboard."""

    def __init__(self, env, args):
        env = {k: v for k, v in env.items() if k != "PYTHONUNBUFFERED"}  # it has to show its lines by itself
        self.proc = subprocess.Popen([sys.executable, os.path.join(ROOT, "opuscast"), *args], env=env,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     text=True, encoding="utf-8", errors="replace", bufsize=1)
        self.lines = []
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for line in self.proc.stdout:
            self.lines.append(line.rstrip("\n"))

    def wait_for(self, text, timeout, after=0):
        """True once a line (from line number after on) contains text."""
        end = time.time() + timeout
        while time.time() < end:
            if any(text in line for line in self.lines[after:]):
                return True
            if self.proc.poll() is not None:
                time.sleep(0.3)
                return any(text in line for line in self.lines[after:])
            time.sleep(0.2)
        return False

    def enter(self):
        self.proc.stdin.write("\n")
        self.proc.stdin.flush()

    def stop(self):
        if self.proc.poll() is None:
            self.proc.terminate()
        try:
            self.proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        print("    | " + "\n    | ".join(self.lines[-12:]), flush=True)
        return "\n".join(self.lines)


def fallback_location(tv):
    """Where OpusCast's media server is on this PC, for a TV whose search nobody answers (port 1900 can be
    taken by the system's own SSDP service)."""
    port = next((d["port"] for d in tv.served_from if d.get("port")), core.DEFAULT_PORT)
    return f"http://127.0.0.1:{port}/dms/{core.source_uuid()}/description.xml"


def tv_source_checks(tv):
    """OpusCast among the TV's sources, without screen capture: a synthetic live stream, the fake TV
    finding the media server, browsing it and playing what it lists; another device seeing nothing."""
    print("tv source", flush=True)
    live = core.LiveStream()
    enc = subprocess.Popen(["ffmpeg", "-v", "error", "-re", "-f", "lavfi", "-i", "testsrc2=s=640x360:r=25",
                            "-c:v", "mpeg2video", "-g", "12", "-b:v", "2M", "-f", "mpegts", "pipe:1"],
                           stdout=subprocess.PIPE)

    def pump():
        for chunk in iter(lambda: enc.stdout.read(4096), b""):
            live.feed(chunk)
    threading.Thread(target=pump, daemon=True).start()
    server = core.MediaServer()
    try:
        check(live.wait_started(15), "a live stream to share")
        media = server.publish(live=live, title="Desktop")
        source = core.TVSource(server, "127.0.0.1", media)
        tv.served_from = [{"port": server.port}]
        seen = tv.pick_from_sources(fallback=fallback_location(tv))
        if seen["found_by"] == "address":
            print("  note  the search wasn't answered here (port 1900 taken?) - TVs still hear OpusCast's "
                  "announcements", flush=True)
        check(seen["name"] == source.name, f"the TV found “{source.name}” among its sources ({seen['found_by']})")
        check(seen["items"] == ["Desktop"], f"its folder lists the desktop ({seen['items']})")
        check(seen["played"], "the TV played the desktop from there (MPEG-TS)")
        check(live.watched(), "OpusCast sees the TV watching")
        tv.leave()
        end = time.time() + 8
        while time.time() < end and live.watched():
            time.sleep(0.2)
        check(not live.watched(), "... and sees it leave")
        try:
            stranger = core.TVSource(server, "127.0.0.2", media)  # requests from 127.0.0.1 aren't that TV's
        except OSError:
            stranger = None
        if stranger is not None:
            source.close()
            seen = tv.pick_from_sources(fallback=stranger.location, timeout=1.0)
            check(seen["name"] == stranger.name and seen["items"] == [], "another device sees an empty folder")
            stranger.close()
        source.close()
        try:
            urllib.request.urlopen(source.location, timeout=3)
            gone = False
        except urllib.error.HTTPError as e:
            gone = e.code == 404
        except OSError:
            gone = True
        check(gone, "when sharing ends, OpusCast is gone from the TV's sources")
    finally:
        enc.kill()
        server.close()
    # the decisions behind it, on a made-up timeline
    media = {"url_path": "/media/x.ts", "live": None}
    watch, events = core.ShareWatch(media, bring_back=True), []
    for t, state in ((0, "PLAYING"), (60, "STOPPED"), (63, "STOPPED"), (66, "PLAYING"), (70, "STOPPED"),
                     (73, "STOPPED"), (1900, "STOPPED")):
        ev = watch.update(state, "http://pc/media/x.ts", now=t)
        if ev:
            events.append(ev)
    check(events == ["shown", "send", "back", "left", "idle"],
          f"left by mistake: brought back; left again at once: stays off; 30 min unwatched: stops ({events})")


def desktop_checks(env, tv):
    """Casting the screen; the TV leaves it, picks it from its sources, leaves again, Enter brings it back."""
    print("desktop", flush=True)
    before, sets = len(tv.fetched), len(tv.didl)
    cli = Cli(env, ["--desktop", "--size", "720"])
    started = cli.wait_for("Showing the desktop", 60)
    if not started or any("Screen Recording" in line for line in cli.lines):
        out = cli.stop()
        if "Screen Recording" in out:
            print("  skip  macOS hasn't allowed screen recording on this machine (expected on CI)", flush=True)
        else:
            check(False, "the TV got a live MPEG-TS stream of the screen")
        return
    end = time.time() + 20
    while time.time() < end and not any("ts" in f for f in tv.fetched[before:]):
        time.sleep(0.2)
    live = [f for f in tv.fetched[before:] if "ts" in f]
    check(bool(live) and live[0]["ts"], "the TV got a live MPEG-TS stream of the screen")
    hint = cli.wait_for("in the TV's sources to go back", 5)
    check(hint, "OpusCast says how to come back from the TV")
    tv.served_from = [{"port": int(d["url"].split(":")[2].split("/")[0])} for d in tv.didl[sets:] if d.get("url")]

    n = len(cli.lines)
    tv.leave()
    check(cli.wait_for("The TV left the desktop", 15, n) and cli.proc.poll() is None,
          "the TV left it: still shared, and OpusCast says so")
    n = len(cli.lines)
    seen = tv.pick_from_sources(fallback=fallback_location(tv))
    check(seen["played"], f"the TV picked “{seen['name']}” from its sources and shows the desktop again "
                          f"({seen['found_by']})")
    check(cli.wait_for("Back on the TV", 10, n), "OpusCast noticed it's back on the TV")

    n = len(cli.lines)
    tv.leave()
    check(cli.wait_for("The TV left the desktop", 15, n), "left again")
    n, sets = len(cli.lines), len(tv.didl)
    cli.enter()
    check(cli.wait_for("Back on the TV", 20, n) and len(tv.didl) > sets and tv.didl[-1]["mime"] in ("video/mpeg",),
          "Enter sent it to the TV again, and it's back")
    cli.stop()


def loudness(cmd_or_path, seconds=None):
    """Short-term loudness (LUFS) every 0.1 s and the true peak (dBFS) of a file, or of what an ffmpeg
    command writes."""
    meter = ["ffmpeg", "-nostats", "-hide_banner", "-i", "-" if isinstance(cmd_or_path, list) else cmd_or_path,
             "-map", "0:a:0", "-af", "aresample=48000,ebur128=peak=true:framelog=info", "-f", "null", "-"]
    src = subprocess.Popen(cmd_or_path, stdout=subprocess.PIPE) if isinstance(cmd_or_path, list) else None
    out = subprocess.run(meter, stdin=src.stdout if src else None, capture_output=True, text=True).stderr
    if src:
        src.wait()
    values = [(float(t), float(v)) for t, v in re.findall(r"t:\s*([0-9.]+)\s.*?S:\s*(-?[0-9.]+)", out)]
    peaks = re.findall(r"Peak:\s*(-?[0-9.]+)", out)
    return values, float(peaks[-1]) if peaks else None


def average(values, lo, hi):
    v = [x for t, x in values if lo <= t < hi]
    return sum(v) / len(v) if v else float("nan")


def streams(cmd):
    """codec[,channels] of each stream in what an ffmpeg command writes."""
    data = subprocess.run(cmd, capture_output=True).stdout
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_name,channels", "-of", "json", "-"],
                         input=data, capture_output=True).stdout
    return [",".join(str(x[k]) for k in ("codec_name", "channels") if k in x)
            for x in json.loads(out or b"{}").get("streams", [])]


def samsung_checks():
    from unittest.mock import Mock, patch
    import opuscast_sound as snd

    host = "192.0.2.10"
    arp = {host: "a", "192.0.2.11": "b", "192.0.2.12": "c"}
    vendors = {"a": "Samsung Electronics", "b": "Other", "c": "Samsung"}
    desc = {"host": host, "services": {"AVTransport": {}}}
    with patch.object(core, "_describe", return_value=desc) as describe:
        found = core._samsung_renderers(arp, vendors, {"192.0.2.12"})
        check(found == [desc] and describe.call_count == 1 and
              describe.call_args[0][0] == "http://192.0.2.10:9197/dmr",
              "direct discovery only checks missing Samsung renderers")
    with patch.object(core, "_describe", side_effect=TimeoutError):
        check(not core._samsung_renderers(arp, vendors, set()), "offline Samsung devices are skipped")

    tv = Mock(manufacturer="Samsung Electronics", model="QE65Q85RATXXH")
    with patch.object(core.time, "sleep"):
        tv.play.side_effect = [core.TVError("locked", 705), None]
        tv.state.return_value = "TRANSITIONING"
        core.play(tv)
        check(tv.play.call_count == 2, "retry Play after a temporary transport lock")
        tv.play.reset_mock()
        tv.play.side_effect = core.TVError("locked", 705)
        tv.state.return_value = "PLAYING"
        core.play(tv)
        check(tv.play.call_count == 1, "leave a playing TV alone")
        tv.state.return_value = "STOPPED"
        try:
            core.play(tv, tries=2)
        except core.TVError as error:
            check(error.code == 705 and tv.play.call_count == 3, "persistent lock reported after two tries")
        else:
            check(False, "persistent transport lock silently ignored")

    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "movie.AVI")
        ffmpeg("-f", "lavfi", "-i", "testsrc2=s=320x240:r=25:d=2", "-f", "lavfi", "-i",
               "anullsrc=r=48000:cl=stereo", "-shortest", "-c:v", "mpeg4", "-c:a", "ac3", path)
        proc, why = core.prepare_sound(path, None, tv)
        check(proc and not why and proc["mime"] == "video/mpeg", "Q85R conversion with sound effects off")
        if proc:
            cmd = snd.stream_command(path, proc["info"], proc["sound"])
            check("-af" not in cmd and streams(cmd) == ["h264", "aac,2"], "AVI to H.264 and AAC stereo")
        with patch.object(snd, "have_x264", return_value=False):
            check(core.prepare_sound(path, None, tv) == (None, None), "no conversion without libx264")
        tv.model = "Other"
        check(core.prepare_sound(path, None, tv) == (None, None), "other models keep original AVI")


def processing_checks(media):
    """The sound processing itself: a clip with a scene 18 dB louder than the rest."""
    import opuscast_sound as snd
    clip = os.path.join(media, "loud scene.mp4")
    ffmpeg("-f", "lavfi", "-i", "testsrc2=s=320x240:r=25:d=20", "-f", "lavfi",
           "-i", "anoisesrc=c=pink:r=48000:d=20:a=0.3", "-af",
           "bandpass=f=1000:w=1.5:t=o,volume='if(between(t,8,12),8,1)':eval=frame,aformat=channel_layouts=5.1",
           "-c:v", "libx264", "-g", "50", "-pix_fmt", "yuv420p", "-c:a", "ac3", "-shortest", clip)
    info = snd.probe(clip)
    check(info and info["video"] == "h264" and info["audio"][0]["channels"] == 6 and 19 < info["duration"] < 21,
          "ffprobe reads the clip: H.264 and 5.1 sound, 20 s")
    check(snd.container_for(info) == ("mpegts", "video/mpeg"), "H.264 goes out in MPEG-TS")
    before, _peak = loudness(clip)
    jump = average(before, 9, 12) - average(before, 3, 7)
    for level, most in (("light", 9), ("normal", 5), ("night", 3)):
        after, peak = loudness(snd.stream_command(clip, info, snd.Sound(level), container="mpegts"))
        left = average(after, 9, 12) - average(after, 3, 7)
        check(abs(left) <= most and peak <= -0.9,
              f"{level}: the loud scene {jump:.1f} dB over the rest before, {left:.1f} dB after; peak {peak} dBFS")
    out = streams(snd.stream_command(clip, info, snd.Sound("normal")))
    check(out == ["h264", "aac,2"], f"the picture copied, the sound AAC stereo with voices forward ({out})")
    out = streams(snd.stream_command(clip, info, snd.Sound("normal", keep_surround=True)))
    check(out == ["h264", "ac3,6"], f"keep surround: AC-3 5.1 ({out})")
    for gains in snd.EQ_PRESETS.values():
        r = subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "anoisesrc=d=1", "-af",
                            snd.build_chain(snd.Sound("off", gains)), "-f", "null", "-"], capture_output=True)
        if r.returncode:
            break
    check(r.returncode == 0, "every equalizer preset is a filter ffmpeg takes")
    live = [snd.build_chain(snd.Sound(level), live=True) for level in ("light", "normal", "night")]
    check(not any("dynaudnorm" in c for c in live),
          "the desktop's sound isn't held back (a leveler looking ahead made ffmpeg hold the pictures too)")
    s = snd.Sound.from_config({"even_sound": True})
    check(s.even == "normal" and not any(s.eq), "the earlier on/off setting is Normal now")
    return clip


def serving_checks(tv, clip):
    """A processed video from the media server: time seeks (DLNA TimeSeekRange), a start part-way
    through with subtitles to match, and seeking a TV that doesn't fetch it again."""
    server = core.MediaServer(port=8840)
    srt = b"1\n00:00:02,000 --> 00:00:04,000\nfirst\n\n2\n00:00:12,500 --> 00:00:14,000\nlater\n"
    processed, why = core.prepare_sound(clip, core.sound.Sound("night"))
    item = server.publish(clip, srt, processed=processed)
    url = f"http://127.0.0.1:{server.port}{item['url_path']}"
    req = urllib.request.Request(url, headers={"TimeSeekRange.dlna.org": "npt=9.5-",
                                               "getAvailableSeekRange.dlna.org": "1"})
    with urllib.request.urlopen(req, timeout=20) as r:
        answer, body = r.headers.get("TimeSeekRange.dlna.org"), r.read()
    check(answer and answer.startswith("npt=0:00:08.000-"), f"a time seek starts on the keyframe before it ({answer})")
    with tempfile.NamedTemporaryFile(suffix=".ts", delete=False) as f:
        f.write(body)
    got = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", f.name],
                         capture_output=True, text=True).stdout.strip()
    os.remove(f.name)
    got = float(got) if got.replace(".", "", 1).isdigit() else 0.0
    check(11 < got < 13.5, f"and goes on from there to the end ({got:.1f} s)")
    with urllib.request.urlopen(f"http://127.0.0.1:{server.port}{item['sub_path']}?oc_t=10", timeout=5) as r:
        shifted = r.read()
    check(shifted.startswith(b"1\n00:00:02,500 --> 00:00:04,000\nlater"),
          "subtitles for a video sent from 10 s: times shifted, what's over left out")

    dev = core.TV.from_location(tv.location)
    core.play_media(dev, server, item, start_at=9)
    sent = tv.didl[-1]
    check("oc_t=8" in sent["url"] and "DLNA.ORG_OP=10" in sent["protocolInfo"],
          f"resuming at 9 s sends it from the keyframe at 8 s ({sent['url'].rsplit('/', 1)[-1]})")
    time.sleep(1.5)
    pos = dev.position()[0]
    check(pos is not None and 8 <= pos <= 11, f"the TV's position counts from there ({pos})")
    n = len(tv.didl)
    dev.seek(15)  # this TV turns down REL_TIME seeks and doesn't fetch the video again
    check(len(tv.didl) > n and "oc_t=14" in tv.didl[-1]["url"],
          f"a seek the TV doesn't do sends it again from there ({tv.didl[-1]['url'].rsplit('/', 1)[-1]})")
    check(not tv.volumes, "the TV's volume was never touched")
    tv.leave()
    server.close()


def even_sound_checks(env, tv, media, clip):
    """opuscast --even-sound: the video with its sound processed, the TV's volume left alone; songs too."""
    tv.volumes = []
    threading.Timer(12, tv.leave).start()  # the video's end
    code, out = run_cli(env, ["--even-sound", "night", "--eq", "dialogue", clip], seconds=60)
    sent = tv.didl[-1]
    check(code == 0 and "Sound: evened out (Night)" in out, "the command evened out the sound")
    check(sent["url"].endswith(".ts") and "DLNA.ORG_OP=10" in sent["protocolInfo"],
          "the TV got an MPEG-TS it seeks in by time")
    check(any(f.get("kind") == "processed" and f.get("ts") and f.get("bytes", 0) > 100000 for f in tv.fetched),
          "the TV could fetch it")
    check(not tv.volumes, "the TV's volume was never touched")
    before = len(tv.didl)
    code, _out = run_cli(env, ["--even-sound", os.path.join(media, "01 one.mp3"), os.path.join(media, "02 two.opus")])
    songs = [d for d in tv.didl[before:] if d["class"].endswith("musicTrack")]
    check(code == 0 and len(songs) == 2 and all(d["mime"] == "audio/mpeg" for d in songs),
          "songs: both evened out (into MP3s) and played")


def main():
    work = tempfile.mkdtemp(prefix="opuscast-smoke-")
    media = os.path.join(work, "media")
    os.makedirs(media)
    ffmpeg("-f", "lavfi", "-i", "testsrc2=s=320x320", "-frames:v", "1", os.path.join(media, "cover.jpg"))
    ffmpeg("-f", "lavfi", "-i", "sine=f=440:d=4", "-c:a", "libmp3lame", "-metadata", "title=Song One",
           "-metadata", "artist=Smoke", "-metadata", "album=Test", os.path.join(media, "01 one.mp3"))
    ffmpeg("-f", "lavfi", "-i", "sine=f=660:d=4", "-c:a", "libopus", "-metadata", "title=Song Two",
           os.path.join(media, "02 two.opus"))
    ffmpeg("-f", "lavfi", "-i", "testsrc2=s=800x600", "-frames:v", "1", os.path.join(media, "photo1.png"))
    ffmpeg("-f", "lavfi", "-i", "testsrc2=s=1024x768", "-frames:v", "1", os.path.join(media, "photo2.jpg"))

    tv = FakeTV(song_seconds=3)
    cfg = os.path.join(work, "config")
    os.makedirs(os.path.join(cfg, "opuscast"))
    with open(os.path.join(cfg, "opuscast", "config.json"), "w") as f:
        json.dump({"tv": {"location": tv.location, "name": "Fake TV"}}, f)
    env = dict(os.environ, XDG_CONFIG_HOME=cfg, XDG_CACHE_HOME=os.path.join(work, "cache"), OPUSCAST_LANG="en",
               PYTHONIOENCODING="utf-8")

    print("songs", flush=True)
    code, _out = run_cli(env, [os.path.join(media, "01 one.mp3"), os.path.join(media, "02 two.opus")])
    songs = [d for d in tv.didl if d["class"].endswith("musicTrack")]
    check(code == 0, "the command finished")
    check(len(songs) == 2, "both songs went to the TV, one after the other")
    check(songs[:1] and songs[0]["artist"] == "Smoke" and songs[0]["cover"], "title, artist and cover went along")
    check(len(songs) > 1 and songs[1]["mime"] == "audio/mpeg", "the Opus song was converted to MP3 for this TV")
    check(any(f.get("type") == "audio/mpeg" and f.get("bytes", 0) > 10000 for f in tv.fetched),
          "the TV could fetch the songs")

    print("photos", flush=True)
    before = len(tv.didl)
    run_cli(env, ["--every", "2", os.path.join(media, "photo1.png"), os.path.join(media, "photo2.jpg")], seconds=7)
    photos = [d for d in tv.didl[before:] if d["class"].endswith("photo")]
    check(len(photos) >= 2, "the slideshow moved on")
    check(all(d["mime"] == "image/jpeg" for d in photos), "the PNG was sent as JPEG (this TV lists no PNG)")
    check(any(f.get("type") == "image/jpeg" and f.get("head", "").startswith("ffd8") for f in tv.fetched),
          "the TV could fetch the photos")

    tv_source_checks(tv)
    print("processing the sound", flush=True)
    samsung_checks()
    clip = processing_checks(media)
    serving_checks(tv, clip)
    even_sound_checks(env, tv, media, clip)
    if "--desktop" in sys.argv:
        desktop_checks(env, tv)
    tv.close()
    print("FAILED: " + "; ".join(failures) if failures else "all good", flush=True)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
