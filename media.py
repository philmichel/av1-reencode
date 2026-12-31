"""Probe, choose CRF, encode, mux and verify one video. Reads the source, writes only inside the work folder."""
import collections, functools, json, math, os, re, resource, shutil, subprocess, tempfile
from concurrent.futures import ThreadPoolExecutor, wait
from fractions import Fraction

resource.setrlimit(resource.RLIMIT_CORE, (0, 0))   # a crash report would contain pieces of the video
FF = os.environ.get("AV1_REENCODE_FFMPEG", "")   # folder with a slash at the end, or whatever is installed
S2 = os.environ.get("AV1_REENCODE_S2", "ssimulacra2")
LP = int(os.environ.get("AV1_REENCODE_LP", "4"))           # level of parallelism of one encoder, 4 keeps two to five cores busy
PRESET = os.environ.get("AV1_REENCODE_PRESET", "4")        # only the tests change this
VERSION = os.environ.get("AV1_REENCODE_VERSION", "dev")    # the published image has its number here
PARALLEL = int(os.environ.get("AV1_REENCODE_PARALLEL", "4"))
POOL = ThreadPoolExecutor(PARALLEL)   # small independent steps: test encodes, frame scores

VCODECS = set("h264 mpeg4 msmpeg4v1 msmpeg4v2 msmpeg4v3 wmv1 wmv2 wmv3 vc1 mpeg1video mpeg2video flv1 vp6f rv30 rv40".split())
EXTS = set("mp4 m4v mov wmv asf avi divx mkv mpg mpeg flv ts rm rmvb".split())
PIX = {"yuv420p", "yuvj420p", "yuv420p10le"}
MP4_AUDIO = set("aac mp3 ac3 eac3 opus mp2 alac".split())
MKV_AUDIO = MP4_AUDIO | set("flac vorbis dts truehd pcm_s16le pcm_s24le".split())
DROP_DATA = {"tmcd", "rtp ", "text", "mp4s", "hint"}
CP = {"bt709": 1, "bt470m": 4, "bt470bg": 5, "smpte170m": 6, "smpte240m": 7, "film": 8, "bt2020": 9}
CT = {"bt709": 1, "gamma22": 4, "bt470m": 4, "gamma28": 5, "bt470bg": 5, "smpte170m": 6, "smpte240m": 7, "linear": 8, "iec61966-2-1": 13}
CM = {"bt709": 1, "fcc": 4, "bt470bg": 5, "smpte170m": 6, "smpte240m": 7}
VR = re.compile(r"(?i)(?<![a-z0-9])(vr180|180x180|vr|180_?(lr|tb|sbs)|(lr|tb|sbs)_?180|3dh|3dv|oculus|gearvr|psvr)(?![a-z0-9])")


class Skip(Exception):
    """Leave this file alone, for the given reason."""


class Failed(Exception):
    """The new file did not pass a check. The original stays."""


def usable(name, code):
    if code in (126, 127):
        raise RuntimeError(f"{name} is missing or cannot be started")


def run(cmd, timeout=None, ok=(0,)):
    """Run a tool. A crash inside the tool itself is tried once more, every step here can be repeated safely."""
    for again in (True, False):
        r = subprocess.run(["nice", "-n", "15", *cmd], capture_output=True, text=True, errors="replace", stdin=subprocess.DEVNULL, timeout=timeout)
        if r.returncode in ok:
            return r
        if r.returncode == -9:
            raise RuntimeError(f"{os.path.basename(cmd[0])} was killed, probably because the memory was full")
        usable(os.path.basename(cmd[0]), r.returncode)
        if r.returncode > 0 or not again:
            raise Failed(f"{os.path.basename(cmd[0])} {'crashed with signal' if r.returncode < 0 else 'exit'} {abs(r.returncode)}: {r.stderr}")


def together(step, items):
    """Several small steps at once. Waits for all of them even if one fails, so that nothing writes into the work folder any more. Trouble with this machine counts before trouble with the video."""
    jobs = [POOL.submit(step, x) for x in items]; wait(jobs)
    bad = [e for e in (j.exception() for j in jobs) if e]
    if bad:
        raise next((e for e in bad if not isinstance(e, (Skip, Failed))), bad[0])
    return [j.result() for j in jobs]


def u(p):
    return "file:" + p


def probe(path):
    r = run([FF + "ffprobe", "-v", "error", "-show_format", "-show_streams", "-show_chapters", "-of", "json", u(path)], 300, ok=(0, 1))
    try:
        p = json.loads(r.stdout)
        p["streams"], p["format"]
    except (ValueError, KeyError):
        raise Skip("cannot be read: " + r.stderr)
    return p


