"""The page for comparing: do both halves of a clip always show the same frame, and does the strip say which one? Every frame of the made-up videos carries its number. Usage: test_web.py DIR [frames|server|serve]
serve keeps the page running on port 8080, with videos that a real worker made."""
import http.client, json, os, shutil, subprocess, sys, time
from concurrent.futures import ThreadPoolExecutor
OLD = os.environ.get("AV1_REENCODE_CLIPS", "")   # an ffmpeg that has the old encoders. The page takes the one of the image
W = os.path.abspath(sys.argv[1]); sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import media as M, web
shutil.rmtree(W, ignore_errors=True); os.makedirs(W); bad = []; checks = 0
def check(what, ok, more=""):
    global checks
    checks += 1
    if not ok: bad.append(what); print("FAIL", what, str(more)[:600], flush=True)
def ff(*a): r = subprocess.run([OLD + "ffmpeg", "-v", "error", "-y", *map(str, a)], capture_output=True, text=True); assert r.returncode == 0, r.stderr[-500:]
# 16 blocks of 40 pixels at the top say which frame it is, the rest moves
NUM = "geq=lum='if(lt(Y,40),if(mod(floor(N/pow(2,floor(X/40))),2),235,16),lum(X,Y))':cb='if(lt(Y,40),128,cb(X,Y))':cr='if(lt(Y,40),128,cr(X,Y))'"
SRC = lambda rate="25", d=40: ["-f", "lavfi", "-i", f"testsrc2=s=640x360:r={rate}:d={d},gblur=2,format=yuv420p,{NUM}", "-f", "lavfi", "-i", f"sine=d={d}"]
X = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "12", "-c:a", "aac"]
KINDS = {
 "plain.mp4": lambda o: ff(*SRC(), *X, o), "ntsc-b-frames.mp4": lambda o: ff(*SRC("30000/1001"), *X, "-bf", "8", "-g", "250", o), "sixty.mkv": lambda o: ff(*SRC("60", 20), *X, o),
 "late.mp4": lambda o: (ff(*SRC(), *X, o + ".mp4"), ff("-i", o + ".mp4", "-itsoffset", "0.52", "-i", o + ".mp4", "-map", "1:v", "-map", "0:a", "-c", "copy", o)),
 "old.wmv": lambda o: ff(*SRC(), "-c:v", "wmv2", "-b:v", "6M", "-c:a", "wmav2", o), "old.avi": lambda o: ff(*SRC(), "-c:v", "mpeg4", "-q:v", "2", "-bf", "2", "-g", "200", "-c:a", "libmp3lame", o),
 "old.mpg": lambda o: ff(*SRC(), "-c:v", "mpeg2video", "-q:v", "2", "-bf", "2", "-c:a", "mp2", o), "uneven.mp4": lambda o: ff(*SRC(), *X, "-vf", "select='not(mod(n,7))+gt(mod(n,50),20)'", "-fps_mode", "vfr", o),
 "silent.mp4": lambda o: ff(*SRC(), *X, "-map", "0:v", o), "rotated.mp4": lambda o: (ff(*SRC(), *X, o + ".mp4"), ff("-display_rotation:v:0", "180", "-i", o + ".mp4", "-map", "0", "-c", "copy", o))}
