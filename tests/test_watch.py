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
try: r = job.process(video, W + "/w", job.Rules(min_size=0), said.append, watch=w)
finally: over.set(); T.join()
def check(what, ok, more=""):
    if not ok: bad.append(what); print("FAIL", what, more)
order = [s for i, s in enumerate(x["step"] for x in seen) if s and (i == 0 or s != seen[i - 1]["step"])]
check("steps in order", [s for i, s in enumerate(order) if s not in order[:i]] == [s for s in ("copy", "check", "search", "encode", "verify", "play", "compare", "score") if s in order] and {"search", "encode", "compare"} <= set(order), order)
look_ = [x["share"] for x in seen if x["step"] == "check" and x["share"] is not None]; check("check has a share too", look_ == sorted(look_) and look_[-1] > .2, look_)
enc = [x["share"] for x in seen if x["step"] == "encode"]; first = [x["since"] for x in seen if x["step"] == "encode"][:1]; one = [x["share"] for x in seen if x["step"] == "encode" and x["since"] == first[0]]
check("share between 0 and 1", all(0 <= x <= 1 for x in enc), enc); check("share grows", one == sorted(one) and one[-1] > one[0], one)
check("times add up", abs(sum(w.times.values()) - r["seconds"]) < 3 and set(w.times) == {"copy", "check", "search", "encode", "verify", "play", "compare", "score"}, (w.times, r["seconds"]))
f = w.facts; q = f["tried"]; check("every compression that was tried", [x["scenes"] for x in q][0] == "first" and q[-1]["scenes"] == "all" and "final" in [x["scenes"] for x in q] and (q[-1]["crf"], q[-1]["score"], q[-1]["low"]) == (r["crf"], r["score"], r["score_low"]) and all(0 < x["size"] < 2 and 0 < x["low"] <= x["score"] < 100 for x in q) and len(q) == sum("average" in x for x in said), (q, said))
check("what is gone with the original, and what it cost", f["pix"] == "yuv420p" and 0 < f["video_bytes"] < f["old_bytes"] and f["cpu"] > 10 and (f["version"], f["lp"], f["parallel"]) == (M.VERSION, M.LP, M.PARALLEL), f)
check("facts", (f["type"], f["codec"], f["width"], f["height"], f["fps"], f["sound"], f["svt"], f["ffmpeg"], f["rules"]) == ("mp4", "h264", 640, 360, 25.0, ["aac"], M.versions()["svt"], M.versions()["ffmpeg"], job.RULES) and abs(f["duration"] - 100) < .2, f)
two = [re.search(r"average ([\d.]+), worst ([\d.]+)", [m for m in said if x in m][-1]).groups() for x in (f"crf {r['crf']}, final scenes:", "final: ")]; check("the search knows the final score", two[0] == two[1] and r["attempts"] == 1, said)
def small(*a): raise M.Failed("saves only 27%")
job.verify, job.search, w3 = small, lambda *a: (40, None), job.Watch()   # a finished video that is not worth it
try: job.process(video, W + "/w", job.Rules(min_size=0), lambda m: None, watch=w3)
except M.Failed: pass
q = w3.facts.get("tried", []); check("size of a video that was not good enough", len(q) == 1 and (q[0]["crf"], q[0]["score"], q[0]["scenes"]) == (40, None, "all") and 0 < q[0]["size"] < 1, q)
check("over at the end", w.now()["step"] is None and not os.listdir(W + "/w")); w2 = job.Watch()
try: job.process(__file__, W + "/w", job.Rules(min_size=0), lambda m: None, watch=w2)
except (M.Skip, M.Failed): pass
check("nothing to say about a file that is no video", w2.now()["step"] is None)
print(w.times); shutil.rmtree(W); print("failed", len(bad)); sys.exit(bool(bad))