def all_played(path, p=None):
    """MP4 can tell the player to leave out a part of a track, to play it twice, or to stop before a last picture of several minutes is over. ffmpeg follows the first two, players do not agree, and no other check would notice."""
    p = p or probe(path)
    if "mp4" not in p["format"].get("format_name", ""):   # not the extension, some files have a wrong one
        return
    def look(more):   # how long each stored packet lasts in all, by track and place in the file
        rows = (l.split(",") for l in run([FF + "ffprobe", "-v", "error", *more, "-show_entries", "packet=stream_index,duration_time,pos,flags", "-of", "csv=p=0", u(path)], 1800).stdout.splitlines())
        t = collections.defaultdict(float)
        for x in rows:
            if "D" not in x[3]:
                t[int(x[0]), x[2]] += float(x[1]) if x[1] != "N/A" else 0
        return t
    stored, played = together(look, (["-ignore_editlist", "1"], []))
    for s in p["streams"]:
        if s["codec_type"] in ("video", "audio") and sum(t for k, t in stored.items() if k[0] == s["index"] and k not in played) > 1:
            raise Skip(f"a part of the {'picture' if s['codec_type'] == 'video' else 'sound'} is in the file but not played")
        said, found = float(s.get("duration") or 0), sum(t for k, t in played.items() if k[0] == s["index"])
        if s["codec_type"] in ("video", "audio") and said and found - said > 2 + .01 * said:   # the opposite of "cut short"
            raise Skip(f"the {'picture' if s['codec_type'] == 'video' else 'sound'} is longer than it says: {said:.0f} s announced, {found:.0f} s found")


def boxes(f, at, end):
    """The parts of an MP4 between two places: kind, start and end of the content. Stops at anything that is none."""
    while at + 8 <= end:
        f.seek(at); h = f.read(16); step, first = int.from_bytes(h[:4], "big"), 8
        if step == 1:
            step, first = int.from_bytes(h[8:], "big"), 16
        if step < first or not h[4:8].isalnum():
            return
        yield h[4:8], at + first, min(at + step, end); at += step


def written_length(path):
    """Seconds, as the header of an MP4 says. ffprobe works out its own number from the edit lists. None when the file is no MP4, says nothing, or comes in fragments, where the header only knows the first one."""
    with open(path, "rb") as f:
        moov = next((q for k, *q in boxes(f, 0, os.fstat(f.fileno()).st_size) if k == b"moov"), None); inside = {k: a for k, a, _ in boxes(f, *moov)} if moov else {}
        if b"mvhd" not in inside or b"mvex" in inside:
            return
        f.seek(inside[b"mvhd"]); b = f.read(32); scale, long = (b[20:24], b[24:32]) if b[:1] == b"\1" else (b[12:16], b[16:20])
        return int.from_bytes(long, "big") / int.from_bytes(scale, "big") if any(scale) and any(long) and set(long) != {255} else None


def same_length(old, new):
    """Every other check reads the original through ffmpeg. This one only believes what is written in it, so that a wrong idea of ffmpeg about the original is noticed."""
    said, got = (written_length(p) or float(probe(p)["format"].get("duration") or 0) for p in (old, new))
    if said and abs(got - said) > 2 + .01 * said:
        raise Failed(f"another length than the original: {got:.0f} s instead of {said:.0f} s")


def facts(path, p):
    """What a statistic wants to know about the original."""
    v = next((s for s in p["streams"] if s["codec_type"] == "video" and not s["disposition"].get("attached_pic")), {}); a = [s.get("codec_name") for s in p["streams"] if s["codec_type"] == "audio"]
    rate = v.get("avg_frame_rate", "0/0").split("/"); fps = round(int(rate[0]) / int(rate[1]), 3) if len(rate) == 2 and int(rate[1]) else None
    return dict(type=os.path.splitext(path)[1][1:].lower(), codec=v.get("codec_name"), pix=v.get("pix_fmt"), width=v.get("width"), height=v.get("height"), fps=fps, duration=round(float(p["format"].get("duration") or 0), 1), sound=a)


