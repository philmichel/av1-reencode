"""Two pages: an overview of what the workers do, and one for comparing finished videos with their originals. They read the database, the library and the staging folder, and write only one thing, the verdict of the person who looks.

web.py --library DIR --staging DIR --cache DIR [--listen 127.0.0.1] [--port 8080]

A browser cannot keep two videos on the same frame. So both versions go into one video, the original above the new one, and the page takes that picture apart again. Below them is a strip with the number of the frame in black and white blocks, so the page knows which frame it shows and can ask for exactly that one without compressing it again.
There is no login. It has to run behind something that asks for one."""
import argparse, bisect, collections, contextlib, hashlib, http.server, json, os, re, shutil, stat, sys, threading, time, traceback, urllib.parse
from fractions import Fraction
import fleet, job, media as M, swap

BITS, STRIP = 12, 16   # of the frame number inside a clip, and the height of its strip in pixels
SECONDS = 8            # of one clip
WIDE = 2560            # larger pictures are played smaller, most computers cannot play two of them in one. The still pictures keep their size
KEEP = float(os.environ.get("AV1_REENCODE_CACHE", "20")) * 1e9   # of clips and pictures
JOBS = threading.Semaphore(int(os.environ.get("AV1_REENCODE_PARALLEL", "3")))
FEW = ["-threads", "8"]   # every thread holds pictures. With one for each core of a big computer a clip needs more than twice the memory and is not made faster
HERE = os.path.dirname(os.path.abspath(__file__))


class Missing(Exception):
    pass


def ffmpeg(*a, timeout=300):
    with JOBS:
        M.run([M.FF + "ffmpeg", "-v", "error", "-nostdin", "-y", "-filter_complex_threads", "8", *map(str, a)], timeout)


