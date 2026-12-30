"""Does a running job say what it does, and do the numbers add up? One real short encode. Usage: test_watch.py DIR"""
import os, re, shutil, subprocess, sys, threading, time
W = os.path.abspath(sys.argv[1]); sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__)))); os.environ.setdefault("AV1_REENCODE_PRESET", "4")
import job, media as M
shutil.rmtree(W, ignore_errors=True); os.makedirs(W + "/w"); video = W + "/video.mp4"; bad = []
subprocess.run([os.environ.get("AV1_REENCODE_CLIPS", M.FF) + "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=640x360:r=25:d=100,gblur=sigma=2.5", "-f", "lavfi", "-i", "sine=d=100,volume='0.2+0.8*gt(mod(t,1.7),0.8)':eval=frame", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "3", "-pix_fmt", "yuv420p", "-c:a", "aac", video], check=True)
w = job.Watch(); seen, said, over = [], [], threading.Event()
def look():
    while not over.wait(.1): seen.append(w.now())
T = threading.Thread(target=look); T.start()
try: r = job.process(video, W + "/w", job.Rules(min_size=0), said.append, keep=W + "/new", watch=w)
finally: over.set(); T.join()
def check(what, ok, more=""):
    if not ok: bad.append(what); print("FAIL", what, more)
order = [s for i, s in enumerate(x["step"] for x in seen) if s and (i == 0 or s != seen[i - 1]["step"])]
check("steps in order", [s for i, s in enumerate(order) if s not in order[:i]] == [s for s in ("copy", "check", "search", "encode", "verify", "play", "compare", "score", "store") if s in order] and {"search", "encode", "compare"} <= set(order), order)
look_ = [x["share"] for x in seen if x["step"] == "check" and x["share"] is not None]; check("check has a share too", look_ == sorted(look_) and look_[-1] > .2, look_)
enc = [x["share"] for x in seen if x["step"] == "encode"]; first = [x["since"] for x in seen if x["step"] == "encode"][:1]; one = [x["share"] for x in seen if x["step"] == "encode" and x["since"] == first[0]]
check("share between 0 and 1", all(0 <= x <= 1 for x in enc), enc); check("share grows", one == sorted(one) and one[-1] > one[0], one)
check("times add up", abs(sum(w.times.values()) - r["seconds"]) < 3 and set(w.times) == {"copy", "check", "search", "encode", "verify", "play", "compare", "score", "store"}, (w.times, r["seconds"]))
f = w.facts; q = f["tried"]; check("every compression that was tried", [x["scenes"] for x in q][0] == "first" and q[-1]["scenes"] == "all" and "final" in [x["scenes"] for x in q] and (q[-1]["crf"], q[-1]["score"], q[-1]["low"]) == (r["crf"], r["score"], r["score_low"]) and all(0 < x["size"] < 2 and 0 < x["low"] <= x["score"] < 100 for x in q) and len(q) == sum("average" in x for x in said), (q, said))
check("what is gone with the original, and what it cost", f["pix"] == "yuv420p" and 0 < f["video_bytes"] < f["old_bytes"] and f["cpu"] > 10 and (f["version"], f["lp"], f["parallel"]) == (M.VERSION, M.LP, M.PARALLEL), f)
check("facts", (f["type"], f["codec"], f["width"], f["height"], f["fps"], f["sound"], f["svt"], f["ffmpeg"], f["rules"]) == ("mp4", "h264", 640, 360, 25.0, ["aac"], M.versions()["svt"], M.versions()["ffmpeg"], job.RULES) and abs(f["duration"] - 100) < .2, f)
# where the weak places are: measured again, only with the time that was stored
P = [x for s in r["scenes"] for x in s]; V = next(s for s in M.probe(video)["streams"] if s["codec_type"] == "video"); mean = [sum(x[1] for x in s) / len(s) for s in r["scenes"]]; low = min(P, key=lambda x: x[1]); high = max(P, key=lambda x: x[1])
check("scenes add up to the scores", len(r["scenes"]) == job.scenes(100) and all(len(s) == 6 for s in r["scenes"]) and abs(min(mean) - r["score_low"]) < .02 and abs(sum(mean) / len(mean) - r["score"]) < .02 and [x[0] for x in P] == sorted(x[0] for x in P), r["scenes"])
def again(at):
    for d, f in (("r", video), ("d", W + "/new")): M.pictures(f, V, [round(at * 25)], f"{W}/{d}", d == "d")
    s = M.ssimu2(W + "/r/1.png", W + "/d/1.png"); g = subprocess.run([M.FF + "ffmpeg", "-v", "error", "-i", W + "/r/1.png", "-i", W + "/d/1.png", "-lavfi", "[0]format=yuv420p10le[a];[1]format=yuv420p10le[b];[a][b]psnr=stats_file=-", "-f", "null", "-"], capture_output=True, text=True).stdout; [shutil.rmtree(f"{W}/{d}") for d in "rd"]
    return s, min(float(x) for x in re.findall(r"psnr_[yuv]:([\d.]+)", g))