@functools.cache
def versions():
    """Of the tools that shape the result."""
    a = run([FF + "ffmpeg", "-version"], 60).stdout; b = subprocess.run([FF + "ffmpeg", "-hide_banner", "-f", "lavfi", "-i", "color=s=128x128:d=0.04", "-c:v", "libsvtav1", "-f", "null", "-"], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60, env={**os.environ, "SVT_LOG": "3"}).stderr
    find = lambda x, t: (re.search(x, t) or [None, "unknown"])[1]
    return dict(ffmpeg=find(r"ffmpeg version (\S+)", a), svt=find(r"SVT-AV1 Encoder Lib v?(\S+)", b), preset=int(PRESET))


def side(s, kind):
    return next((x for x in s.get("side_data_list", []) if kind in x.get("side_data_type", "")), None)


def rotation(s):
    m = side(s, "Display Matrix")
    return int(round(float(m.get("rotation", 0)))) % 360 if m else 0


def sar(s):
    v = s.get("sample_aspect_ratio") or "1:1"
    a, b = map(int, v.split(":"))
    return Fraction(a, b) if a and b else Fraction(1)


def marks(s):
    """language, shown by default, forced"""
    return s.get("tags", {}).get("language", "und"), s["disposition"].get("default", 0), s["disposition"].get("forced", 0)


def kinds(p):
    v = [s for s in p["streams"] if s["codec_type"] == "video" and not s["disposition"].get("attached_pic")]
    pic = [s for s in p["streams"] if s["codec_type"] == "video" and s["disposition"].get("attached_pic")]
    return v, pic, [s for s in p["streams"] if s["codec_type"] == "audio"], [s for s in p["streams"] if s["codec_type"] == "subtitle"], [s for s in p["streams"] if s["codec_type"] not in ("video", "audio", "subtitle")]


def eligible(path, p):
    """Raise Skip unless this is an ordinary file every later step can handle without special treatment."""
    ext = os.path.splitext(path)[1][1:].lower()
    if ext not in EXTS:
        raise Skip("file type ." + ext)
    v, pic, a, sub, other = kinds(p)
    if len(v) != 1:
        raise Skip(f"{len(v)} video tracks")
    if pic:
        raise Skip("embedded cover picture")
    v = v[0]
    if v["codec_name"] not in VCODECS:
        raise Skip("already " + v["codec_name"])
    if v.get("pix_fmt") not in PIX:
        raise Skip("pixel format " + str(v.get("pix_fmt")))
    if v.get("color_transfer") in ("smpte2084", "arib-std-b67") or v.get("color_primaries") == "bt2020" or side(v, "DOVI") or side(v, "Mastering"):
        raise Skip("HDR")
    if side(v, "Spherical") or side(v, "Stereo 3D") or VR.search(os.path.basename(path)):
        raise Skip("VR or 3D")
    for k, table in (("color_primaries", CP), ("color_transfer", CT), ("color_space", CM)):
        if v.get(k, "unknown") not in ("unknown", "reserved", *table):
            raise Skip(f"unusual colours: {v[k]}")
    if any(re.match(r"(?i)location|com\.android\.|com\.apple\.quicktime\.(make|model|creationdate|location)", k) for k in p["format"].get("tags", {})):
        raise Skip("a camera recording with its own tags")
    if side(v, "Cropping"):
        raise Skip("container cropping")
    if v.get("field_order", "progressive") not in ("progressive", "unknown"):
        raise Skip("interlaced")
    if v["width"] % 2 or v["height"] % 2 or min(v["width"], v["height"]) < 128:
        raise Skip(f"size {v['width']}x{v['height']}")
    m = side(v, "Display Matrix")
    if m and rotation(v) not in (0, 90, 180, 270):
        raise Skip("odd rotation")
    if m:
        n = [int(x) for x in re.findall(r"-?\d+", re.sub(r"(?m)^\s*\d+:", "", m.get("displaymatrix", "")))]
        if len(n) == 9 and n[0] * n[4] - n[1] * n[3] < 0:
            raise Skip("mirrored picture")
    for s in other:
        if s["codec_type"] != "data" or s.get("codec_tag_string") not in DROP_DATA:
            raise Skip(f"extra track {s['codec_type']}/{s.get('codec_tag_string')}")
    for s in a:
        if not s.get("codec_name") or not int(s.get("sample_rate") or 0) or not s.get("channels"):
            raise Skip("unknown audio")
    if ext == "mkv":   # subtitles are never converted, that loses overlapping lines and positions
        target = "mkv" if sub or any(s["codec_name"] not in MP4_AUDIO for s in a) else "mp4"
    else:
        target = "mp4"
        if any(s["codec_name"] != "mov_text" for s in sub):
            raise Skip("subtitles that MP4 cannot hold")
    return v, a, sub, target