def numbers(path, w, h, rows, size, bits, png=False):
    """the number in the blocks at each of these heights, for every frame"""
    raw = subprocess.run([M.FF + "ffmpeg", "-v", "error", "-i", path, "-vf", "format=gray", "-fps_mode", "passthrough", "-f", "rawvideo", "-"], capture_output=True).stdout; out = []
    for f in range(0, len(raw), w * h): out.append([sum((raw[f + y * w + (abs(x0 - i) * s + s // 2 if x0 else i * s + s // 2)] > 126) << i for i in range(b)) for y, s, b, x0 in rows])
    return out
PG = os.environ.get("AV1_REENCODE_PG", "").rstrip("/"); PG += "/" if PG else ""; HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
def farm(names):
    """a library, a database, and a worker that really makes the videos"""
    lib, st, db = W + "/lib", W + "/staging", W + "/db"; [os.makedirs(x) for x in (lib + "/sub", st, W + "/w", W + "/cache")]
    for n, d in names.items(): ff(*SRC("30000/1001", d), "-c:v", "libx264", "-preset", "veryfast", "-crf", "4", "-c:a", "aac", f"{lib}/sub/{n}")
    subprocess.run([PG + "initdb", "-D", db, "-U", "t", "-A", "trust", "-E", "UTF8", "--no-sync"], check=True, stdout=subprocess.DEVNULL); open(db + "/postgresql.conf", "a").write(f"\nlisten_addresses=''\nunix_socket_directories='{W}'\n")
    subprocess.run([PG + "pg_ctl", "-D", db, "-w", "-l", W + "/pg.log", "start"], check=True, stdout=subprocess.DEVNULL); os.environ.update(PGHOST=W, PGUSER="t", PGDATABASE="postgres"); env = {**os.environ}
    for a in (["scan"], ["work", "--once", "--work", W + "/w"]): subprocess.run([sys.executable, HERE + "/fleet.py", *a, "--library", lib, "--staging", st, "--min-size", "0", "--settle", "0"], check=True, env=env)
    os.makedirs(W + "/cache/av1-reencode-clips"); [open(f"{W}/cache/av1-reencode-clips/{x}", "w").close() for x in ("0" * 24 + ".mp4", "0" * 24 + ".mp4.part.x", "0" * 24 + ".png.part", "of somebody else.mp4", "1" * 24 + ".mp4.part.old")]; os.makedirs(f"{W}/cache/av1-reencode-clips/{'2' * 24}.mp4"); os.symlink("of somebody else.mp4", f"{W}/cache/av1-reencode-clips/{'0' * 24}.png")
    return lib, st, subprocess.Popen([sys.executable, HERE + "/web.py", "--library", lib, "--staging", st, "--cache", W + "/cache", "--listen", "0.0.0.0"], env=env, stdout=open(W + "/web.out", "w"), stderr=open(W + "/web.err", "w"))
def sql(q): return subprocess.run([PG + "psql", "-qAt", "-c", q], capture_output=True, text=True, check=True).stdout.split()
def ask(path, body=None, method=None, **h):
    c = http.client.HTTPConnection("127.0.0.1", 8080, timeout=60); c.request(method or ("POST" if body is not None else "GET"), path, json.dumps(body) if isinstance(body, (dict, list)) else body, {k.replace("_", "-"): v for k, v in h.items()}); r = c.getresponse(); b = r.read(); c.close()
    return r.status, r.headers, json.loads(b) if r.headers.get("Content-Type") == "application/json" and b else b
def server():
    lib, st, p = farm({"secret name <b>.mp4": 64}); J = dict(Content_Type="application/json")
    try:
        end = time.time() + 20
        while "ready" not in open(W + "/web.out").read() and time.time() < end: time.sleep(.1)
        r = [ask(x) for x in ("/", "/compare")]; check("the pages", all(s == 200 and b.startswith(b"<!DOCTYPE") and "default-src 'none'" in h["Content-Security-Policy"] for s, h, b in r) and r[0][2] != r[1][2], r)
        s, _, o = ask("/api/overview"); f = o["finished"]; check("the overview", s == 200 and [(x["state"], x["n"]) for x in o["states"]] == [("ready", 1)] and f["n"] == 1 and f["old"] == os.path.getsize(lib + "/sub/secret name <b>.mp4") == o["handled"] and o["saved"] == f["old"] - f["new"] > 0 and o["open"] == 1 and not o["trouble"] and not o["now_running"] and len(o["hours"]) == 1 and o["staged"] == dict(size=f["new"], max=5e11, new=f["new"]) and abs(o["now"] - time.time()) < 9 and [x["name"] for x in o["last"]] == ["sub/secret name <b>.mp4"] and o["last"][0]["good"] is None and o["map"] == "r" and o["last"][0]["place"] == 0, o)
        def numbers_of(): s, h, b = ask("/metrics"); return s, h["Content-Type"], dict(x.rsplit(" ", 1) for x in b.decode().splitlines() if x[0] != "#"), b
        s, h, m, b = numbers_of(); P = "av1_reencode_"; ids = sql("SELECT id || ' ' || token FROM files"); check("the numbers", s == 200 and h.startswith("text/plain") and m[P + 'files{state="ready"}'] == m[P + 'runs_total{outcome="ready"}'] == m[P + "workers"] == "1" and {m[P + x] for x in ('files{state="attention"}', 'runs_total{outcome="lost"}', "stopped", "saved_bytes_total", "replaced_files_total")} == {"0"} and int(m[P + "waiting_bytes"]) == f["new"] and int(m[P + 'file_bytes{state="ready"}']) == f["old"] and m[P + 'file_bytes{state="done"}'] == "0" and int(m[P + "staging_free_bytes"]) > 0 and abs(int(m[P + "last_scan_timestamp_seconds"]) - time.time()) < 600, b)
        sql("INSERT INTO runs (token, id, worker, node, step, since, share) VALUES ('r', 'x', 'pod-1-7', 'n', 'encode', to_timestamp(1500), 0.25), ('q', 'y', 'pod-2-7', 'n', 'copy', to_timestamp(1600), NULL)"); m2 = numbers_of()[2]; sql("DELETE FROM runs WHERE token IN ('r', 'q')")
        check("how far the workers are", [float(m2.get(P + x, -1)) for x in ('step_share{worker="pod-1"}', 'step_started_timestamp_seconds{worker="pod-1"}', 'step_share{worker="pod-2"}', 'step_started_timestamp_seconds{worker="pod-2"}')] == [.25, 1500, 0, 1600] and not any("step_" in x for x in m), m2)
        check("no names in the numbers", len(ids) == 2 and not any(x in b.decode() for x in (*ids, "secret")), (ids, b))
        open(st + "/STOP", "w").close(); sql("UPDATE programs SET seen = now() - interval '6 minutes'"); sql("INSERT INTO published VALUES ('x', 'x', now(), 100, 30, '{}')"); sql("INSERT INTO files (id, size, mtime_ns, state, here) VALUES ('x', 5, 0, 'attention', false), ('y', 5, 0, 'failed', false)"); m = numbers_of()[2]; check("something is wrong", [m[P + x] for x in ("stopped", "workers", "replaced_files_total", "saved_bytes_total", 'files{state="attention"}', 'files{state="failed"}')] == ["1", "0", "1", "70", "1", "0"], m)
        os.unlink(st + "/STOP"); sql("DELETE FROM published"); sql("DELETE FROM files WHERE id IN ('x', 'y')"); os.rename(st, st + "2"); r = [ask("/metrics")]; os.mkdir(st); r.append(ask("/metrics")); os.rmdir(st); os.rename(st + "2", st); check("no numbers without the storage, or when it is not mounted", [x[0] for x in r] == [500, 404] and ask("/metrics")[0] == 200, r)
        s, _, x = ask("/api/videos"); v = x[0] if x else {}; check("the list", s == 200 and len(x) == 1 and v["name"] == "sub/secret name <b>.mp4" and v["good"] is None and v["scenes"] and v["scenes"][0]["score"] and all(q["at"] <= q["low"] <= q["end"] for q in v["scenes"]) and v["vmaf_worst_at"] is not None, x)
        V = v["v"]; s, _, c = ask(f"/api/clip?v={V}&t=9"); s2, _, c2 = ask(f"/api/clip?v={V}&k={c['first']}"); check("a clip", s == s2 == 200 and c["sure"] and c["first"] == 240 and c["frames"] == len(c["times"]) == 240 and c["total"] == 1919 and c["at"] == 270 and {**c2, "at": 270} == c, (c, c2))
        s, h, b = ask("/" + c["url"]); s2, h2, b2 = ask("/" + c["url"], Range="bytes=10-19"); s3, _, b3 = ask("/" + c["url"], Range="bytes=-7"); s4, _, _ = ask("/" + c["url"], Range=f"bytes={len(b)}-"); check("parts of a clip", (s, s2, s3, s4) == (200, 206, 206, 416) and b2 == b[10:20] and b3 == b[-7:] and h2["Content-Range"] == f"bytes 10-19/{len(b)}", (s, s2, s3, s4))
        open(W + "/c.mp4", "wb").write(b); q = numbers(W + "/c.mp4", 640, 736, [(20, 40, 14, 0), (380, 40, 14, 0), (728, 32, 12, 0)], 0, 0); check("its frames", [x[0] for x in q] == [x[1] for x in q] == list(range(240, 480)) and [x[2] for x in q] == list(range(240)), q[:3])
        s, _, b = ask(f"/api/at?v={V}&t=11.52"); check("the frame at a time", s == 200 and b["k"] == 345 and abs(b["t"] - 345 * 1001 / 30000) < .002, b)
        s, h, b = ask(f"/api/still?v={V}&k=345"); open(W + "/s.png", "wb").write(b); check("a still", s == 200 and h["Content-Type"] == "image/png" and h["Frame-Time"] in ("11.511", "11.512") and numbers(W + "/s.png", 640, 720, [(20, 40, 14, 0), (380, 40, 14, 0)], 0, 0) == [[345, 345]], (s, b[:100]))
        with ThreadPoolExecutor(8) as ex: r = list(ex.map(lambda i: ask(f"/api/clip?v={V}&k=1900")[2], range(8)))
        x = os.listdir(W + "/cache/av1-reencode-clips"); check("the cache is emptied at the start, but only of its own files", {"of somebody else.mp4", "1" * 24 + ".mp4.part.old", "2" * 24 + ".mp4"} <= set(x) and not any(n.startswith("0" * 24) for n in x), x)
        check("many ask for the same clip", all(x == r[0] and x.get("frames") == 239 for x in r) and len(os.listdir(W + "/cache/av1-reencode-clips")) == 6, (r[:2], os.listdir(W + "/cache/av1-reencode-clips")))
        bad = [f"/api/still?v={V}&k=1919", f"/api/still?v={V}&k=-1", "/api/clip?v=" + "0" * 16 + "-" + "0" * 16, "/api/clip?v=../../x", "/media/../../db/PG_VERSION", "/media/x.mp4", "/web.py", "/nothing"]; check("what is not there", all(ask(b)[0] in (404, 500) for b in bad) and all(ask(b)[0] == 404 for b in bad[3:]), [ask(b)[0] for b in bad])
        w = sql("SELECT regexp_replace(name, '-[0-9]+$', '') FROM programs")[0]; go = lambda who, on, **h: ask("/api/pause", dict(worker=who, paused=on), **{**J, **h})[0]; sql("UPDATE programs SET seen = now()"); r = [go(w, True), go(w, True), go("*", True)]; o = ask("/api/overview")[2]; r += [go("*", False), go("nobody", True), go(w, 1), go(w, False, Sec_Fetch_Site="cross-site"), go(None, True), go("nobody", False), go("a\0b", True), go("\ud800", False), go("x" * 300, True)]; o2 = ask("/api/overview")[2]
        check("pausing", r == [200, 200, 200, 200, 404, 404, 403, 404, 404, 404, 404, 404] and set(o["paused"]) == {w, "*"} and set(o2["paused"]) == {w} and abs(o2["paused"][w] - time.time()) < 60 and [x["worker"] for x in o["workers"]] == [w] and go(w, False) == go(w, False) == 200 and ask("/api/overview")[2]["paused"] == {}, (r, o["paused"], o2["paused"], o["workers"]))
        N = dict(v=V, good=False, k=105, blind=True, note="soft  "); check("a verdict only from this page", ask("/api/verdict", N)[0] == ask("/api/verdict", N, Content_Type="text/plain")[0] == ask("/api/verdict", N, **J, Sec_Fetch_Site="cross-site")[0] == 403 and sql("SELECT count(*) FROM verdicts") == ["0"])
        check("a damaged verdict", ask("/api/verdict", "{", **J)[0] == ask("/api/verdict", [1], **J)[0] == 400 and ask("/api/verdict", {**N, "good": 1}, **J)[0] == ask("/api/verdict", {**N, "v": "0" * 16 + "-" + "0" * 16}, **J)[0] == 404 and sql("SELECT count(*) FROM verdicts") == ["0"])
        check("not good, then good", ask("/api/verdict", N, **J)[0] == 200 and ask("/api/videos")[2][0]["good"] is False and ask("/api/verdict", {**N, "good": True}, **J)[0] == 200 and ask("/api/videos")[2][0]["good"] is True and sql("SELECT good, place, blind, token = split_part('" + V + "', '-', 2) FROM verdicts ORDER BY n") == ["f|3.5035|t|t", "t|3.5035|t|t"], sql("SELECT * FROM verdicts"))
        sql("INSERT INTO files (id, size, mtime_ns, state, reason) SELECT 'x' || n, 5, 0, CASE WHEN n > 2 THEN 'skipped' ELSE 'failed' END, CASE WHEN n > 2 THEN 'would save too little (crf ' || n || ' needs 9%)' ELSE 'mux: broken' END FROM generate_series(1, 6) n")
        sql("INSERT INTO files (id, size, mtime_ns, state, priority, here) VALUES ('x7', 5, 0, 'working', 1, true), ('x8', 5, 0, 'queued', 0, true), ('x9', 5, 0, 'queued', 0, false)"); sql("INSERT INTO runs (token, id, worker, node) VALUES ('t7', 'x7', 'w', 'n')"); o = ask("/api/overview")[2]
        check("one letter per video, in the order of the queue", o["map"] == "wrffssss." and [x["place"] for x in o["now_running"]] == [0] and o["last"][0]["place"] == 1, (o["map"], o["now_running"], o["last"]))
        r = [ask(f"/api/place?n={n}&scan={o['scan'] or ''}") for n in (0, 1, 4, 8, 9, -1)]; check("no place after another scan", ask("/api/place?n=0&scan=1.5")[0] == 404); check("which video is at a place", [x[0] for x in r] == [200, 200, 200, 200, 404, 404] and [(x[2]["name"], x[2]["state"], x[2]["v"]) for x in r[:2]] == [("x7", "working", None), ("sub/secret name <b>.mp4", "ready", V)] and 0 < r[1][2]["new_bytes"] < r[1][2]["old_bytes"] == f["old"] and r[2][2]["reason"].startswith("would save") and r[3][2]["state"] == "queued", r)
        q = r[1][2]["id"]; r = [ask("/api/video?id=" + x) for x in (q, "x7", "x8", r[2][2]["id"], "x9", "nothing")] + [ask("/api/video")]; a, b, c, d = [x[2] for x in r[:4]]; x = a["facts"]; check("everything about one video", [x[0] for x in r] == [200] * 5 + [404] * 2 and [x[2]['here'] for x in r[:5]] == [True] * 4 + [False] and (a["name"], a["state"], a["v"], a["size"], a["ahead"], a["now"]) == ("sub/secret name <b>.mp4", "ready", V, f["old"], None, None) and abs(a["modified"] - os.stat(lib + "/sub/secret name <b>.mp4").st_mtime) < .001
            and (x["old_bytes"], x["new_bytes"]) == (f["old"], f["new"]) and x["codec"] and x["target"] == "mp4" and a["needed"] == [70, 66] and b["needed"] is None and x["frame_worst"] and x["width"] and x["score"] and x["tried"] and x["times"]["encode"] and a["scenes"][0]["score"] and [y["outcome"] for y in a["runs"]] == ["ready"] and not any(y.startswith("sha") for y in x) and b["now"]["node"] == "n" and b["runs"][0]["ended"] is None and b["facts"]["codec"] is None and c["state"] == "queued" and c["ahead"] == 0 and c["runs"] == [] and d["reason"].startswith("would save"), r)
        s = r[3][2]["id"]; sql(f"INSERT INTO runs (token, id, worker, node, ended, outcome, facts) SELECT x.t, id, 'w', 'n', changed - x.ago, 'skipped', x.facts::jsonb FROM files, (VALUES ('s1', interval '1 day', '{{\"codec\": \"old\"}}'), ('s2', interval '0', '{{\"codec\": \"new\", \"tried\": [{{\"crf\": 30}}]}}')) x(t, ago, facts) WHERE id = '{s}'"); x = ask("/api/video?id=" + s)[2]; sql("DELETE FROM runs WHERE token IN ('s1', 's2')")
        check("why a video was left alone, from the run that decided it", x["facts"]["codec"] == "new" and x["facts"]["tried"] == [{"crf": 30}] and len(x["runs"]) == 2, x)
        sql(f"CREATE TABLE keep AS SELECT * FROM files WHERE id = '{q}'"); sql(f"UPDATE files SET state = 'queued', token = NULL, result = NULL WHERE id = '{q}'"); sql(f"UPDATE runs SET facts = facts || '{{\"width\": 1}}' WHERE id = '{q}'"); sql("UPDATE files SET not_before = now() + interval '1 hour' WHERE id = 'x8'"); x, y = [ask("/api/video?id=" + i)[2] for i in (q, "x8")]
        check("the original of a waiting video is looked at, not what an older try saw", x["state"] == "queued" and len(x["runs"]) == 1 and x["ahead"] == 0 and x["later"] is None and y["later"] > time.time() + 3000 and x["scenes"] == [] and {k: x["facts"][k] for k in ("codec", "width", "height", "fps", "duration", "sound")} == {k: a["facts"][k] for k in ("codec", "width", "height", "fps", "duration", "sound")} and x["facts"]["tried"] is None, (x, a["facts"]))
        sql(f"DELETE FROM files WHERE id = '{q}'"); sql("INSERT INTO files SELECT * FROM keep"); sql("DROP TABLE keep"); sql(f"UPDATE runs SET facts = facts || '{{\"width\": {a['facts']['width']}}}' WHERE id = '{q}'")
        sql("UPDATE files SET id = 'zz' WHERE id = '" + V.split("-")[0] + "'"); x = ask("/api/overview")[2]["last"][0]; sql("UPDATE files SET id = '" + V.split("-")[0] + "' WHERE id = 'zz'"); check("a finished video with a new name keeps its place", x["place"] == 8 and x["name"] == "zz" and x["v"] == "zz-" + V.split("-")[1], x); sql("DELETE FROM runs WHERE token = 't7'")
        check("the overview after that", o["open"] == 0 and o["last"][0]["good"] is True and o["reasons"] == [dict(why="would save too little", n=4)] and [(x["name"], x["reason"]) for x in o["trouble"]] in ([("x1", "mux: broken"), ("x2", "mux: broken")], [("x2", "mux: broken"), ("x1", "mux: broken")]), o); sql("DELETE FROM files WHERE id LIKE 'x%'")
        s, _, b = ask("/api/clip?v=" + V + "&t=x"); check("an error", s == 500 and "error" in b, (s, b))
        os.rename(lib + "/sub", lib + "/other"); web_ = ask(f"/api/clip?v={V}&k=300"); check("the original is gone", web_[0] == 404, web_); os.rename(lib + "/other", lib + "/sub")
        f = lib + "/sub/secret name <b>.mp4"; b, m = open(f, "rb").read(), os.stat(f).st_mtime_ns; open(f, "ab").write(b"x"); web_ = [ask(f"/api/clip?v={V}&k=300"), ask("/api/verdict", N, **J)]; check("the original has changed", all(x[0] == 404 and "changed" in x[2]["error"] for x in web_), web_); open(f, "wb").write(b); os.utime(f, ns=(m, m)); check("and is back", ask(f"/api/clip?v={V}&k=300")[0] == 200)
        r = subprocess.run([sys.executable, HERE + "/web.py", "--library", lib, "--staging", st, "--cache", st + "/files"], capture_output=True, text=True); check("no cache in the staging folder", r.returncode == 1 and "cache" in r.stderr, r.stderr)
        os.makedirs(W + "/linked"); os.symlink(W + "/cache/av1-reencode-clips", W + "/linked/av1-reencode-clips"); x = sorted(os.listdir(W + "/cache/av1-reencode-clips")); r = subprocess.run([sys.executable, HERE + "/web.py", "--library", lib, "--staging", st, "--cache", W + "/linked", "--port", "8099"], capture_output=True, text=True, timeout=20); check("no link instead of the cache folder", r.returncode == 1 and "must not be a link" in r.stderr and x == sorted(os.listdir(W + "/cache/av1-reencode-clips")), r.stderr)
        t = open(W + "/web.err").read() + open(W + "/web.out").read(); check("no names in the log", "secret" not in t and V not in t, t)
        check("nothing else was written", sorted(os.listdir(lib + "/sub")) == ["secret name <b>.mp4"] and len(os.listdir(st + "/files")) == 2, os.listdir(st + "/files"))
    finally: p.terminate(); subprocess.run([PG + "pg_ctl", "-D", W + "/db", "-m", "immediate", "stop"], stdout=subprocess.DEVNULL)
def one(name):
    d = f"{W}/{name}.d"; os.makedirs(d); o, n = f"{d}/{name}", f"{d}/new"; KINDS[name](o)
    M.run([M.FF + "ffmpeg", "-v", "error", "-y", "-i", o, "-map", "0:V:0", "-map", "0:a:0?", "-fps_mode", "passthrough", "-c:v", "libsvtav1", "-preset", "10", "-crf", "6", "-pix_fmt", "yuv420p10le", "-c:a", "aac", "-f", "mp4", n])
    p = web.Pair(o, n); total = len(p.times); L = 200; check(f"{name}: every frame is found by its time, also by a stored one that was rounded", all(p.at(round(x, 3)) == i for i, x in enumerate(p.times))); said = []; t = 0
    turned = name.startswith("rotated"); top = [(20, 40, 14, 0), (380, 40, 14, 0)] if not turned else [(340, 40, 14, 15), (700, 40, 14, 15)]
    for k in (0, 1, 317, total // 2 + 3, total - 60):
        s = time.time(); c = p.clip(k, min(L, total - k), f"{d}/c{k}.mp4"); t = max(t, time.time() - s); q = numbers(f"{d}/c{k}.mp4", 640, 736, [*top, (728, 32, 12, 0)], 0, 0)
        check(f"{name}: clip at {k} has every frame", len(q) == c["frames"] == min(L, total - k), (len(q), c))
        wrong = [(i, x) for i, x in enumerate(q) if x[0] != x[1] or x[2] != i]; check(f"{name}: same frame above and below at {k}", not wrong, (len(wrong), wrong[:4], p.shift)); said.append(c["sure"])
        if name != "uneven.mp4": check(f"{name}: the right frame at {k}", q and q[0][1] == k, q[:2])
        p.still(k, f"{d}/s.png"); x = numbers(f"{d}/s.png", 640, 720, top, 0, 0); check(f"{name}: still of frame {k}", len(x) == 1 and x[0] == q[0][:2], (x, q[:1]))
    check(f"{name}: it is sure about it", all(said[:-1]), said); shutil.rmtree(d)
    return f"{name}: {total} frames, slowest clip {t:.1f} s"
if __name__ == "__main__":
    what = sys.argv[2] if len(sys.argv) > 2 else ""
    if what == "serve": print(open(W + "/web.out").read() if farm({"first video.mp4": 70, "second video.mp4": 62})[2].wait() else "")
    if what in ("", "server"): server()
    with ThreadPoolExecutor(5) as ex:
        for x in ex.map(one, KINDS if what in ("", "frames") else []): print(x, flush=True)
    a = bytes(range(256)) * 9; gray = [bytes((x + i * 7) % 256 for x in a) for i in range(60)]
    check("finds a video that is two frames ahead", web.beside(b"".join(gray[2:50]), b"".join(gray[:48])) == (-2, True) and web.beside(b"".join(gray[:48]), b"".join(gray[2:50])) == (2, True)); check("nothing moves", web.beside(gray[0] * 40, gray[0] * 40) == (0, True)); check("something else entirely", web.beside(b"".join(gray[:40]), bytes(web.beside.__defaults__[1]) * 40)[1] is False)
    print(f"checks passed {checks - len(bad)} failed {len(bad)}"); shutil.rmtree(W); sys.exit(bool(bad))