check("lowest and highest picture are where it says", all(abs(again(at)[0] - s) < .02 for at, s in (low, high)) and high[1] - low[1] > .1, (low, again(low[0]), high, again(high[0])))
check("worst frame is where it says", abs(again(r["frame_worst_at"])[1] - r["frame_worst"]) < 1.5, (r["frame_worst_at"], r["frame_worst"], again(r["frame_worst_at"]))); check("worst second lies inside", 0 <= r["vmaf_worst_at"] < 100, r["vmaf_worst_at"])
check("position of the worst second", job.worst_second([90] * 40 + [70, 60, 50, 60] + [90] * 60, 4) == (60, 40) and job.worst_second([80, 70], 4) == (75, 0) and job.worst_second([90, 90, 50], 1) == (50, 2))
two = [re.search(r"average ([\d.]+), worst ([\d.]+)", [m for m in said if x in m][-1]).groups() for x in (f"crf {r['crf']}, final scenes:", "final: ")]; check("the search knows the final score", two[0] == two[1] and r["attempts"] == 1, said)
# AVI only stores when a frame is decoded, with B-frames that is not when it is shown. An MP4 can say that its last picture is not to be shown. The test encodes of the final scenes have to start with a group all the same
avi, mp4, real = W + "/old.avi", W + "/hidden.mp4", (job.search, M.encode, M.score_at)
for x, codec in ((avi, ("mpeg4", "-q:v", "3")), (mp4, ("libx264", "-preset", "veryfast"))): subprocess.run([os.environ.get("AV1_REENCODE_CLIPS", M.FF) + "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=640x360:r=25:d=90,gblur=sigma=2.5", "-c:v", *codec, "-bf", "2", x], check=True)
x = bytearray(open(mp4, "rb").read()); k = x.rindex(b"elst") + 12; x[k:k + 4] = (int.from_bytes(x[k:k + 4], "big") - 40).to_bytes(4, "big"); open(mp4, "wb").write(x)   # one picture shorter
def frames(f, *a): return [l.split(",")[-1] for l in subprocess.run([M.FF + "ffmpeg", "-v", "error", *a, "-i", f, "-fps_mode", "passthrough", "-f", "framecrc", "-"], capture_output=True, text=True, check=True).stdout.splitlines() if l[0] != "#"]
def only_search(src, p, v, t, *a):
    M.encode = lambda src, v, fps, crf, out, seek, frames: (limit.update({seek: frames}), open(out, "wb").write(b"small")); M.score_at = lambda src, o, v, at, pick, work: (got.append((at, pick)), 99)[1]; stored.append(t["packets"])
    try: real[0](src, p, v, t, *a)
    finally: M.encode, M.score_at = real[1:]
    raise M.Skip("enough")
job.search = only_search
for x, n in ((avi, 2250), (mp4, 2249)):
    got, limit, stored = [], {}, []
    try: job.process(x, W + "/w", job.Rules(min_size=0), lambda m: None)
    except M.Skip as e: check("only the search", str(e) == "enough", e)
    F = frames(x); at = sorted((F.index(frames(x, "-ss", f"{y:.3f}", "-t", "1")[0]), pick, limit[y]) for y, pick in got[4:]); want = job.final_pictures(dict(dur=90, fps=25), n)
    check("every final scene starts with its group", stored == [2250] and len(set(F)) == len(F) == n and [k for k, *_ in at] == [y[0] // M.group(25) * M.group(25) for y in want] and len(want) == 4, (x[-4:], stored, got, at, want, len(set(F)), len(F)))
    check("the search looks at the pictures of the final check", [[k + i for i in pick] for k, pick, _ in at] == want and [k + m for k, _, m in at] == [min(y[-1] + 97, n) for y in want], (x[-4:], at, want))
job.search, w3, why = lambda *a: (40, None), job.Watch(), ""   # a finished video that is not worth it
try: job.process(video, W + "/w", job.Rules(min_size=0, saving=.9999), lambda m: None, watch=w3)
except M.Skip as e: why = str(e)
check("a finished video that is too big stays as it is, nothing went wrong", re.fullmatch(r"would save too little \(the finished file needs \d+%\)", why), why)
q = w3.facts.get("tried", []); check("too big, so nobody plays it first", {"encode", "verify"} <= set(w3.times) and not {"play", "compare", "score"} & set(w3.times), w3.times); check("size of a video that was not good enough", len(q) == 1 and (q[0]["crf"], q[0]["score"], q[0]["scenes"]) == (40, None, "all") and 0 < q[0]["size"] < 1, q)
check("over at the end", w.now()["step"] is None and not os.listdir(W + "/w")); w2 = job.Watch()
try: job.process(__file__, W + "/w", job.Rules(min_size=0), lambda m: None, watch=w2)
except (M.Skip, M.Failed): pass
check("nothing to say about a file that is no video", w2.now()["step"] is None)
print(w.times); shutil.rmtree(W); print("failed", len(bad)); sys.exit(bool(bad))