def simple(path, p):
    v, pic, a, sub, other = kinds(p)
    return os.path.splitext(path)[1].lower() in (".mp4", ".m4v") and v[0]["codec_name"] == "h264" and [s["codec_name"] for s in a] == ["aac"] and not (pic or sub or other or p.get("chapters"))


def linked_chapters(path):
    """Matroska can play its parts in another order or from other files. The mark is near the start or the end."""
    with open(path, "rb") as f:
        a = f.read(8 << 20); f.seek(max(0, os.path.getsize(path) - (8 << 20))); b = f.read()
    return any(b"\x45\xdd\x81\x01" in x for x in (a, b))


def final_name(path, target):
    stem, ext = os.path.splitext(path)
    if len(os.fsencode(os.path.basename(stem))) + 1 + len(target) > 255:
        raise Skip("the new name would be too long")
    return path if ext.lower() in (".mp4", ".m4v") and target == "mp4" or ext.lower() == ".mkv" and target == "mkv" else stem + "." + target


def timing(path, v):
    """Read every packet: bytes, count, length and the usual frame rate. Uneven timing is fine, the exact times are carried over later."""
    r = run([FF + "ffprobe", "-v", "error", "-select_streams", str(v["index"]), "-show_entries", "packet=pts_time,dts_time,duration_time,size", "-of", "csv=p=0", u(path)], 1800)
    rows = [x for x in (l.split(",") for l in r.stdout.splitlines() if l.strip()) if x[3] != "0"]
    d = [float(x[1]) for x in rows if x[1] != "N/A"]
    if any(b < a - 1 for a, b in zip(d, d[1:])):
        raise Skip("the clock jumps back inside the file")
    t = sorted(float(x[0] if x[0] != "N/A" else x[1]) for x in rows if x[0] != "N/A" or x[1] != "N/A")
    if len(rows) < 100 or len(t) < .5 * len(rows):
        raise Skip("no usable timestamps")
    mean = (len(rows) - 1) / (t[-1] - t[0]) if t[-1] > t[0] else 0
    if not 5 <= mean <= 61:
        raise Skip(f"unusual frame rate {mean:.1f}")
    said = float(v.get("duration") or 0)
    if said - len(rows) / mean > 2 + .01 * said:
        raise Skip(f"cut short: {said:.0f} s announced, {len(rows) / mean:.0f} s found")
    known = [Fraction(x) for x in ("12", "15", "24000/1001", "24", "25", "30000/1001", "30", "50", "60000/1001", "60")]
    near = min(known, key=lambda f: abs(float(f) / mean - 1))
    fps = near if abs(float(near) / mean - 1) < .02 else Fraction(mean).limit_denominator(1000)
    last = max(rows, key=lambda x: float(x[0] if x[0] != "N/A" else x[1]) if x[0] != "N/A" or x[1] != "N/A" else -1e9)[2]   # how long the last picture stays
    return dict(fps=fps, hold=float(last) if last not in ("N/A", "") and float(last) > 0 else 1 / mean, packets=len(rows), times=t, video_bytes=sum(int(x[3]) for x in rows), dur=len(rows) / mean)


def track_end(s, ext, unknown):
    """MP4 says it for every track, MKV often in a tag. Other containers have nothing reliable."""
    tag = next((t for k, t in s.get("tags", {}).items() if k.upper() == "DURATION"), "")
    if ext in (".mp4", ".m4v", ".mov") and s.get("duration"):
        return float(s.get("start_time") or 0) + float(s["duration"])
    if ext == ".mkv":
        x = re.fullmatch(r"(\d+):(\d+):(\d+(?:\.\d+)?)", tag)
        return int(x[1]) * 3600 + int(x[2]) * 60 + float(x[3]) if x else unknown
    return 0


