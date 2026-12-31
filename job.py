"""One file from start to finish: copy, choose CRF, encode, mux, verify. Never changes the original."""
import argparse, array, contextlib, dataclasses, errno, fcntl, hashlib, json, math, os, re, secrets, shutil, struct, subprocess, sys, tempfile, threading, time
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction
import media as M, swap

RULES = 5   # goes up when a change here or in media.py would decide differently about files. Then "requeue --old-rules" looks at them again
RULES_FROM = 3   # the publisher still takes results that were made by these rules


class Watch:
    """What this job is doing right now and how long each step took. Only for people to look at, nothing depends on it."""
    def __init__(self):
        self.facts, self.times, self.now_, self.last, self.n, self.folder = {}, {}, None, None, 0, None

    def step(self, name, frames=0, detail=None, pieces=1):
        t = time.time(); old = self.now_
        if old:
            self.times[old["step"]] = round(self.times.get(old["step"], 0) + t - old["since"], 1)
        self.last = name or self.last; self.n += 1; self.now_ = name and dict(step=name, since=t, frames=frames, detail=detail, files=[f"{self.folder}/progress-{self.n}-{k}" for k in range(pieces)])

    def tell(self, frames):
        """For a step that counts by itself."""
        self.now_["done"] = frames

    def tried(self, crf, score, low, size, scenes):
        """One line for every compression that was tried: scores if it got that far, share of the old size (first and final scenes: only the picture, all: the whole file) and what was looked at."""
        others = [x for x in self.facts.get("tried", []) if (x["crf"], x["scenes"]) != (crf, scenes)]
        self.facts["tried"] = [*others, dict(crf=crf, score=score and round(score, 2), low=low and round(low, 2), size=round(size, 4), scenes=scenes)]

    def flags(self, piece=0):
        """For the ffmpeg command that does this step, or this piece of it."""
        return ("-progress", "file:" + self.now_["files"][piece], "-stats_period", "5")

    def now(self):
        """share = part of the step that is done, None if nobody knows"""
        x = self.now_
        if not x:
            return dict(step=None, since=None, share=None, detail=None)
        share = 0.0 if x["frames"] else None
        if x["frames"] and "done" in x:
            share = min(1.0, round(x["done"] / x["frames"], 4))
        if x["frames"] and "done" not in x:
            done = 0
            for path in x["files"]:
                with contextlib.suppress(OSError), open(path, "rb") as f:   # the tool has not started yet, or the step just ended
                    f.seek(max(0, os.fstat(f.fileno()).st_size - 2000)); n = re.findall(rb"frame=\s*(\d+)", f.read()); done += int(n[-1]) if n else 0
            share = min(1.0, round(done / x["frames"], 4))
        return dict(step=x["step"], since=x["since"], share=share, detail=x["detail"])


@dataclasses.dataclass
class Rules:
    score: float = 70      # average SSIMULACRA2
    score_min: float = 66  # worst sample
    saving: float = 0.30
    crf_max: int = 30
    crf_min: int = 18
    min_size: int = 100_000_000
    simple: bool = False   # only plain MP4 files with H.264 and one AAC track


def copy_hashed(src, dst):
    h = hashlib.sha256()
    with open(src, "rb") as f, open(dst, "xb") as o:
        while b := f.read(8 << 20):
            h.update(b); o.write(b)
    return h.hexdigest()


PAUSE, PATIENCE = 30, 24 * 3600
AWAY = (*swap.BROKEN, errno.ESTALE)


def patient(step, log):
    """A step on other storage, repeated while that is away, for example because a NAS starts and its datasets are still locked. Hours of work wait for it. An error does not say whether the step happened anyway, so it must stand a repetition."""
    end, said = time.time() + PATIENCE, None
    while True:
        try:
            return step()
        except OSError as e:
            if e.errno not in AWAY or time.time() > end:
                raise
            if (why := swap._why(e)) != said:
                log(f"waiting for the storage, {why}"); said = why
        time.sleep(PAUSE)


def store(out, to, sha, log=print):
    """Copy a result to other storage. It gets its name only when it is complete and was read back."""
    part = f"{to}.{secrets.token_hex(4)}.part"

    def drop():
        with contextlib.suppress(FileNotFoundError):
            os.unlink(part)

    def step():
        drop()
        with contextlib.suppress(FileNotFoundError):   # the last try may have got further than its error said
            if swap.sha256(to, drop_cache=True) == sha:
                return swap._sync_dir(os.path.dirname(os.path.abspath(to)))
        with open(out, "rb") as f, open(part, "xb") as g:
            shutil.copyfileobj(f, g, 8 << 20); g.flush(); os.fsync(g.fileno())
        if swap.sha256(part, drop_cache=True) != sha:
            raise RuntimeError("the stored copy differs, check storage and network")
        try:
            os.link(part, to)
        except FileExistsError:   # a server that has just restarted may say this about our own link
            if (x := swap.fresh(to)) is None or x.st_ino != swap.fresh(part).st_ino:
                raise
        drop(); swap._sync_dir(os.path.dirname(os.path.abspath(to)))
    try:
        patient(step, log)
    except BaseException:
        with contextlib.suppress(OSError):
            drop()
        raise


def scenes(dur):
    return 4 if dur < 600 else 6 if dur < 2400 else 8