class Pair:
    """An original and its new version. They have the same frames, that was checked when the video was made, so frame k of one belongs to frame k of the other."""
    def __init__(self, old, new, shift=None):
        self.old, self.new, self.shift = old, new, {} if shift is None else shift
        p, q = M.probe(old), M.probe(new); self.v, self.n = (M.kinds(x)[0][0] for x in (p, q))
        rows = sorted(x[0] for x in job.packets(new, "v", 0)); self.times = [x - rows[0] for x in rows]
        self.rate = Fraction((len(rows) - 1) / self.times[-1]).limit_denominator(1001); self.fps = float(self.rate); self.sound = bool(M.kinds(q)[2])
        self.start = [self.first(f, s) - float(s["format"].get("start_time") or 0) for f, s in ((old, p), (new, q))]
        turned = M.rotation(self.v) % 180 != 0; w, h = self.v["width"], self.v["height"]; sar = float(M.sar(self.v))
        self.w, self.h, self.sar = (h, w, 1 / sar) if turned else (w, h, sar)
        self.w, self.h = self.w // 2 * 2, self.h // 2 * 2
        hd = max(self.w, self.h) >= 1280; self.matrix = {"bt709": "bt709", "smpte170m": "smpte170m", "bt470bg": "bt470bg"}.get(self.v.get("color_space"), "bt709" if hd else "smpte170m")
        self.exact = os.path.splitext(old)[1].lower() in (".mp4", ".m4v", ".mov", ".mkv")   # the others jump to somewhere near the wanted place
        self.full = self.v.get("color_range") == "pc" or self.v["pix_fmt"] == "yuvj420p"

    @staticmethod
    def first(path, p):
        """When the first picture is shown. Some files store pictures in another order, and some start late."""
        i = M.kinds(p)[0][0]["index"]
        r = M.run([M.FF + "ffprobe", "-v", "error", "-select_streams", str(i), "-read_intervals", "%+#24", "-show_entries", "frame=best_effort_timestamp_time", "-of", "csv=p=0", M.u(path)], 120, ok=(0, 1)).stdout
        x = [float(m) for m in re.findall(r"^(-?[\d.]+)", r, re.M)]
        if not x:
            raise Missing("no picture found")
        return min(x)

    def at(self, t):
        """The frame closest to second t."""
        i = min(len(self.times) - 1, bisect.bisect_left(self.times, t)); return i - (i > 0 and t - self.times[i - 1] < self.times[i] - t)

    def seek(self, side, k):
        """Where to jump to, and how long after that the wanted frame comes. The moment lies between frame k - 1 and frame k, so that k is the first one to come."""
        t = max(0, self.start[side] + (self.times[k - 1] + self.times[k]) / 2) if k > 0 else 0
        early = 0 if side or self.exact else min(t, 10)
        return (["-ss", f"{t - early:.6f}"] if t > early else []), early

    def inputs(self, k):
        """shift: when the original still starts beside the wanted frame, by how many."""
        (a, early), (b, _) = self.seek(0, min(len(self.times) - 1, max(0, k + self.shift.get(k, 0)))), self.seek(1, k)
        return [*a, *FEW, "-i", M.u(self.old), *b, *FEW, "-i", M.u(self.new)], f"select='gte(t,{early:.6f})'," if early else ""

    def both(self, wait, n, tail):
        """Filters that bring both to the same form. Numbers instead of times: frame 5 meets frame 5, whatever the clock of the file says."""
        r = "full" if self.full else "limited"; one = f"scale=in_range={r}:out_range={r}:in_color_matrix={self.matrix}:out_color_matrix={self.matrix},format=yuv420p10le,crop={self.w}:{self.h}:0:0,setsar=1,settb=1/1000,setpts=N,trim=end_frame={n}"
        return f"[0:V:0]{wait}{one}[a];[1:V:0]{one}[b];" + tail

    def clip(self, k, n, out):
        """n frames from k on, as a video that every browser can play. Returns how sure it is that the frames belong together."""
        f = min(1, WIDE / max(self.w, self.h)); w, h = (int(x * f) // 2 * 2 for x in (self.w, self.h)); fit = f"scale={w}:{h}:flags=bicubic" if f < 1 else "null"
        size = max(8, min(32, w // BITS)); small = "scale=64:36:flags=area,format=gray"
        num = f"color=black:s={w}x{STRIP}:r=25,format=yuv420p10le,geq=lum='if(lt(X,{size * BITS}),if(mod(floor(N/pow(2,floor(X/{size}))),2),{1023 if self.full else 940},{0 if self.full else 64}),{0 if self.full else 64})':cb=512:cr=512,settb=1/1000,setpts=N,trim=end_frame={n}[s]"
        g = lambda wait: self.both(wait, n, f"[a]split[a1][a2];[b]split[b1][b2];{num};[a1]{fit}[a3];[b1]{fit}[b3];[a3][b3][s]vstack=inputs=3,settb={self.rate.denominator}/{self.rate.numerator},setpts=N,format=yuv420p[v];[a2]{small}[x];[b2]{small}[y]")
        for again in (True, False):
            sound = ["-map", "1:a:0", "-c:a", "aac", "-b:a", "192k", "-ac", "2", "-t", f"{n / self.fps:.3f}"] if self.sound else []
            files, wait = self.inputs(k)
            try:
                ffmpeg(*files, "-filter_complex", g(wait), "-map", "[v]", "-r", self.rate, "-c:v", "libx264", "-threads", "12", "-preset", "veryfast", "-crf", "13", "-maxrate", "60M", "-bufsize", "60M", "-g", "12",
                       "-color_range", "pc" if self.full else "tv", "-colorspace", self.matrix, "-color_primaries", self.matrix, "-color_trc", self.matrix, *sound, "-movflags", "+faststart", "-f", "mp4", M.u(out),
                       *(y for s in "xy" for y in ("-map", f"[{s}]", "-fps_mode", "passthrough", "-f", "rawvideo", M.u(f"{out}.{s}"))))
                a, b = (open(f"{out}.{s}", "rb").read() for s in "xy")
            finally:
                for s in "xy":
                    with contextlib.suppress(FileNotFoundError):
                        os.unlink(f"{out}.{s}")
            d, sure = beside(a, b)
            if d and again:
                self.shift[k] = self.shift.get(k, 0) + d; continue
            return dict(frames=len(b) // (64 * 36), block=size, sure=sure and not d and len(a) == len(b))

    def still(self, k, out):
        """Frame k of both, not compressed again, one above the other."""
        files, wait = self.inputs(k); g = self.both(wait, 1, f"[a][b]vstack,scale=in_range={'full' if self.full else 'limited'}:out_range=full:in_color_matrix={self.matrix}:flags=accurate_rnd+full_chroma_int,format=rgb24[v]")
        ffmpeg(*files, "-filter_complex", g, "-map", "[v]", "-frames:v", 1, "-c:v", "png", "-compression_level", 1, "-f", "image2", "-update", 1, M.u(out))


def beside(a, b, most=12, size=64 * 36):
    """How many frames the first of two videos is ahead, from small grey pictures, and whether that is certain. Where nothing moves, nobody can tell, and it does not matter."""
    A, B = ([x[i:i + size] for i in range(0, len(x) - size + 1, size)] for x in (a, b)); n = min(len(A), len(B)); cost = {}
    look = range(most, n - most, max(1, n // 40))
    if not look:
        return 0, False
    for d in range(-most, most + 1):
        cost[d] = sum(sum(abs(x - y) for x, y in zip(A[i + d][::3], B[i][::3])) for i in look) / len(look) / (size / 3)
    best = min(cost, key=lambda d: (cost[d], abs(d))); rest = min(c for d, c in cost.items() if d)
    if best and cost[best] < .8 * cost[0]:
        return best, True
    return 0, cost[0] <= rest + .1 and cost[0] < 8


class Cache:
    """Files that are made once. Two requests for the same one wait for each other, the oldest ones go first."""
    def __init__(self, folder):
        self.d, self.lock, self.busy, self.info = os.path.join(folder, "av1-reencode-clips"), threading.Lock(), collections.defaultdict(threading.Lock), {}
        os.makedirs(self.d, exist_ok=True)
        if os.path.islink(self.d):
            raise RuntimeError(self.d + " must not be a link")
        for e in list(os.scandir(self.d)):   # left over from last time, only names that this program gives. Of a link only the link goes
            if re.fullmatch(r"[0-9a-f]{24}\.(mp4(\.part(\.[xy])?)?|png(\.part)?)", e.name) and not e.is_dir(follow_symlinks=False):
                os.unlink(e.path)

    def get(self, key, ext, make):
        name = hashlib.sha256(key.encode()).hexdigest()[:24] + ext; p = os.path.join(self.d, name)
        with self.busy[name]:
            with self.lock:   # trim() must not take it away in between
                if (r := self.info.get(name)) is not None:
                    os.utime(p)
            if r is None:
                self.trim()
                try:
                    r = make(p + ".part") or {}
                    os.rename(p + ".part", p)
                finally:
                    with contextlib.suppress(FileNotFoundError):
                        os.unlink(p + ".part")
                with self.lock:
                    self.info[name] = r
            return name, r

    def trim(self):
        with self.lock:
            x = sorted((os.stat(os.path.join(self.d, n)).st_mtime, n) for n in list(self.info) if os.path.exists(os.path.join(self.d, n))); full = sum(os.path.getsize(os.path.join(self.d, n)) for _, n in x)
            for t, n in x:
                if full < KEEP or time.time() - t < 120:
                    break
                full -= os.path.getsize(os.path.join(self.d, n)); os.unlink(os.path.join(self.d, n)); self.info.pop(n, None)


# what makes a finished video worth a look, the lowest value first
WORTH = (("lowest average", lambda v: v["score"]), ("weakest sample", lambda v: v["score_low"]), ("worst second", lambda v: v["vmaf_worst_second"]), ("shrunk the most", lambda v: -v["saved"]),
         ("lowest average in 4K", lambda v: v["score"] if max(v["width"], v["height"]) >= 3840 else None), ("lowest average in an old format", lambda v: v["score"] if v["codec"] != "h264" else None))


def worth(videos, rounds=2):
    """The order of the list: first the leaders of every measure in turn, each with the reason, then the others, the weakest first. The ones with a verdict last."""
    left, out = sorted(videos, key=lambda v: (v["good"] is not None, v["score_low"] or 0)), []
    for why, value in WORTH * rounds:
        known = []
        for v in left:
            with contextlib.suppress(TypeError):   # an old note can lack a number
                if v["good"] is None and (x := value(v)) is not None:
                    known.append((x, v["v"], v))
        if known:
            v = min(known, key=lambda k: k[:2])[2]; left.remove(v); out.append(dict(v, why=why))
    return out + left


class Site:
    def __init__(self, x):
        self.F = fleet.Folder(x.staging, x.library); self.max_staged = x.max_staged * 1e9; self.cache = Cache(x.cache); self.pairs, self.shifts, self.lock = {}, collections.defaultdict(dict), threading.Lock(); self.local = threading.local()

    def db(self, fn):
        if not hasattr(self.local, "db"):
            self.local.db = fleet.DB(5)
        return self.local.db(fn)

    def videos(self):
        """Everything that is finished and still has its original."""
        rows = self.db(lambda c: c.execute("""SELECT f.id, f.token, f.result, f.changed, v.good, v.place, v.note, v.at FROM files f
            LEFT JOIN LATERAL (SELECT * FROM verdicts v WHERE v.token = f.token ORDER BY n DESC LIMIT 1) v ON true
            WHERE f.state IN ('ready', 'attention') AND f.here AND f.result IS NOT NULL""").fetchall())
        out = []
        for r in rows:
            q = r["result"]; name = None
            with contextlib.suppress(Exception):
                name = os.path.relpath(self.F.path(r["id"]), self.F.library)
            if name is None:
                continue
            out.append(dict(v=f"{r['id']}-{r['token']}", name=name, finished=r["changed"].timestamp(), good=r["good"], place=r["place"], note=r["note"], scenes=self.scenes(q),
                            **{k: q.get(k) for k in ("old_bytes", "new_bytes", "saved", "score", "score_low", "vmaf", "vmaf_worst_second", "vmaf_worst_at", "frame_worst", "frame_worst_at", "crf", "codec", "width", "height", "fps", "duration", "frames", "node", "version", "attempts")}))
        return worth(out)

    def name(self, ident):
        try:
            return os.path.relpath(self.F.path(ident), self.F.library)
        except Exception:   # gone from the list, or the list is just being written
            return ident

    def overview(self):
        """Everything for the overview. Times are seconds since 1970."""
        def q(c):
            c.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")   # everything from the same moment
            rows = lambda s: c.execute(s).fetchall(); one = lambda s: c.execute(s).fetchone(); T = lambda x: f"extract(epoch FROM {x})::float"
            # an encode counts once, and only if its file still has that result
            sizes = "coalesce(sum((r.facts->>'old_bytes')::float), 0) AS old, coalesce(sum((r.facts->>'new_bytes')::float), 0) AS new"; ready = "FROM runs r JOIN files f USING (token) WHERE r.outcome = 'ready' AND f.state IN ('ready', 'publishing', 'done', 'attention') AND r.facts ? 'new_bytes'"
            w = one(f"SELECT {T('now()')} AS now, least(86400, {T('now() - min(started)')}) AS w FROM runs"); recent = f"> now() - make_interval(secs => {w['w'] or 0})"
            r = dict(now=w["now"], window=w["w"], states=rows("SELECT state, count(*) AS n, sum(size)::float AS size FROM files WHERE here GROUP BY 1"), finished=one(f"SELECT count(*) AS n, {sizes} {ready}"),
                        handled=one(f"SELECT coalesce(sum(coalesce((r.facts->>'old_bytes')::float, f.size)), 0)::float AS x FROM runs r LEFT JOIN files f USING (id) WHERE r.outcome IN ('ready', 'skipped', 'failed') AND r.ended {recent}")["x"],
                        saved=one(f"SELECT coalesce(sum((r.facts->>'old_bytes')::float - (r.facts->>'new_bytes')::float), 0) AS x {ready} AND r.ended {recent}")["x"],
                        staged=dict(one(f"SELECT coalesce(sum((result->>'new_bytes')::float), 0) AS size FROM files WHERE state IN {fleet.HELD}"), max=self.max_staged, new=one(f"SELECT coalesce(sum((r.facts->>'new_bytes')::float), 0) AS x {ready} AND r.ended {recent}")["x"]),
                        published=one("SELECT count(*) AS n, coalesce(sum(old_bytes - new_bytes), 0)::float AS freed FROM published"), scan=(one(f"SELECT {T('max(at)')} AS at FROM scans") or {}).get("at"), lost=one("SELECT count(*) AS n FROM runs WHERE outcome = 'lost'")["n"],
                        trouble=rows(f"SELECT id, state, reason, {T('changed')} AS at, count(*) OVER () AS all FROM files WHERE state IN ('failed', 'error', 'attention') ORDER BY changed DESC LIMIT 200"),
                        reasons=rows(r"SELECT regexp_replace(reason, '( \(|:| around ).*$', '') AS why, count(*) AS n FROM files WHERE here AND state = 'skipped' GROUP BY 1 ORDER BY 2 DESC, 1 LIMIT 15"),
                        paused={x["worker"]: x["since"] for x in rows(f"SELECT worker, {T('since')} AS since FROM paused")},
                        workers=rows("SELECT DISTINCT ON (1) regexp_replace(name, '-[0-9]+$', '') AS worker, node, doing FROM programs WHERE kind = 'worker' AND seen > now() - interval '5 minutes' ORDER BY 1, seen DESC"),
                        now_running=rows(f"SELECT id, node, regexp_replace(worker, '-[0-9]+$', '') AS worker, step, share, detail, {T('started')} AS started, {T('since')} AS since, {T('seen')} AS seen, facts->'height' AS height, facts->'codec' AS codec, facts->'duration' AS duration, coalesce((SELECT size FROM files f WHERE f.token = runs.token), (facts->>'old_bytes')::float) AS size, facts->'tried' AS tried FROM runs WHERE ended IS NULL ORDER BY node, started"),
                        hours=rows(f"SELECT {T("date_trunc('hour', r.ended)")} AS at, count(*) AS n, sum((r.facts->>'old_bytes')::float - (r.facts->>'new_bytes')::float) AS saved {ready} GROUP BY 1 ORDER BY 1"),
                        last=rows(f"""SELECT f.id, r.node, {T('r.ended')} AS at, {T('r.ended - r.started')} AS took, r.facts, CASE WHEN f.here AND f.state IN ('ready', 'attention') THEN f.id || '-' || r.token END AS v, (SELECT good FROM verdicts v WHERE v.token = r.token ORDER BY n DESC LIMIT 1) AS good {ready} ORDER BY r.ended DESC LIMIT 300"""))
            # one letter per file in the order of the queue, and where in there the files with a name on the page are
            m = c.execute("""WITH q AS (SELECT id, state, row_number() OVER (ORDER BY priority DESC, id) AS n FROM files WHERE here)
                SELECT coalesce(string_agg(CASE WHEN state = 'queued' THEN '.' WHEN state = 'working' THEN 'w' WHEN state = 'skipped' THEN 's' WHEN state IN ('failed', 'error', 'attention') THEN 'f' ELSE 'r' END, '' ORDER BY n), '') AS map,
                coalesce(jsonb_object_agg(id, n - 1) FILTER (WHERE id = ANY(%s)), '{}') AS places FROM q""", ([x["id"] for x in r["now_running"] + r["last"]],)).fetchone()
            for x in r["now_running"] + r["last"]: x["place"] = m["places"].get(x["id"])
            return dict(r, map=m["map"])
        r = self.db(q)
        for x in r["last"]:
            q = x.pop("facts"); x.update({k: q.get(k) for k in ("old_bytes", "new_bytes", "score", "score_low", "vmaf_worst_second", "crf", "codec", "height", "duration")})
        for x in (*r["last"], *r["trouble"], *r["now_running"]):
            x["name"] = self.name(x["id"])
        return r

    def place(self, n, scan):
        """The video at this place of the map, as long as there was no scan since the map was drawn. Only a scan moves the places."""
        r = n >= 0 and self.db(lambda c: c.execute("""SELECT id, state, reason, result->'old_bytes' AS old_bytes, result->'new_bytes' AS new_bytes, CASE WHEN state IN ('ready', 'attention') AND result IS NOT NULL THEN id || '-' || token END AS v
            FROM files WHERE here AND %s = (SELECT coalesce(extract(epoch FROM max(at))::float::text, '') FROM scans) ORDER BY priority DESC, id OFFSET %s LIMIT 1""", (scan, n)).fetchone())
        if not r:
            raise Missing("there is no such place")
        r["name"] = self.name(r["id"]); return r

    def video(self, ident):
        """Everything that is known about one video."""
        def q(c):
            c.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"); T = lambda x: f"extract(epoch FROM {x})::float"
            f = c.execute(f"""SELECT id, token, here, size, (mtime_ns / 1e9)::float AS modified, state, reason, result, {T('changed')} AS changed, CASE WHEN here AND state IN ('ready', 'attention') AND result IS NOT NULL THEN id || '-' || token END AS v,
                CASE WHEN state = 'queued' THEN (SELECT count(*) FROM files g WHERE g.here AND g.state = 'queued' AND g.not_before <= now() AND (g.priority > f.priority OR g.priority = f.priority AND g.id < f.id)) END AS ahead, CASE WHEN state = 'queued' AND not_before > now() THEN {T('not_before')} END AS later FROM files f WHERE id = %s""", (ident,)).fetchone()
            if not f:
                raise Missing("this video is not there any more")
            return f, c.execute(f"SELECT token, node, {T('started')} AS started, {T('ended')} AS ended, outcome, reason, step, share, detail, facts FROM runs WHERE id = %s OR token = %s ORDER BY runs.started DESC LIMIT 10", (ident, f["token"])).fetchall(), \
                c.execute(f"SELECT good, place, note, {T('at')} AS at FROM verdicts WHERE token = %s ORDER BY n DESC LIMIT 1", (f["token"],)).fetchone()
        f, runs, verdict = self.db(q); token = f.pop("token"); facts = f.pop("result") or next((r["facts"] for r in runs if r["facts"] and (r["token"] == token or (r["ended"], r["outcome"]) == (f["changed"], f["state"]))), {})   # only of the run that decided, others may have seen an older file
        if not facts.get("codec") and f["here"]:   # no worker has looked at it yet
            with contextlib.suppress(Exception):
                p = self.F.path(ident); facts = {**facts, **M.facts(p, M.probe(p))} if self.F.inside(p) else facts
        now = {k: runs[0][k] for k in ("node", "step", "share", "detail")} if runs and f["state"] == "working" else None
        return dict(f, name=self.name(f["id"]), facts={k: facts.get(k) for k in FACTS}, needed=[job.Rules.score, job.Rules.score_min] if facts.get("rules") == job.RULES else None, scenes=self.scenes(facts) if facts.get("new_bytes") else [], now=now, verdict=verdict, runs=[{k: r[k] for k in ("node", "started", "ended", "outcome", "reason")} for r in runs])

    def metrics(self):
        """For Prometheus: only numbers, no names."""
        def q(c):
            rows = lambda s: c.execute(s).fetchall(); one = lambda s: c.execute(s).fetchone()["x"]
            states = rows("SELECT s AS state, count(f.id) AS n, coalesce(sum(f.size), 0)::bigint AS size FROM unnest(array['queued', 'working', 'ready', 'publishing', 'done', 'skipped', 'failed', 'error', 'attention']) s LEFT JOIN files f ON f.state = s AND (f.here OR s = 'attention') GROUP BY 1 ORDER BY 1")
            now = rows("SELECT DISTINCT ON (worker) worker, extract(epoch FROM coalesce(since, started))::float AS since, coalesce(share, 0)::float AS share FROM runs WHERE ended IS NULL AND seen > now() - interval '5 minutes' ORDER BY worker, started DESC, token"); label = str.maketrans({"\\": r"\\", '"': r'\"', "\n": r"\n"})
            return dict(**{k: [(f'{{state="{r["state"]}"}}', r[c]) for r in states] for k, c in (("files", "n"), ("file_bytes", "size"))},
                        runs_total=[(f'{{outcome="{r["outcome"]}"}}', r["n"]) for r in rows("SELECT s AS outcome, count(r.token) AS n FROM unnest(array['ready', 'skipped', 'failed', 'error', 'retry', 'stopped', 'lost']) s LEFT JOIN runs r ON r.outcome = s GROUP BY 1 ORDER BY 1")],
                        workers=[("", one("SELECT count(*) AS x FROM programs WHERE kind = 'worker' AND seen > now() - interval '5 minutes'"))],
                        publishers=[("", one("SELECT count(*) AS x FROM programs WHERE kind = 'publisher' AND doing <> 'stopped' AND seen > now() - interval '5 minutes'"))],
                        **{k: [(f'{{worker="{r["worker"].translate(label)}"}}', r[c]) for r in now] for k, c in (("step_started_timestamp_seconds", "since"), ("step_share", "share"))},
                        waiting_bytes=[("", one(f"SELECT coalesce(sum((result->>'new_bytes')::bigint), 0)::bigint AS x FROM files WHERE state IN {fleet.HELD}"))], replaced_files_total=[("", one("SELECT count(*) AS x FROM published"))],
                        saved_bytes_total=[("", one("SELECT coalesce(sum(old_bytes - new_bytes), 0)::bigint AS x FROM published"))], last_scan_timestamp_seconds=[("", one("SELECT coalesce(extract(epoch FROM max(at)), 0)::bigint AS x FROM scans"))])
        inside = os.listdir(self.F.root)
        if "farm.json" not in inside:   # an empty folder is left when it is not mounted. Better no numbers than wrong ones
            raise Missing("the staging folder is not there")
        r = dict(self.db(q), stopped=[("", int(os.path.basename(self.F.stop) in inside))], staging_free_bytes=[("", shutil.disk_usage(self.F.root).free)])
        return "".join(f"# TYPE av1_reencode_{k} {'counter' if k.endswith('_total') else 'gauge'}\n" + "".join(f"av1_reencode_{k}{label} {n}\n" for label, n in v) for k, v in r.items())

    @staticmethod
    def scenes(q):
        """Where the final check looked. Older results only have the places, not the scores."""
        if q.get("scenes"):
            return [dict(at=s[0][0], score=round(sum(x[1] for x in s) / len(s), 1), low=min(s, key=lambda x: x[1])[0], end=s[-1][0]) for s in q["scenes"]]
        if not (q.get("frames") and q.get("duration") and q.get("fps")):
            return []
        return [dict(at=round(s[0] / q["frames"] * q["duration"], 2), score=None, low=None, end=None) for s in job.final_pictures(dict(dur=q["duration"], fps=Fraction(q["fps"])), q["frames"])]

    def pair(self, v):
        if not (m := re.fullmatch(r"([0-9a-f]{16})-([0-9a-f]{16})", v)):
            raise Missing("no such video")
        f = self.db(lambda c: c.execute("SELECT size, mtime_ns FROM files WHERE id = %s AND token = %s", (m[1], m[2])).fetchone())
        if not f:
            raise Missing("this video is not there any more")
        with self.lock:
            old, new = self.F.path(m[1]), self.F.video(m[1], m[2]); s = swap.fresh(old) if os.path.isdir(os.path.dirname(old)) else None
            if not new or s is None or not stat.S_ISREG(s.st_mode) or not self.F.inside(old):
                raise Missing("the original or the new video is gone")
            if (s.st_size, s.st_mtime_ns) != (f["size"], f["mtime_ns"]):
                raise Missing("the original has changed since")
            if v not in self.pairs:
                if len(self.pairs) > 30:
                    self.pairs.pop(next(iter(self.pairs)))
                self.pairs[v] = Pair(old, new, self.shifts[v])
            return self.pairs[v]

    def clip(self, v, k=None, t=0):
        """The clip that contains frame k or second t. Clips lie on a fixed grid, so the next one fits exactly behind it."""
        p = self.pair(v); n = min(2 ** BITS - 1, max(1, round(SECONDS * p.fps))); at = min(len(p.times) - 1, max(0, p.at(t) if k is None else k)); k = at // n * n; n = min(n, len(p.times) - k)
        name, r = self.cache.get(f"{v} {k} {n}", ".mp4", lambda out: p.clip(k, n, out))
        return dict(url=f"media/{name}", at=at, first=k, frames=r["frames"], times=[round(x, 3) for x in p.times[k:k + n]], sure=r["sure"], fps=p.fps, total=len(p.times), length=p.times[-1], w=p.w, h=p.h, sar=p.sar, bits=BITS, strip=STRIP, sound=p.sound, block=r["block"])

    def at(self, v, t):
        """The frame at second t. Only the times of the frames know that, they may lie unevenly."""
        p = self.pair(v); k = p.at(t); return dict(k=k, t=round(p.times[k], 3))

    def still(self, v, k):
        p = self.pair(v)
        if not 0 <= k < len(p.times):
            raise Missing("no such frame")
        n = max(1, round(SECONDS * p.fps)); s = p.shift.get(k // n * n, 0)
        if s:
            p.shift[k] = s
        return self.cache.get(f"{v} still {k} {s}", ".png", lambda out: p.still(k, out))[0]

    def verdict(self, q):
        m = re.fullmatch(r"([0-9a-f]{16})-([0-9a-f]{16})", str(q.get("v")))
        if not m or type(q.get("good")) is not bool:
            raise Missing("a verdict needs a video and an answer")
        k = q.get("k"); p = self.pair(m[0]).times if k is not None else []; place = p[k] if type(k) is int and 0 <= k < len(p) else None; note = str(q.get("note") or "")[:2000] or None
        def put(c):
            f = c.execute("SELECT state FROM files WHERE id = %s AND token = %s FOR UPDATE", (m[1], m[2])).fetchone()
            if not f:
                raise Missing("this video is not there any more")
            if f["state"] == "publishing":   # an answer now would look as if it still counted
                raise Missing("the original is being replaced right now")
            c.execute("INSERT INTO verdicts (id, token, good, place, blind, note) VALUES (%s, %s, %s, %s, %s, %s)", (m[1], m[2], q["good"], place, bool(q.get("blind")), note))
        self.db(put)

    def pause(self, q):
        """A paused worker finishes its video and takes no other one. '*' is for all of them, and does not change what was said about a single one."""
        w = q.get("worker")
        if not isinstance(w, str) or not re.fullmatch(r"\*|[A-Za-z0-9._-]{1,253}", w) or type(q.get("paused")) is not bool:
            raise Missing("this needs a worker and an answer")
        def put(c):
            known = w == "*" or c.execute("SELECT 1 FROM programs WHERE kind = 'worker' AND regexp_replace(name, '-[0-9]+$', '') = %s", (w,)).fetchone()
            if known and q["paused"]:
                c.execute("INSERT INTO paused (worker) VALUES (%s) ON CONFLICT DO NOTHING", (w,))
            elif q["paused"] or not c.execute("DELETE FROM paused WHERE worker = %s", (w,)).rowcount and not known:
                raise Missing("there is no such worker")
        self.db(put)


FACTS = "target type codec width height fps duration video_bytes sound crf svt preset score score_low vmaf vmaf_worst_second vmaf_worst_at frame_worst frame_worst_at frames lost old_bytes new_bytes times tried".split()


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version, server_version, sys_version, site = "HTTP/1.1", "av1-reencode", "", None

    def log_message(self, *a):   # the address of a request tells which video somebody looks at
        pass

    def answer(self, code, body=b"", kind="application/json", **more):
        body = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code); self.send_header("Content-Type", kind); self.send_header("Content-Length", str(len(body)))
        for k, v in {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer", **{k.replace("_", "-"): v for k, v in more.items()}}.items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def guarded(self, fn):
        try:
            fn()
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except Missing as e:
            self.answer(404, dict(error=str(e)))
        except Exception as e:
            why = fleet.clean(swap._why(e), self.site.F.library); print(time.strftime("%H:%M:%S"), type(e).__name__, " < ".join(f"{os.path.basename(q.filename)}:{q.lineno}" for q in reversed(traceback.extract_tb(e.__traceback__))), why, file=sys.stderr, flush=True)
            with contextlib.suppress(OSError):
                self.answer(500, dict(error=why[:300]))

    def do_GET(self):
        self.guarded(self.get)

    do_HEAD = do_GET

    def do_POST(self):
        self.guarded(self.post)

    def get(self):
        u = urllib.parse.urlsplit(self.path); q = dict(urllib.parse.parse_qsl(u.query)); S = self.site
        if u.path in ("/", "/compare"):
            with open(os.path.join(HERE, "overview.html" if u.path == "/" else "page.html"), "rb") as f:
                return self.answer(200, f.read(), "text/html; charset=utf-8", Content_Security_Policy="default-src 'none'; img-src 'self' blob: data:; media-src 'self' blob:; connect-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
        if u.path == "/favicon.ico":
            return self.answer(204)
        if u.path == "/healthz":
            return self.answer(200, dict(ok=True))
        if u.path == "/metrics":
            return self.answer(200, S.metrics().encode(), "text/plain; version=0.0.4")
        if u.path == "/api/overview":
            return self.answer(200, S.overview())
        if u.path == "/api/place":
            return self.answer(200, S.place(int(q.get("n", -1)), q.get("scan", "")))
        if u.path == "/api/video":
            return self.answer(200, S.video(q.get("id", "")))
        if u.path == "/api/videos":
            return self.answer(200, S.videos())
        if u.path == "/api/clip":
            return self.answer(200, S.clip(q.get("v", ""), int(q["k"]) if "k" in q else None, float(q.get("t", 0))))
        if u.path == "/api/at":
            return self.answer(200, S.at(q.get("v", ""), float(q.get("t", 0))))
        if u.path == "/api/still":
            k = int(q.get("k", -1)); return self.file(S.still(q.get("v", ""), k), "image/png", Frame_Time=f"{S.pair(q['v']).times[k]:.3f}")
        if m := re.fullmatch(r"/media/([0-9a-f]{24}\.mp4)", u.path):
            return self.file(m[1], "video/mp4")
        self.answer(404, dict(error="nothing here"))

    def file(self, name, kind, **more):
        try:
            f = open(os.path.join(self.site.cache.d, name), "rb")
        except FileNotFoundError:
            raise Missing("this clip is not there any more") from None
        with f:
            size = os.fstat(f.fileno()).st_size; a, b, code = 0, size - 1, 200
            if m := re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range", "")):
                if m[1]:
                    a, b = int(m[1]), min(size - 1, int(m[2] or size - 1))
                elif m[2]:
                    a = max(0, size - int(m[2]))
                if a > b:
                    return self.answer(416, b"", kind, Content_Range=f"bytes */{size}")
                code = 206
            self.send_response(code); self.send_header("Content-Type", kind); self.send_header("Content-Length", str(b - a + 1)); self.send_header("Accept-Ranges", "bytes"); self.send_header("Cache-Control", "private, max-age=3600"); self.send_header("X-Content-Type-Options", "nosniff")
            if code == 206:
                self.send_header("Content-Range", f"bytes {a}-{b}/{size}")
            for k, v in more.items():
                self.send_header(k.replace("_", "-"), v)
            self.end_headers()
            if self.command == "HEAD":
                return
            f.seek(a); left = b - a + 1
            while left and (x := f.read(min(left, 1 << 20))):
                self.wfile.write(x); left -= len(x)

    def post(self):
        n = int(self.headers.get("Content-Length") or 0); body = self.rfile.read(n) if 0 <= n <= 10000 else b""
        # a foreign page can send a simple form, but neither this type nor this header
        if self.headers.get_content_type() != "application/json" or self.headers.get("Sec-Fetch-Site", "same-origin") != "same-origin":
            self.close_connection = True; return self.answer(403, dict(error="only from this page"))
        do = {"/api/verdict": self.site.verdict, "/api/pause": self.site.pause}.get(urllib.parse.urlsplit(self.path).path)
        if not do:
            return self.answer(404, dict(error="nothing here"))
        try:
            q = json.loads(body)
        except ValueError:
            q = None
        if not isinstance(q, dict):
            return self.answer(400, dict(error="not understood"))
        do(q); self.answer(200, dict(ok=True))


class Server(http.server.ThreadingHTTPServer):
    daemon_threads, request_queue_size = True, 64


def main():
    A = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    for k in ("library", "staging", "cache"):
        A.add_argument("--" + k, required=True)
    A.add_argument("--listen", default="127.0.0.1", help="address of this machine, 0.0.0.0 for all of them"); A.add_argument("--port", type=int, default=8080); A.add_argument("--max-staged", type=float, default=500, help="GB, the same as for the workers"); x = A.parse_args(); c = os.path.realpath(x.cache)
    if any(os.path.commonpath([c, os.path.realpath(d)]) == os.path.realpath(d) for d in (x.library, x.staging)):
        sys.exit("the cache gets emptied at every start, it must not be inside the library or the staging folder")
    s = Site(x); farm = s.F.farm(same_path=False); s.db(lambda c: fleet.setup(c, farm)); Handler.site = s
    print("ready", flush=True); Server((x.listen, x.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