def scan(path, v, sound, total, work, tell=lambda n: None):
    """Look at every frame of the original once. Raise Skip for anything that the steps after this would lose, damage or bake in. Return when each frame is shown, or nothing if one of them has no time."""
    n = "scan-idet.txt"; shown = []
    c = ["nice", "-n", "15", FF + "ffmpeg", "-hide_banner", "-nostats", "-loglevel", "repeat+level+info", "-copyts", "-threads", str(LP), "-i", u(os.path.abspath(path)), "-map", "0:V:0", "-an", "-sn", "-dn",
         "-fps_mode", "passthrough", "-vf", f"showinfo=checksum=0,idet,metadata=mode=print:key=lavfi.idet.single.current_frame:file={n},select=0", "-f", "null", "-"]
    looks, side_data, last, gap, bad, late, back, fields, n_ = set(), set(), None, 0.0, [], False, False, 0, 0
    with subprocess.Popen(c, cwd=work, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, errors="replace") as p:
        for l in p.stderr:
            m = re.search(r" pts_time:(\S+) .*? sar:(\d+)/(\d+) s:(\d+x\d+) i:(\w)", l)
            if m:
                n_ += 1; n_ % 100 or tell(n_); fields += m[5] in "TB"
                looks.add((m[4], Fraction(int(m[2]), int(m[3])) if int(m[2]) and int(m[3]) else Fraction(1)))
                if m[1] not in ("NOPTS", "nan"):
                    t = float(m[1]); back |= last is not None and t <= last; gap = max(gap, t - last if last is not None else 0); last = t; shown.append(t)
            if "side data - " in l:   # not "elif": ffmpeg has several threads, one can speak in the middle of a line of another
                side_data.add(l.split("side data - ", 1)[1].split(":")[0].split("(")[0].strip())
            if "[error]" in l or "[fatal]" in l or "corrupt decoded frame" in l:
                bad.append(l.strip())
            if re.search(r"New \w+ stream with index", l):
                late = True
    usable("ffmpeg", p.returncode)
    if p.returncode < 0:
        raise RuntimeError(f"ffmpeg was killed with signal {-p.returncode}")
    if p.returncode or bad:
        raise Skip("the original has playback errors: " + (bad[0] if bad else f"exit {p.returncode}"))
    if back:
        raise Skip("frame times that do not increase")
    if late:
        raise Skip("a track that starts late")
    # ffmpeg only shows the pixel shape and the colours of the start, ffprobe those of each frame. They can only change at key frames
    r = run([FF + "ffprobe", "-v", "error", "-threads", str(LP), "-skip_frame", "nokey", "-select_streams", str(v["index"]), "-show_entries", "frame=sample_aspect_ratio,color_range,color_space,color_primaries,color_transfer", "-of", "compact=p=0", u(os.path.abspath(path))], 6 * 3600)
    keys = [dict(x.split("=", 1) for x in l.split("|") if "=" in x) for l in r.stdout.splitlines()]
    shapes = {k.get("sample_aspect_ratio", "") for k in keys} - {"", "N/A", "0:1"}
    if len(looks) > 1 or len(shapes) > 1:
        raise Skip("the picture shape or size changes inside the file")
    if len({tuple(k.get(c, "unknown") for c in ("color_range", "color_space", "color_primaries", "color_transfer")) for k in keys if "color_space" in k}) > 1:
        raise Skip("the colours change inside the file")
    for x in side_data:
        if re.search(r"(?i)closed caption|dolby|dovi|hdr|2094|mastering|stereo ?3d|spherical", x):
            raise Skip("the pictures carry " + x)
    limit = 1 if os.path.splitext(path)[1].lower() in (".mpg", ".mpeg", ".ts") else 30
    if gap > limit:
        raise Skip(f"a hole of {gap:.0f} s in the picture")
    if fields > 25:   # still pictures and small moving parts look the same either way, the mark on the frames does not
        raise Skip(f"{fields} frames marked as interlaced")
    # a last picture that stays on screen. With sound until the end players hold it anyway
    ext = os.path.splitext(path)[1].lower(); stop = track_end(v, ext, 0 if sound else total)
    if stop and last is not None and stop - last > 1 and not any(track_end(s, ext, stop) > stop - 1 for s in sound):
        raise Skip(f"the last picture stays for {stop - last:.0f} s")
    with open(os.path.join(work, n)) as f:
        x = [int(l.rstrip().endswith("ff")) for l in f if l.startswith("lavfi")]   # tff or bff
    os.unlink(os.path.join(work, n))
    k, run_ = 250, 0   # measured on real files: 0.3 to 1 with interlacing, up to 0.35 and mostly 0 without
    for i, y in enumerate(x):
        run_ += y - (x[i - k] if i >= k else 0)
        if run_ > .5 * k:
            raise Skip(f"interlaced around frame {i}")
    if x and sum(x) > .05 * len(x):
        raise Skip("interlaced in many places")
    return shown if len(shown) == n_ == len(x) else []   # counted twice, in case a line of the log was cut


def picture_filter(v):
    full = v.get("color_range") == "pc" or v["pix_fmt"] == "yuvj420p"
    r = "full" if full else "limited"
    return f"scale=in_range={r}:out_range={r},format=yuv420p10le"