def final_pictures(t, frames):
    """Numbers of the pictures that the final check looks at, six from seven seconds of every scene. A video under 80 seconds ends before the last ones."""
    n = scenes(t["dur"])
    return [sorted({min(frames - 1, int(frames * (.03 + .94 * (i + .75) / n)) + round(j * float(t["fps"]))) for j in (0, 1.4, 2.8, 4.2, 5.6, 7)}) for i in range(n)]


def search(src, p, v, t, rules, work, log, watch):
    """Two sets of scenes: some to find a CRF, then those of the final check, so that no whole encode is made for nothing."""
    if t["dur"] < 60:
        raise M.Skip("shorter than a minute")
    fps, n, g = float(t["fps"]), scenes(t["dur"]), M.group(t["fps"]); length = round(8 * fps); rate = t["video_bytes"] / t["packets"]
    a, b = t["dur"] * .03, t["dur"] * .97 - 8
    first = [(a + (b - a) * (i + .25) / n, [int(length * x) for x in (.08, .25, .42, .58, .75, .92)], length) for i in range(n)]   # where it starts, pictures to compare, length

    then, when = [], t["times"]; count = len(when); final = final_pictures(t, count)   # the final check counts what is shown too: an MP4 can say that its last picture is not
    if when and count > final[-1][-1] + max(3, count // 1000) + 1:   # otherwise nobody knows exactly which pictures it will be, and only the final check can tell
        for x in final:   # the encoder works in closed groups. A test encode that starts with a group, and does not end too soon after the last picture, has the same pictures as the whole encode, bit for bit
            k = x[0] // g * g; at = (when[k - 1] + when[k]) / 2 - float(p["format"].get("start_time") or 0)   # seeking there gives picture k first
            then.append((max(0, at), [i - k for i in x], min(x[-1] + 1 + 96, count) - k))

    def sample(crf, k, at, pick, frames):
        o = f"{work}/s{k}-{crf}.ivf"
        M.encode(src, v, t["fps"], crf, o, seek=at, frames=frames)
        r = M.score_at(src, o, v, at, pick, work), os.path.getsize(o); os.unlink(o)
        return r

    def trial(crf, places, scenes):
        note = "" if scenes == "first" else ", final scenes"; watch.step("search", detail=f"crf {crf}{note}")
        one = lambda k: sample(crf, k, *places[k])
        x = [one(k) for k in range(n)] if v["width"] * v["height"] > 4e6 else M.together(one, range(n)); s = [q[0] for q in x]   # a 4K encoder alone needs 6 to 8 GB
        r = dict(avg=sum(s) / n, low=min(s), ratio=sum(q[1] for q in x) / (rate * sum(q[2] for q in places)))
        log(f"crf {crf}{note}: average {r['avg']:.1f}, worst {r['low']:.1f}, video size {r['ratio']:.0%}"); watch.tried(crf, r["avg"], r["low"], r["ratio"], scenes)
        return r

    return find_both(lambda c: trial(c, first, "first"), then and (lambda c: trial(c, then, "final")), rules)


def find_both(first, then, rules):
    """The highest CRF that is good enough in both sets of scenes."""
    crf, r = find_crf(first, rules); size = []
    if not then:
        return crf, r

    def again(c):
        x = then(c); size.append(x["ratio"])
        return {**x, "ratio": x["ratio"] * (1 + r["ratio"] / size[0]) / 2}   # both sets together say more about the size, and the first one should grow like the second
    return find_crf(again, dataclasses.replace(rules, crf_max=crf))


def find_crf(trial, rules):
    """Highest CRF that keeps the wanted score, or one so close to the limit that another round is not worth it. Never returns a CRF that was not tried and good."""
    margin = lambda r: min(r["avg"] - rules.score, r["low"] - rules.score_min)
    lo, hi, seen, c = rules.crf_min - 1, rules.crf_max + 1, {}, rules.crf_max   # lo is good, hi is not
    while hi - lo > 1:
        r = seen[c] = trial(c); m = margin(r)
        if m >= 0:
            lo = c
            if m < .7:
                break
        else:
            hi = c
            if r["ratio"] > 1 - rules.saving:
                raise M.Skip(f"would save too little (crf {c} already needs {r['ratio']:.0%} and is not good enough)")
        if len(seen) > 1:
            x, y = sorted(seen, key=lambda q: abs(margin(seen[q])))[:2]
            slope = (margin(seen[x]) - margin(seen[y])) / (y - x); slope = min(4, max(.3, slope)); near = x
        else:
            slope, near = 1.2, c
        c = min(hi - 1, max(lo + 1, math.floor(near + (margin(seen[near]) - .3) / slope)))
    if lo < rules.crf_min:
        raise M.Skip("needs a lower CRF than allowed")
    if seen[lo]["ratio"] > 1 - rules.saving:
        raise M.Skip(f"would save too little ({seen[lo]['ratio']:.0%} at crf {lo})")
    return lo, seen[lo]


def next_crf(missed, rules):
    """The CRF to try after whole encodes that were not good enough, from [(crf, how far it is from the limits, below zero)]. How much a step brings differs a lot from video to video, so it is measured as soon as there are two, and then the last try gets a little to spare."""
    (crf, m), slope, spare = missed[-1], 1.3, 0
    if len(missed) > 1:
        c, n = missed[-2]; slope = min(slope, max(.3, (m - n) / (c - crf))); spare = .3
    return max(rules.crf_min, crf - max(1, math.ceil((spare - m) / slope)))


def shown(path):
    """(time base, time of every decoded frame, checksum of every decoded frame) from a framecrc file, for its first track."""
    tb, times, sums = None, [], []
    with open(path) as f:
        for l in f:
            x = l.split(",")
            if l.startswith("#tb 0:"):
                tb = Fraction(l.split(":")[1].strip())
            elif l[0] != "#" and x[0].strip() == "0":
                times.append(int(x[2])); sums.append(x[5].strip())
    return tb, times, sums


def sound_lag(path, i):
    """(play time of the first packet of a sound track, seconds since its decode time), or zeros unless that difference is the same for every packet. Usually there is none. Some MP4 files play the whole track a picture or two later, and the start time that ffmpeg reports may ignore it."""
    r = M.run([M.FF + "ffprobe", "-v", "error", "-select_streams", f"a:{i}", "-show_entries", "packet=pts_time,dts_time", "-of", "csv=p=0", M.u(path)], 1800)
    x = [l.split(",")[:2] for l in r.stdout.split()]
    if len(x) < 2 or any("N/A" in q or len(q) < 2 for q in x):
        return 0.0, 0.0
    lags = [float(t) - float(d) for t, d in x]
    return (float(x[0][0]), lags[0]) if abs(lags[0]) > .0005 and max(lags) - min(lags) < .0005 else (0.0, 0.0)


def mux(src, p, v, a, sub, tb, pts, hold, ivf, out, target):
    """Everything stays on the original's clock (copyts) and is moved to zero in one step, so picture and sound cannot drift apart."""
    lags = [sound_lag(src, i) for i in range(len(a))]
    first = pts[0]; base = min([float(first * tb)] + [max(float(x["start_time"]), t) if lag else float(x["start_time"]) for x, (t, lag) in zip(a, lags) if x.get("start_time")])   # the silent lead-in of AAC lies before the start time and stays hidden
    c = ["-v", "error", "-y", "-copyts"]
    r = M.rotation(v)
    if r:
        c += ["-display_rotation:v:0", str(r if r <= 180 else r - 360)]
    c += ["-itsoffset", f"{float(first * tb):.6f}", "-i", M.u(ivf), "-i", M.u(src)]
    copied, args = [], ["-map", "0:v:0"]
    allowed = M.MP4_AUDIO if target == "mp4" else M.MKV_AUDIO
    for i, s in enumerate(a):
        args += ["-map", f"1:{s['index']}"]
        if s["codec_name"] in allowed:
            args += [f"-c:a:{i}", "copy"]; copied.append(i)
            if lags[i][1]:   # ffmpeg copies sound by its decode time
                args += [f"-bsf:a:{i}", f"setts=ts=TS+{lags[i][1]:.6f}/TB"]
        else:
            ch = s["channels"]; hz = int(s["sample_rate"]); rate = hz if hz in (32000, 44100, 48000) else 48000
            br = 96 if ch == 1 else 192 if ch == 2 else 64 * ch
            args += [f"-c:a:{i}", "aac", f"-b:a:{i}", f"{br}k", f"-ar:a:{i}", str(rate), f"-filter:a:{i}", fill(base, hz) + f",aresample={rate}"]
    for i, s in enumerate(sub):
        args += ["-map", f"1:{s['index']}", f"-c:s:{i}", "copy"]
    ch = p.get("chapters", [])
    if ch:   # ffmpeg would leave them on the old clock
        esc = lambda x: re.sub(r"([=;#\\\n])", r"\\\1", x)
        with open(out + ".chapters", "w") as f:
            f.write(";FFMETADATA1\n" + "".join(f"[CHAPTER]\nTIMEBASE=1/1000000\nSTART={round(max(0, float(x['start_time']) - base) * 1e6)}\nEND={round(max(0, float(x['end_time']) - base) * 1e6)}\ntitle={esc(x.get('tags', {}).get('title', ''))}\n" for x in ch))
        c += ["-f", "ffmetadata", "-i", M.u(out + ".chapters")]
    c += args + ["-c:v", "copy", "-bsf:v", f"setts=duration=if(eq(N\\,{len(pts) - 1})\\,{hold:.6f}/TB\\,DURATION)", "-map_metadata", "1", "-map_chapters", "2" if ch else "-1"]
    for s, o in [(v, "v:0")] + [(s, f"a:{i}") for i, s in enumerate(a)] + [(s, f"s:{i}") for i, s in enumerate(sub)]:
        for k in ("language", "title"):
            if s.get("tags", {}).get(k):
                c += [f"-metadata:s:{o}", f"{k}={s['tags'][k]}"]
    if p["format"].get("tags", {}).get("creation_time"):
        c += ["-metadata", "creation_time=" + p["format"]["tags"]["creation_time"]]
    if M.sar(v) != 1:
        d = Fraction(v["width"], v["height"]) * M.sar(v); c += ["-aspect:v:0", f"{d.numerator}:{d.denominator}"]
    if target == "mp4":
        f = tb.denominator; c += ["-video_track_timescale", str(f * math.ceil(10000 / f)), "-movflags", "+faststart", "-f", "mp4"]
        if ch:   # ffmpeg's own choice is often so fine that a chapter of a few minutes does not fit into its 31 bits
            c += ["-movie_timescale", "10000"]
    else:
        c += ["-f", "matroska"]
    r = M.run([M.FF + "ffmpeg", *c, "-output_ts_offset", f"{-base:.6f}", M.u(out)], 3600)
    if ch:
        os.unlink(out + ".chapters")
    if r.stderr.strip():
        raise M.Failed("mux: " + r.stderr)
    return copied


def copied_packets(path, kind, i):
    """(time, length, hash) of every packet as it would be copied, on the file's own clock."""
    r = M.run([M.FF + "ffmpeg", "-v", "error", "-copyts", "-i", M.u(path), "-map", f"0:{kind}:{i}", "-c", "copy", "-f", "framemd5", "-"], 1800)
    tb, x = 1, []
    for l in r.stdout.splitlines():
        if l.startswith("#tb"):
            tb = Fraction(l.split(":")[1].strip())
        elif l and l[0] != "#":
            q = l.split(","); x.append((float(int(q[2]) * tb), float(int(q[3]) * tb), int(q[4]), q[5].strip()))
    return x


def loudness(path, i):
    e = M.run([M.FF + "ffmpeg", "-hide_banner", "-nostats", "-i", M.u(path), "-map", f"0:a:{i}", "-af", "volumedetect", "-f", "null", "-"], 3600).stderr
    m = re.search(r"mean_volume: (-?[\d.]+)", e); n = re.search(r"n_samples: (\d+)", e)
    return float(m[1]) if m else -99.0, int(n[1]) if n else 0


STEP = 40   # 5 ms at 8 kHz


def fill(start, hz):
    """Put every sample at its own time, silence in gaps. Has to run at the track's own rate: together with a rate change ffmpeg misplaces the sound by up to 40 ms."""
    return f"aresample={hz}:async=1:first_pts={round(start * hz)}"


def envelope(path, i, hz, start, channels):
    """Loudness every 5 ms, on the file's own clock from start on, gaps filled with silence. All channels count on their own, mixed together they could cancel each other out."""
    c = ["nice", "-n", "15", M.FF + "ffmpeg", "-v", "error", "-copyts", "-i", M.u(path), "-map", f"0:a:{i}", "-af", fill(start, hz) + ",aresample=8000", "-ac", str(channels), "-f", "s16le", "-"]
    out, n = [], STEP * channels
    with subprocess.Popen(c, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as p:
        limit = threading.Timer(3600, p.kill); limit.start()
        try:
            while b := p.stdout.read(n * 2 * 2000):
                x = array.array("h", b[:len(b) // 2 * 2]); out += [sum(map(abs, x[k:k + n])) / channels for k in range(0, len(x) - n + 1, n)]
        finally:
            limit.cancel()
    M.usable("ffmpeg", p.returncode)
    if p.returncode < 0:
        raise RuntimeError(f"ffmpeg was killed with signal {-p.returncode}")
    if p.returncode:
        raise M.Failed("sound cannot be decoded")
    return out


def sound_shift(a, b):
    """Slide the new loudness curve over the old one at twelve places. Returns (largest shift in seconds, worst match, places with usable sound)."""
    n, reach, places = 4000, 60, []
    m = min(len(a), len(b))
    n = min(n, max(0, m - 2 * reach) // 2)
    if n < 200:
        return 0.0, 1.0, 0
    for k in range(12):
        p = reach + (m - n - 2 * reach) * k // 11
        x = a[p:p + n]; mx = sum(x) / n; x = [q - mx for q in x]; vx = sum(q * q for q in x)
        if vx < n * (STEP * 20) ** 2:   # near silence or a constant tone says nothing about time
            continue
        best = (-2.0, 0)
        for lag in range(-reach, reach + 1):
            y = b[p + lag:p + lag + n]; my = sum(y) / n; vy = sum(q * q for q in y) - n * my * my
            if vy > 0:
                best = max(best, (sum(q * r for q, r in zip(x, y)) / math.sqrt(vx * vy), -abs(lag)))
        places.append(best)
    return max((-q[1] * STEP / 8000 for q in places), default=0.0), min((q[0] for q in places), default=1.0), len(places)


def packets(path, kind, i):
    """Sorted (time, duration) of every packet that has a time."""
    r = M.run([M.FF + "ffprobe", "-v", "error", "-select_streams", f"{kind}:{i}", "-show_entries", "packet=pts_time,duration_time", "-of", "csv=p=0", M.u(path)], 1800)
    x = [l.split(",") for l in r.stdout.splitlines() if l and not l.startswith("N/A")]
    return sorted((float(q[0]), float(q[1]) if len(q) > 1 and q[1] not in ("N/A", "") else 0.0) for q in x)


DIP = 28   # dB. Real encodes stay above 31, glitches are between 9 and 27


def worst_frame(psnr):
    """The lowest PSNR of any single frame, and the number of that frame. Finds a flash of wrong brightness or colour that averages and SSIM-like scores miss."""
    q, n = min((x, n) for n, x in enumerate(psnr)); return min(60, q), n


def worst_second(f, w):
    """The lowest average of w values in a row, and where it starts."""
    return min((sum(f[i:i + w]) / len(f[i:i + w]), i) for i in range(0, max(1, len(f) - w + 1)))


PIECES = 4   # of a video that are compared at the same time


def compare(src, out, v, work, old, new, starts, watch, log):
    """(VMAF of every sixth frame, lowest PSNR of every frame in brightness or one of the two colours) for the whole video.
    libvmaf keeps only one core busy, so several pieces at once are much faster. Not every file can be entered in the middle. So the pieces count only if each of their frames has the checksum that it had when the file was decoded from its start.
    old and new are what shown() says about both files, starts is where they begin."""
    frames = len(old[1])
    if frames >= 300 * PIECES and v["width"] * v["height"] <= 4096 * 2160:   # a piece needs 2.6 GB for 4K
        cuts = [round(frames * k / PIECES / 6) * 6 for k in range(PIECES)] + [frames]; watch.step("compare", frames + 6 * (PIECES - 1), pieces=PIECES)
        def piece(k):
            a, b = max(0, cuts[k] - 6), cuts[k + 1]   # VMAF also looks at the frame before
            for jump in (True, False) if a else (False,):   # the second time it reads everything before the piece and skips it
                vmaf, psnr, sums = measure(src, out, v, f"{work}/piece{k}", [span(x, s, a, b, jump) for x, s in ((old, starts[0]), (new, starts[1]))], frames, watch.flags(k))
                if sums == [old[2][a:b], new[2][a:b]] and len(psnr) == b - a and len(vmaf) == (b - a + 5) // 6:
                    return vmaf[(cuts[k] - a) // 6:], psnr[cuts[k] - a:]
                log(f"piece {k + 1} has other frames than expected" + ", reading it from the start of the file" * jump)
            raise M.Failed("no piece like that")
        try:
            with ThreadPoolExecutor(PIECES) as pool:
                r = list(pool.map(piece, range(PIECES)))
            watch.facts["pieces"] = PIECES; return [sum((x[i] for x in r), []) for i in (0, 1)]
        except Exception as e:
            log(f"comparing it in one piece ({type(e).__name__}: {str(e)[:200]})")
    watch.step("compare", frames); watch.facts["pieces"] = 1; vmaf, psnr, _ = measure(src, out, v, f"{work}/whole", (("", ""), ("", "")), frames, watch.flags())
    if len(psnr) != frames or len(vmaf) < frames // 6:
        raise M.Failed("full comparison incomplete")
    return vmaf, psnr


def span(x, start, a, b, jump):
    """How to read only the frames a to b - 1: (option for the movie filter, filter). With a jump the limits are times between two frames, without one it counts."""
    t = lambda n: float((x[1][n - 1] + x[1][n]) * x[0] / 2)
    unit, limit = ("", lambda n: f"{t(n):.6f}") if jump else ("_frame", str)
    if jump and b == len(x[1]):   # the last frame of old formats has no time, and trim would drop it
        return f":sp={max(0, t(a) - start - 2):.3f}", f"select='gte(t,{t(a):.6f})+isnan(t)',"
    return f":sp={max(0, t(a) - start - 2):.3f}" if jump else "", "trim=" + ":".join(([f"start{unit}={limit(a)}"] if a else []) + ([f"end{unit}={limit(b)}"] if b < len(x[1]) else [])) + ","


def measure(src, out, v, name, spans, frames, progress=()):
    """(VMAF, PSNR, checksums of the frames of both files). The filter graph opens the videos itself and takes a frame when it needs one. As normal inputs one video can get thousands of frames ahead, all kept in memory."""
    # no threads inside libvmaf: its pool corrupts memory now and then (seen with 3.0 on pictures up to 512 wide)
    part = any(any(x) for x in spans); (s1, t1), (s2, t2) = spans; tap = lambda i: f",split[x{i}][h{i}];[x{i}]" if part else ","
    video = lambda p, s, t, i: f"movie={p}:s=V:dec_threads={M.LP}{s},{t}settb=AVTB,setpts=N/25/TB{tap(i)}"
    g = (f"{video(out, s2, t2, 1)}format=yuv420p10le[d];{video(src, s1, t1, 0)}{M.picture_filter(v)},split[r][r2];"
         f"[d][r]libvmaf=model=version={'vmaf_4k_v0.6.1' if v['width'] >= 2560 else 'vmaf_v0.6.1'}:n_threads=0:n_subsample=6:log_fmt=json:log_path={name}.json[o];[o][r2]psnr=stats_file={name}.txt[end]")
    sums = [x for i in (0, 1) if part for x in ("-map", f"[h{i}]", "-c:v", "rawvideo", "-fps_mode", "passthrough", "-f", "framecrc", M.u(f"{name}.crc{i}"))]
    M.run([M.FF + "ffmpeg", "-v", "error", *progress, "-y", "-filter_complex", g, "-map", "[end]", "-fps_mode", "passthrough", "-f", "null", "-", *sums], 3600 + frames)
    with open(name + ".json") as f, open(name + ".txt") as h:
        r = [x["metrics"]["vmaf"] for x in json.load(f)["frames"]], [min(float(l.split(f" psnr_{c}:")[1].split()[0]) for c in ("y", "u", "v")) for l in h], [shown(f"{name}.crc{i}")[2] for i in (0, 1) if part]
    for x in (".json", ".txt", *((".crc0", ".crc1") if part else ())):
        os.unlink(name + x)
    return r


def verify(src, p, v, a, sub, t, old, out, target, copied, rules, work, log, watch):
    """Every check must pass. src is the hashed local copy of the original."""
    tb, pts, _ = old; frames = len(pts)

    def need(ok, why):
        if not ok:
            raise M.Failed(why)
    q = M.probe(out); nv, pic, na, ns, other = M.kinds(q)
    need(len(nv) == 1 and not pic and nv[0]["codec_name"] == "av1", "no AV1 track in the result")
    n = nv[0]
    need(len(na) == len(a) and len(ns) == len(sub), "a track is missing")
    need((n["width"], n["height"]) == (v["width"], v["height"]), "picture size changed")
    need(abs(M.sar(n) / M.sar(v) - 1) < .002, f"picture shape changed: {M.sar(v)} to {M.sar(n)}")
    need(M.rotation(n) == M.rotation(v), f"rotation changed: {M.rotation(v)} to {M.rotation(n)}")
    full = v.get("color_range") == "pc" or v["pix_fmt"] == "yuvj420p"
    need((n.get("color_range") == "pc") == full, "colour range changed")
    for k, table in (("color_space", M.CM), ("color_primaries", M.CP), ("color_transfer", M.CT)):
        need(table.get(n.get(k), 2) == table.get(v.get(k), 2), f"{k} changed: {v.get(k)} to {n.get(k)}")
    op = packets(out, "v", 0); ov = [x[0] for x in op]
    need(len(ov) == frames, f"frame count: {len(ov)} instead of {frames}")
    need(max(abs((x - ov[0]) - float((y - pts[0]) * tb)) for x, y in zip(ov, pts)) < .002, "frame times changed")
    need(abs(op[-1][1] - t["hold"]) < .002, f"the last picture stays for {op[-1][1]:.3f} instead of {t['hold']:.3f} s")
    shift = ov[0] - float(pts[0] * tb)   # new clock minus old clock
    c1, c2 = p.get("chapters", []), q.get("chapters", [])
    need(len(c1) == len(c2) and all(abs(float(y["start_time"]) - max(0, float(x["start_time"]) + shift)) < .05 and x.get("tags", {}).get("title", "") == y.get("tags", {}).get("title", "") for x, y in zip(c1, c2)), "chapters changed")
    for i, s in enumerate(sub):
        x, y = ([z for z in copied_packets(f, "s", i) if z[2] > (2 if s["codec_name"] == "mov_text" else 0)] for f in (src, out))   # MP4 fills the time between two lines with empty ones
        need(M.marks(s) == M.marks(ns[i]), "language or flags of the subtitles changed")
        need(len(x) == len(y) and all(k[3] == g[3] and abs(g[0] - k[0] - shift) < .005 and abs(g[1] - k[1]) < .005 for k, g in zip(x, y)), "subtitles changed")
    for i, s in enumerate(a):
        x, y = packets(src, "a", i), packets(out, "a", i)
        need(bool(x) and bool(y), "an audio track is empty")
        need(na[i].get("channels") == s["channels"], f"{s['channels']} sound channels became {na[i].get('channels')}")
        ea, eb = envelope(src, i, int(s["sample_rate"]), -shift, s["channels"]), envelope(out, i, int(na[i]["sample_rate"]), 0, s["channels"])
        if i in copied:
            if not src.lower().endswith(".ts"):
                h1, h2 = ([y[3] for y in copied_packets(z, "a", i)] for z in (src, out))
                if s["codec_name"] in ("ac3", "eac3", "mp3", "mp2") and h1[1:] == h2:   # a cut-off first piece that no player can use
                    h1, x = h1[1:], x[1:]
                need(h1 == h2, "copied audio differs")
            need(abs(y[0][0] - x[0][0] - shift) < .025, f"audio offset changed by {y[0][0] - x[0][0] - shift:.3f} s")
            need(abs(sum(y[-1]) - sum(x[-1]) - shift) < .12, f"audio end moved by {sum(y[-1]) - sum(x[-1]) - shift:.3f} s")
        else:
            l1, l2 = loudness(src, i), loudness(out, i); need(abs(l1[0] - l2[0]) < 1.0, f"loudness changed: {l1[0]} to {l2[0]} dB")
            need(abs(y[0][0]) < .05, f"audio starts at {y[0][0]:.3f} s")   # filled with silence from the start
            need(abs(len(ea) - len(eb)) * STEP / 8000 < .1, f"audio length changed: {len(ea) * STEP / 8000:.2f} to {len(eb) * STEP / 8000:.2f} s")
        far, match, places = sound_shift(ea, eb)
        same = i in copied and not src.lower().endswith(".ts")   # then every packet was compared already
        need(places or same or loudness(src, i)[0] < -50, "the sound has nothing to compare it by")
        need(far <= .015 and match >= .8, f"the sound does not line up: {far * 1000:.0f} ms, match {match:.2f}")
        need(M.marks(s)[0] == M.marks(na[i])[0], "audio language changed")
    saved = 1 - os.path.getsize(out) / os.path.getsize(src)
    if saved < rules.saving:   # nothing is wrong with it, the samples only promised more
        raise M.Skip(f"would save too little (the finished file needs {1 - saved:.0%})")
    fresh = [y for i in range(len(a)) if i not in copied or src.lower().endswith(".ts") for y in ("-map", f"0:a:{i}")]   # copied sound is identical, its flaws included
    fresh += ["-f", "null", "-"] if fresh else []
    crc = f"{work}/check.crc"; watch.step("play", frames)
    r = M.run([M.FF + "ffmpeg", "-v", "error", *watch.flags(), "-xerror", "-y", "-noautorotate", "-threads", str(M.LP), "-i", M.u(out), "-map", "0:v:0", "-fps_mode", "passthrough", "-c:v", "rawvideo", "-f", "framecrc", M.u(crc), *fresh], 7200)
    need(not r.stderr.strip(), "playback errors: " + r.stderr); new = shown(crc); need(len(new[1]) == frames, "not every frame can be decoded"); os.unlink(crc)
    groups = final_pictures(t, frames); pick = sum(groups, [])
    f, psnr = compare(src, out, v, work, old, new, [float(x["format"].get("start_time") or 0) for x in (p, q)], watch, log); dip, dip_at = worst_frame(psnr); watch.step("score")
    M.together(lambda x: M.pictures(x[0], v, pick, f"{work}/{x[1]}", x[0] == out), ((src, "r"), (out, "d")))
    need(dip >= DIP, f"broken frames: PSNR down to {dip:.0f} dB")
    need(len(os.listdir(f"{work}/r")) == len(os.listdir(f"{work}/d")) == len(pick), "could not read the frames to compare")
    one = M.together(lambda i: M.ssimu2(f"{work}/r/{i}.png", f"{work}/d/{i}.png"), range(1, len(pick) + 1))
    shutil.rmtree(f"{work}/r"); shutil.rmtree(f"{work}/d")
    at = lambda k: round(float((pts[min(k, frames - 1)] - pts[0]) * tb), 3)   # seconds from the first picture on
    one = iter(one); places = [[(at(k), next(one)) for k in x] for x in groups]; s = [sum(q for _, q in x) / len(x) for x in places]
    worst, worst_at = worst_second(f, max(1, round(float(t["fps"]) / 6)))   # every sixth frame has a value
    need(sum(f) / len(f) >= 80 and worst >= 45, f"a broken section: VMAF average {sum(f) / len(f):.0f}, worst second {worst:.0f}")
    k = len(s)
    log(f"final: average {sum(s) / k:.1f}, worst {min(s):.1f}, VMAF {sum(f) / len(f):.1f} (worst second {worst:.0f}), worst frame {dip:.0f} dB, saves {saved:.0%}")
    return dict(score=round(sum(s) / k, 2), score_low=round(min(s), 2), vmaf=round(sum(f) / len(f), 2), vmaf_worst_second=round(worst, 1), vmaf_worst_at=at(6 * worst_at), frame_worst=round(dip, 1), frame_worst_at=at(dip_at), scenes=[[(k, round(q, 2)) for k, q in x] for x in places], saved=round(saved, 4), ok=sum(s) / k >= rules.score and min(s) >= rules.score_min)


def sweep(workdir):
    """Remove the work folders of runs that were killed. A running one holds its lock."""
    for n in os.listdir(workdir):
        if n.startswith("job-") and n.endswith(".lock"):
            try:
                fd = os.open(os.path.join(workdir, n), os.O_RDWR)
            except FileNotFoundError:
                continue
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                shutil.rmtree(os.path.join(workdir, n[:-5]), ignore_errors=True)
                os.unlink(os.path.join(workdir, n))
            except (BlockingIOError, FileNotFoundError):
                pass
            finally:
                os.close(fd)


@contextlib.contextmanager
def there(path):
    """The original can be moved, deleted or exchanged at any time. Then that is the reason, no matter what the error says."""
    try:
        yield
    except Exception as e:
        try:
            s = swap.fresh(path)
        except (FileNotFoundError, NotADirectoryError):
            s = None
        if s is None:
            raise M.Skip("the file is gone") from None
        if isinstance(e, OSError) and e.errno == errno.ESTALE:
            raise M.Skip("changed while it was being read") from None
        raise


def process(path, workdir, rules=None, log=print, keep=None, watch=None):
    t0 = time.time(); cpu = sum(os.times()[:4]); watch = watch or Watch(); path = os.path.abspath(path); rules = rules or Rules()
    try:
        s = os.lstat(path)
    except FileNotFoundError:
        raise M.Skip("the file is gone") from None
    if not os.path.isfile(path) or os.path.islink(path):
        raise M.Skip("not a regular file")
    if s.st_nlink != 1:
        raise M.Skip("has other hard links")
    if s.st_size < rules.min_size:
        raise M.Skip("too small to be worth it")
    with there(path):
        ident = swap.identity(path); p = M.probe(path); watch.facts.update(M.facts(path, p), old_bytes=s.st_size, rules=RULES, version=M.VERSION, lp=M.LP, parallel=M.PARALLEL); v, a, sub, target = M.eligible(path, p)
    if rules.simple and not M.simple(path, p):
        raise M.Skip("not one of the simple files")
    final = M.final_name(path, target)
    if final != path and os.path.lexists(final):
        raise M.Skip("a file with the new name already exists")
    if shutil.disk_usage(workdir).free < 3 * s.st_size + 5e9:
        raise RuntimeError("work disk too full")
    sweep(workdir)
    work = tempfile.mkdtemp(prefix="job-", dir=workdir); alive = os.open(work + ".lock", os.O_RDWR | os.O_CREAT, 0o600); fcntl.flock(alive, fcntl.LOCK_EX)
    try:
        watch.folder = work; watch.facts.update(M.versions()); watch.step("copy"); src = f"{work}/src{os.path.splitext(path)[1].lower()}"
        with there(path):
            sha = copy_hashed(path, src)
            if swap.identity(path) != ident or os.path.getsize(src) != ident["size"]:
                raise M.Skip("changed while it was being read")
        watch.step("check"); M.all_played(src, p); t = M.timing(src, v); watch.facts["video_bytes"] = t["video_bytes"]; watch.step("check", t["packets"])
        if src.endswith(".mkv") and M.linked_chapters(src):
            raise M.Skip("linked or ordered chapters")
        t["times"] = M.scan(src, v, a, float(p["format"].get("duration") or 0), work, watch.tell)   # AVI and VC-1 only store when a frame is decoded, and it is shown later
        crf, _ = search(src, p, v, t, rules, work, log, watch); missed = []
        for attempt in range(3):
            ivf, crc, out = f"{work}/v.ivf", f"{work}/s.crc", f"{work}/out.{target}"
            watch.step("encode", t["packets"], f"crf {crf}"); M.encode(src, v, t["fps"], crf, ivf, crc=crc, progress=watch.flags())
            old = tb, pts, _ = shown(crc); os.unlink(crc); lost = t["packets"] - len(pts)
            if abs(lost) > max(3, t["packets"] // 1000):
                raise M.Skip(f"stored and shown frames differ: {t['packets']} and {len(pts)}")
            if any(y <= x for x, y in zip(pts, pts[1:])):
                raise M.Skip("frame times that do not increase")
            watch.step("verify"); copied = mux(src, p, v, a, sub, tb, pts, t["hold"], ivf, out, target); os.unlink(ivf)
            new = swap.sha256(out); size = os.path.getsize(out) / s.st_size; watch.tried(crf, None, None, size, "all")
            r = verify(src, p, v, a, sub, t, old, out, target, copied, rules, work, log, watch); watch.tried(crf, r["score"], r["score_low"], size, "all")
            if r["ok"]:
                break
            if crf <= rules.crf_min or attempt == 2:
                raise M.Failed("the finished file scored too low")
            missed.append((crf, min(r["score"] - rules.score, r["score_low"] - rules.score_min))); crf = next_crf(missed, rules)
            log(f"trying again with crf {crf}")
        if swap.sha256(src, drop_cache=True) != sha or swap.sha256(out, drop_cache=True) != new:
            raise RuntimeError("a local file changed by itself, check this machine's disk and memory")
        r.update(crf=crf, attempts=attempt + 1, frames=len(pts), lost=lost, old_bytes=s.st_size, new_bytes=os.path.getsize(out), sha_old=sha, sha_new=new, seconds=round(time.time() - t0), final=final)
        if keep:
            watch.step("store"); store(out, keep, new, log)
        return r
    finally:
        watch.step(None); watch.facts["cpu"] = round(sum(os.times()[:4]) - cpu, 1); shutil.rmtree(work); os.unlink(work + ".lock"); os.close(alive)


def scrub(text, path):
    """File names stay out of the output, which usually ends up in a central log. The state folder has them. Only then is a long text cut, half a name would not be found any more."""
    path = os.path.abspath(path); top = "/".join(path.split("/")[:3]); names = {path, os.path.dirname(path), os.path.basename(path), os.path.splitext(os.path.basename(path))[0]}
    ways = lambda x: {x, os.fsencode(x).decode(errors="replace"), ascii(x)[1:-1], repr(x)[1:-1]}   # the ways tools and Python write unusual letters
    for x in sorted(set().union(*map(ways, names)), key=len, reverse=True):
        text = text.replace(x, "<file>") if len(x) > 1 else text
    for x in ways(top) | {"<file>/"}:   # a tool cut the name itself
        text = re.sub(re.escape(x) + r"[^\n]*", "<file>", text)
    text = " ".join(text.split())
    return text if len(text) <= 600 else text[:150] + " ... " + text[-440:]


def main():
    A = argparse.ArgumentParser(description=__doc__)
    A.add_argument("file"); A.add_argument("--work", required=True, help="scratch folder on a local disk"); A.add_argument("--keep", help="save the result here")
    x = A.parse_args(); path = os.path.abspath(x.file); ident = hashlib.sha256(os.fsencode(path)).hexdigest()[:12]; code = 0
    try:
        r = dict(result="good", **process(path, x.work, None, lambda m: print(ident, scrub(str(m), path), file=sys.stderr, flush=True), x.keep)); r.pop("final")
    except (M.Skip, M.Failed) as e:
        r, code = dict(result=type(e).__name__.lower(), reason=str(e)), 3
    except Exception as e:
        r, code = dict(result="error", reason=swap._why(e)), 1
    print(json.dumps({"id": ident, **{k: scrub(v, path) if isinstance(v, str) else v for k, v in r.items()}})); return code


if __name__ == "__main__":
    sys.exit(main())
