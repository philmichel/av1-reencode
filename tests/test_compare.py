"""Compares videos in one piece and in several, with files that are hard to enter in the middle: every number has to be the same. Also when a piece goes wrong. Usage: test_compare.py FOLDER"""
import os, shutil, subprocess, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from concurrent.futures import ThreadPoolExecutor
import job, media as M

W = os.path.abspath(sys.argv[1]); shutil.rmtree(W, ignore_errors=True); os.makedirs(W); bad = []
def check(what, ok, more=""):
    print("ok  " if ok else "FAIL", what, "" if ok else more, flush=True); ok or bad.append(what)
def ff(*a): subprocess.run([M.FF + "ffmpeg", "-v", "error", "-y", *map(str, a)], check=True, stdin=subprocess.DEVNULL)
PICTURE = [   # just enough frames to be split
    "-f", "lavfi", "-i", "testsrc2=s=320x180:r=25:d=50,noise=alls=20:allf=t"]
H = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20"]
KINDS = {
    "b-frames.mp4": [*H, "-bf", "3", "-g", "250"], "open-groups.mkv": [*H, "-bf", "3", "-x264opts", "open-gop=1:keyint=60"], "one-key-frame.mp4": [*H, "-g", "9999", "-sc_threshold", "0"], "no-key-frames.mkv": [*H, "-x264opts", "intra-refresh=1:keyint=60"],
    "uneven.mkv": ["-vf", "select='not(eq(mod(n,40),3))'", "-fps_mode", "passthrough", *H], "late.ts": [*H, "-output_ts_offset", "5000"], "program.mpg": ["-c:v", "mpeg1video", "-b:v", "3M", "-bf", "2"], "group.mpg": ["-c:v", "mpeg2video", "-b:v", "3M", "-bf", "2"],
    "old.avi": ["-c:v", "mpeg4", "-q:v", "4", "-bf", "2"], "plain.avi": ["-c:v", "mpeg4", "-q:v", "4"], "old.wmv": ["-c:v", "wmv2", "-b:v", "3M"], "fast.mp4": ["-vf", "fps=60000/1001,trim=end_frame=1300", *H]}

def sums(path, *more):
    c = path + ".crc"; M.run([M.FF + "ffmpeg", "-v", "error", "-y", "-noautorotate", *more, "-i", M.u(path), "-map", "0:V:0", "-fps_mode", "passthrough", "-enc_time_base:v", "demux", "-c:v", "rawvideo", "-f", "framecrc", c]); return job.shown(c)

def files(name):
    d = f"{W}/{name}"; os.mkdir(d); src, out = f"{d}/{name}", f"{d}/new.mp4"; ff(*PICTURE, *KINDS[name], src)
    ff("-copyts", "-i", src, "-vf", "setpts=PTS-STARTPTS", "-fps_mode", "passthrough", "-c:v", "libx264", "-preset", "veryfast", "-crf", "35", "-pix_fmt", "yuv420p10le", out)
    p, q = M.probe(src), M.probe(out); return d, src, out, p["streams"][0], sums(src, "-copyts"), sums(out), [float(x["format"].get("start_time") or 0) for x in (p, q)]

def both(x):
    """(result in one piece, result in several, in how many pieces it was, what was said)"""
    d, src, out, v, old, new, starts = x; w, said = job.Watch(), []; w.folder = d; w.step("x")
    whole = job.measure(src, out, v, d + "/one", (("", ""), ("", "")), len(old[1]))[:2]; r = job.compare(src, out, v, d, old, new, starts, w, said.append); n = w.facts["pieces"], w.now()["share"]; w.step(None); return tuple(whole), tuple(r), *n, said, sorted(os.listdir(d))

def one(name):
    x = files(name); whole, r, n, share, said, left = both(x); frames = len(x[4][1])
    check(f"{name}: the same numbers, {frames} frames, pieces: {n}", whole == r and len(r[1]) == frames and len(r[0]) == (frames + 5) // 6 and share == 1, (len(whole[0]), len(r[0]), len(r[1]), share, said))
    check(f"{name}: nothing left", not [k for k in left if k.endswith((".json", ".txt", ".crc0", ".crc1"))], left); return x, n, said

with ThreadPoolExecutor(4) as pool: R = dict(zip(KINDS, pool.map(one, KINDS)))
print({k: x[1:] for k, x in R.items()}); check("all of them are compared in pieces", all(x[1] == job.PIECES for x in R.values())); check("none of them had to be read twice", not any(x[2] for x in R.values()))
x = R["b-frames.mp4"][0]; real = job.span, job.measure
def shifted(t, start, a, b, jump): k = int(a > 0 and b < len(t[1])); return real[0](t, start, a + k, b + k, jump)   # the inner pieces are one frame too late, but as long as expected
def second(t, start, a, b, jump): return (shifted if t is x[5] else real[0])(t, start, a, b, jump)
def first_try(t, start, a, b, jump): return (shifted if jump else real[0])(t, start, a, b, jump)
def dead(*a): return real[1](a[0], a[1] + "x", *a[2:]) if "piece2" in a[3] else real[1](*a)
def one_less(*a): r = real[1](*a); return (r[0], r[1][:-1], r[2]) if "piece1" in a[3] else r
for what, name, f, k in (("both files one frame too late", "span", shifted, 1), ("only the new file one frame too late", "span", second, 1), ("entering in the middle does not work", "span", first_try, job.PIECES), ("a tool that fails", "measure", dead, 1), ("a number is missing", "measure", one_less, 1)):
    setattr(job, name, f)
    try: whole, r, n, share, said, left = both(x)
    finally: job.span, job.measure = real
    check(f"{what}: the same numbers, pieces: {n}", whole == r and n == k and share == 1 and said, (n, share, said))
large = both((*x[:3], dict(x[3], width=7680, height=4320), *x[4:])); check("larger than 4K: in one piece, because of the memory", large[2] == 1 and large[3] == 1 and not large[4], large[2:5])
d, src, out, v, old, new, starts = x; fewer = [(t[0], t[1][:1240], t[2][:1240]) for t in (old, new)]; w, said = job.Watch(), []; w.folder = d; ok = "no complaint"
try: job.compare(src, out, v, d, *fewer, starts, w, said.append)
except M.Failed as e: ok = str(e)
check("a file with more frames than there should be", ok == "full comparison incomplete" and any("piece 4" in x for x in said) and any("in one piece" in x for x in said), (ok, said))
shutil.rmtree(W); print("failed", len(bad)); sys.exit(bool(bad))
