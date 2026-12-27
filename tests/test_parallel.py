"""Many workers in the same folders, crashing at random steps, while others keep cleaning up. Usage: test_parallel.py DIR [seconds] [seed]
With NOLOCK=1 the folder locks do nothing, as if every lock got lost. Dates may suffer then, but no file may."""
import json, os, random, shutil, subprocess, sys, time
R = os.path.dirname(os.path.dirname(os.path.abspath(__file__))); sys.path.insert(0, R)
import contextlib, swap
if os.environ.get("NOLOCK"): swap.Journal.folder = lambda self, d, wait=0: contextlib.nullcontext(True)
B = os.path.join(sys.argv[1], "parallel" + (sys.argv[3] if len(sys.argv) > 3 else "")); SEC = float(sys.argv[2]) if len(sys.argv) > 2 else 20; T0, D0 = 1262304000_123456789, 1300000000_987654321
random.seed(sys.argv[3] if len(sys.argv) > 3 else 4)
if len(sys.argv) > 4:   # worker: keep replacing files from the list until none is left, one crash ends it
    import fcntl
    for t in json.loads(sys.argv[4]):
        if not os.path.exists(t["o"]) or os.path.exists(t["mark"]): continue
        random.seed(os.getpid()); os.environ.pop("AV1_REENCODE_CRASH_AT", None)
        if random.random() < .9: os.environ["AV1_REENCODE_CRASH_AT"] = random.choice("journaled copying copied staged ready linked before-claim claimed taken placed sealed unlinked unstaged dated undo-staged".split())
        try: swap.replace(t["o"], t["n"], t["f"], swap.identity(t["o"]), t["sn"], swap.Journal(B + "/journal")); open(t["mark"], "w").close()
        except (swap.SwapError, swap.Unresolved, FileNotFoundError): pass
    sys.exit()
shutil.rmtree(B, ignore_errors=True); os.makedirs(B + "/new"); os.makedirs(B + "/mark"); T = []; DIRS = [f"{B}/lib{k}" for k in range(3)]
for d in DIRS:
    os.makedirs(d)
    for i in range(40):
        o = f"{d}/clip {i}.{'mp4' if i % 2 else 'wmv'}"; n = f"{B}/new/{len(T)}"; open(o, "wb").write(random.randbytes(300_000)); open(n, "wb").write(random.randbytes(200_000)); os.utime(o, ns=(T0, T0))
        T.append(dict(o=o, n=n, f=f"{d}/clip {i}.mp4" if i % 2 else f"{d}/clip {i}-new.mp4", so=swap.sha256(o), sn=swap.sha256(n), mark=f"{B}/mark/{len(T)}"))
    os.utime(d, ns=(D0, D0))
end = time.time() + SEC; P = []; runs = crashed = loss = 0
def hidden(o): d = os.path.dirname(o); return [os.path.join(d, x) for x in os.listdir(d) if x.startswith(swap.PREFIX)]
while time.time() < end:
    P = [p for p in P if p.poll() is None or (crashed := crashed + (p.returncode == 77)) < 0]
    while len(P) < 10:
        random.shuffle(T); runs += 1
        a = [sys.executable, "-c", f"import sys,os,contextlib;sys.path.insert(0,{R!r});import swap;f=swap.Journal.folder;swap.Journal.folder=(lambda self,d,wait=0:contextlib.nullcontext(True)) if os.environ.get('NOLOCK') else f;swap.recover(swap.Journal({B + '/journal'!r}))"] if runs % 3 == 0 else [sys.executable, __file__, sys.argv[1], "0", sys.argv[3] if len(sys.argv) > 3 else "", json.dumps(T[:30])]
        P.append(subprocess.Popen(a, stderr=subprocess.DEVNULL))
    for t in random.sample(T, 6):   # a valid version must exist at every moment, for the blink of a same-name swap under a hidden name
        def ok(p, s):
            try: return swap.sha256(p) == s
            except FileNotFoundError: return False
        if not (ok(t["o"], t["so"]) or ok(t["f"], t["sn"]) or ok(t["o"], t["sn"]) or ok(t["o"], t["so"]) or ok(t["f"], t["sn"]) or any(ok(x, h) for x in hidden(t["o"]) for h in (t["so"], t["sn"])) or ok(t["o"], t["so"]) or ok(t["o"], t["sn"]) or ok(t["f"], t["sn"])): loss += 1
for p in P: p.wait()
left = {}
for d in DIRS:   # as the next job in the folder would do
    with swap.Journal(B + "/journal").folder(d): swap.settle_folder(d, swap.Journal(B + "/journal"))
left |= swap.recover(swap.Journal(B + "/journal")); bad = [k for k, v in left.items() if v not in ("done", "undone")]; new = old = 0
for t in T:
    e = {p: swap.sha256(p) for p in {t["o"], t["f"]} if os.path.exists(p)}
    if len(e) != 1: bad.append((os.path.basename(t["o"]), len(e))); continue
    p, s = e.popitem(); new += s == t["sn"]; old += s == t["so"]
    if s not in (t["so"], t["sn"]) or os.stat(p).st_mtime_ns != T0: bad.append(("content or date", os.path.basename(p)))
for d in DIRS:
    if os.stat(d).st_mtime_ns != D0 and not os.environ.get("NOLOCK"): bad.append("folder date")
    extra = [x for x in os.listdir(d) if " (2)." in x] if os.environ.get("NOLOCK") else []   # two jobs for one file, then an extra copy is the right answer
    if len(os.listdir(d)) - len(extra) != 40: bad.append(("files in folder", [x for x in os.listdir(d) if os.path.join(d, x) not in {q for t in T for q in (t["o"], t["f"])}]))
print(f"{runs} processes, {crashed} crashed on purpose, {new} files replaced, {old} still original, moments without a valid file {loss}, problems {bad}"); shutil.rmtree(B); sys.exit(bool(bad or loss))