def group(fps):
    """Pictures from one key frame to the next."""
    return max(1, round(float(fps) * 5))


GUESS = re.compile(r"\[mpeg4 @ \w+\] low_delay flag set incorrectly, clearing it")   # an old MPEG-4 video does not say that it has B-frames, and ffmpeg notices at the first one after a jump. No picture is lost


def encode(src, v, fps, crf, out, seek=None, frames=None, crc=None, progress=()):
    """AV1 in an IVF file that starts at zero and has the frame times of the original. crc records every decoded frame that was sent to the encoder, with its time on the original's own clock."""
    w = v["width"]; tiles = 2 if w > 2600 else 1 if w > 1300 else 0
    c = ["nice", "-n", "15", FF + "ffmpeg", "-v", "error" if seek is None else "repeat+error", *progress, "-xerror", "-y", "-noautorotate", "-threads", str(LP)]
    c += ["-ss", f"{seek:.3f}"] if seek is not None else ["-copyts"]
    one = ["-map", "0:V:0", "-an", "-sn", "-dn", "-fps_mode", "passthrough", "-enc_time_base:v", "demux"]
    c += ["-i", u(src), *one, "-vf", picture_filter(v) + ",setpts=PTS-STARTPTS", *(["-frames:v", str(frames)] if frames else []), "-c:v", "libsvtav1", "-preset", PRESET, "-crf", str(crf), "-g", str(group(fps)),
          "-svtav1-params", f"tune=0:tile-columns={tiles}:lp={LP}", "-f", "ivf", u(out)]
    if crc:
        c += [*one, "-c:v", "rawvideo", "-f", "framecrc", u(crc)]
    r = subprocess.run(c, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace", env={**os.environ, "SVT_LOG": "1"})
    usable("ffmpeg", r.returncode); said = "\n".join(l for l in r.stderr.splitlines() if l.strip() and not l.startswith("Svt[") and not (seek is not None and GUESS.fullmatch(l)))
    if r.returncode < 0:
        raise RuntimeError(f"killed while encoding ({r.returncode}), probably because the memory was full")
    if r.returncode or said:
        raise Failed("encoding: " + (said or r.stderr))


def enlarge(v):
    """Small pictures are compared at 1080p size, like in the viewing test."""
    return "" if v["width"] >= 1728 else "scale=1920:1080:force_original_aspect_ratio=decrease:force_divisible_by=2:flags=bicubic,"


def pictures(path, v, pick, d, new):
    """Save the frames with these numbers as d/1.png, d/2.png and so on, counted from the start."""
    os.mkdir(d); f = f"{'format=yuv420p10le' if new else picture_filter(v)},select='{'+'.join(f'eq(n\\,{i})' for i in pick)}',{enlarge(v)}null"
    run([FF + "ffmpeg", "-v", "error", "-noautorotate", "-threads", str(LP), "-i", u(path), "-map", "0:V:0", "-fps_mode", "passthrough", "-vf", f, "-pix_fmt", "rgb48be", f"{d}/%d.png"], 6 * 3600)


def grab(path, v, seek, idx, d, new):
    pick = "+".join(f"eq(n\\,{i})" for i in idx)
    s = ["-ss", f"{seek:.3f}"] if seek is not None else []
    f = f"{'format=yuv420p10le' if new else picture_filter(v)},select='{pick}',{enlarge(v)}null"
    run([FF + "ffmpeg", "-v", "error", "-noautorotate", "-threads", "2", *s, "-i", u(path), "-map", "0:V:0", "-frames:v", str(len(idx)), "-vf", f, "-fps_mode", "passthrough", "-pix_fmt", "rgb48be", os.path.join(d, "%d.png")], 900)
    if len(os.listdir(d)) != len(idx):
        raise Failed("could not read the frames to compare")


def ssimu2(ref, new):
    return float(run([S2, ref, new], 600).stdout.split()[0])


def score_at(src, new, v, seek, idx, work):
    """Average SSIMULACRA2 of the pictures idx of a test encode that starts at seek."""
    w = tempfile.mkdtemp(dir=work)
    try:
        for n, a, s, k in (("r", src, seek, False), ("d", new, None, True)):
            os.mkdir(f"{w}/{n}")
            grab(a, v, s, idx, f"{w}/{n}", k)
        return sum(ssimu2(f"{w}/r/{k}.png", f"{w}/d/{k}.png") for k in range(1, len(idx) + 1)) / len(idx)
    finally:
        shutil.rmtree(w)
