"""Workers and publisher with a real Postgres: every single trouble on its own, then all at once. Encoding is faked. Usage: test_fleet.py DIR [seconds of chaos] [seed]
ONLY=chaos runs just the last part, ONLY=REGEX just these cases, so that parts can run side by side in different folders.
Needs psycopg, and AV1_REENCODE_PG with the folder of the Postgres programs. AV1_REENCODE_PGDATA puts the database somewhere else than DIR, when that is on NFS."""
import fcntl, hashlib, json, os, random, re, shutil, signal, socket, subprocess, sys, time
from concurrent.futures import ThreadPoolExecutor
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__))); sys.path.insert(0, ROOT)
import fleet, job, media as M, swap
T0, D0 = 1262304000_123456789, 1300000000_987654321; SECRET = "Geheim äö 'x'"
new_of = lambda b: b"NEW!" + b[4:len(b) * 6 // 10]


def fake(path, work, rules, log, keep=None, watch=None):
    try: ident = swap.identity(path)
    except FileNotFoundError: raise M.Skip("the file is gone") from None
    b = open(path, "rb").read(); watch.folder = work; watch.facts.update(codec="h264", old_bytes=len(b), rules=job.RULES, preset=int(M.PRESET)); watch.step("encode", 100, "crf 30"); open(watch.now_["files"][0], "w").write("frame=  40\nprogress=continue\n"); time.sleep(float(os.environ.get("SLOW", "0")) or random.uniform(0, .3)); log("reading " + path)
    watch.step(None)
    if swap.identity(path) != ident: raise M.Skip("changed while it was being read")
    if b[:4] == b"NEW!": raise M.Skip("already av1")
    if b[:4] == b"SKIP": raise M.Skip(f"cannot use {path}")
    if b[:4] == b"FAIL": raise M.Failed("the finished file scored too low")
    if b[:4] == b"BOOM": raise RuntimeError(f"{path}: disk trouble")
    n = new_of(b); o = f"{work}/{os.getpid()}"; open(o, "wb").write(n); sha = hashlib.sha256(n).hexdigest(); job.store(o, keep, sha, log); os.unlink(o)
    weak = b[:4] == b"WEAK"
    return dict(ok=not weak, crf=49 if weak else 30, score=15.0 if weak else 75.0, score_low=10.0 if weak else 70.0, sha_old=hashlib.sha256(b).hexdigest(), sha_new=sha, old_bytes=len(b), new_bytes=len(n), final=M.final_name(path, "mkv" if path.lower().endswith(".mkv") else "mp4"))


if len(sys.argv) > 2 and sys.argv[1] == "child":
    if "REAL" not in os.environ: job.process = fake; M.all_played = M.same_length = lambda *a: None   # the videos here are only noise
    exec(os.environ.get("EVIL", ""))   # a test can put trouble into this process
    sys.argv[1:] = sys.argv[2:]; sys.exit(fleet.main())

W = os.path.abspath(sys.argv[1]); SEC = float(sys.argv[2]) if len(sys.argv) > 2 else 30; PG = os.environ["AV1_REENCODE_PG"] + "/"; DATA = os.environ.get("AV1_REENCODE_PGDATA", W + "/db"); bad = []; checks = 0; ONLY = os.environ.get("ONLY", "")
os.environ.update(PGHOST=DATA + "/sock", PGUSER="t", PGDATABASE="postgres")
def check(what, ok, more=""):
    global checks; checks += 1
    if not ok: bad.append(what); print("FAIL", what, str(more)[:600], flush=True)


class Farm:
    def __init__(self, name, files):
        self.name, self.d = name, f"{W}/{name}"; self.lib, self.st, self.work = self.d + "/lib", self.d + "/staging", self.d + "/w"; [os.makedirs(p, exist_ok=True) for p in (self.st, self.work)]; self.files = {}
        for k, (rel, kind) in enumerate(files.items()):
            p = f"{self.lib}/{rel}"; os.makedirs(os.path.dirname(p), exist_ok=True); b = kind.encode() + random.randbytes(60_000 + 10 * k); open(p, "wb").write(b); os.utime(p, ns=(T0, T0)); self.files[rel] = b
        for d, _, _ in os.walk(self.lib): os.utime(d, ns=(D0, D0))
        subprocess.run([PG + "createdb", name], check=True); self.first = self.go("scan")
    def cmd(self, do, *a):
        c = [sys.executable, os.path.abspath(__file__), "child", do]
        if do in ("scan", "work", "publish", "resume"): c += ["--library", self.lib, "--staging", self.st]
        if do in ("scan", "work") and "--min-size" not in a: c += ["--min-size", "0"]
        if do in ("scan", "work", "publish") and "--settle" not in a: c += ["--settle", "0"]
        if do == "work": c += ["--work", self.work]
        if do in ("work", "publish"): c += ["--pause", ".05"]
        return c + list(a)
    def env(self, env): return {**os.environ, "PGDATABASE": self.name, "AV1_REENCODE_LEASE": "3", **env}
    def go(self, do, *a, **env):
        r = subprocess.run(self.cmd(do, *a), env=self.env(env), capture_output=True, text=True, timeout=300); self.err = r.stderr; self.out = r.stdout; return r.returncode
    def start(self, do, *a, **env): return subprocess.Popen(self.cmd(do, *a), env=self.env(env), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    def sql(self, q): return [l.split("|") for l in subprocess.run([PG + "psql", "-qAt", "-c", q, self.name], capture_output=True, text=True, check=True).stdout.splitlines()]
    def good_copy(self, rel): return any(open(f"{self.st}/files/{x}", "rb").read() == new_of(self.files[rel]) for x in self.staged())
    def state(self, rel): return self.sql(f"SELECT state, tries, coalesce(reason, '') FROM files WHERE id = '{hashlib.sha256(os.fsencode(rel)).hexdigest()[:16]}'")[0]
    def saved(self):
        """what the statistics say against what the disk says"""
        n, a, b, k = map(int, self.sql("SELECT count(*), coalesce(sum(old_bytes), 0), coalesce(sum(new_bytes), 0), count(DISTINCT id) FROM published")[0]); X = [f for f, c in self.files.items() if self.replaced(f)]
        return (n, a, b, k) == (len(X), sum(len(self.files[f]) for f in X), sum(len(new_of(self.files[f])) for f in X), len(X)) and int(self.sql("SELECT count(*) FROM runs WHERE ended IS NULL")[0][0]) == int(self.sql("SELECT count(*) FROM files WHERE state = 'working'")[0][0])
    def results(self): return [f"{i}-{t}" for i, t in self.sql("SELECT id, token FROM files WHERE state = 'ready' ORDER BY id")]
    def staged(self): return sorted(os.listdir(self.st + "/files"))
    def videos(self): return [x for x in self.staged() if not x.endswith((".json", ".swap"))]
    def tree(self): return {os.path.relpath(os.path.join(d, n), self.lib): (open(os.path.join(d, n), "rb").read(), os.stat(os.path.join(d, n)).st_mtime_ns) for d, _, fs in os.walk(self.lib) for n in fs if os.path.isfile(os.path.join(d, n))}
    def replaced_only(self, rel): f = f"{self.lib}/{M.final_name(rel, 'mp4')}"; return os.path.isfile(f) and open(f, "rb").read() == new_of(self.files[rel])
    def replaced(self, rel):
        t = self.tree(); f = M.final_name(rel, "mp4"); return t.get(f) == (new_of(self.files[rel]), T0) and (f == rel or rel not in t)


WAIT = "def wait(f):\n open(f, 'w').close()\n while not os.path.exists(f + '.go'): time.sleep(.02)\n"
def until(p, sec=30):
    end = time.time() + sec
    while not os.path.exists(p) and time.time() < end: time.sleep(.02)
    return os.path.exists(p)

A, B = f"a/{SECRET} 1.mp4", f"b/{SECRET} 2.wmv"
CASES = {}
def case(f): CASES[f.__name__.replace("_", " ")] = f; return f

@case
def plain(n):
    F = Farm("plain", {A: "GOOD", B: "GOOD", f"a/{SECRET} 3.mp4": "SKIP", f"a/{SECRET} 4.mp4": "FAIL", f"a/{SECRET} 5.txt": "GOOD"}); os.makedirs(F.lib + "/empty")
    for d, _, fs in os.walk(F.lib, topdown=False): [os.chmod(f"{d}/{x}", 0o444) for x in fs]; os.chmod(d, 0o555)   # workers get along without any right to write
    before = F.tree(); check(n + ": worker", F.go("work", "--once") == 0, F.err); check(n + ": dry run", F.go("publish") == 0 and "2 of 2" in F.out, F.out + F.err); check(n + ": nothing changed so far", F.tree() == before)
    for d, _, fs in os.walk(F.lib): os.chmod(d, 0o755)
    for d in ("a", "b"): os.utime(f"{F.lib}/{d}", ns=(D0, D0))
    check(n + ": publisher", F.go("publish", "--replace", "--once") == 0, F.err); log = F.err
    check(n + ": replaced", F.replaced(A) and F.replaced(B), F.sql("SELECT * FROM files")); check(n + ": staging empty", not F.staged(), F.staged()); check(n + ": folder dates", all(os.stat(f"{F.lib}/{d}").st_mtime_ns == D0 for d in "ab"))
    check(n + ": others stay", F.state(f"a/{SECRET} 3.mp4")[0] == "skipped" and F.state(f"a/{SECRET} 4.mp4")[0] == "failed" and len(F.tree()) == 5)
    F.go("scan"); check(n + ": own results are not new", F.state(A)[0] == "done"); F.go("work", "--once"); check(n + ": own result under a new name is left alone", F.state(B[:-3] + "mp4")[0] == "done" and F.sql("SELECT count(*) FROM files") == [["4"]] and F.sql("SELECT count(*) FROM runs") == [["4"]], F.sql("SELECT * FROM files"))
    dump = subprocess.run([PG + "pg_dump", F.name], capture_output=True, text=True).stdout; check(n + ": no names in database and log", "Geheim" not in dump + log + F.err and "GOOD" not in dump and "history" in dump, log)
    check(n + ": status", F.go("status") == 0 and "done" in F.out, F.err); F.go("requeue", "failed"); check(n + ": requeue", F.state(f"a/{SECRET} 4.mp4")[0] == "queued")

@case
def original_changed_after_encoding(n):
    F = Farm("changed", {A: "GOOD"}); F.go("work", "--once"); b = b"GOOD" + random.randbytes(60_000); open(f"{F.lib}/{A}", "wb").write(b); os.utime(f"{F.lib}/{A}", ns=(T0, T0))
    F.go("publish", "--replace", "--once"); check(n + ": stays", F.tree()[A][0] == b and F.state(A)[0] == "queued" and not F.staged(), F.err); F.files[A] = b; F.go("work", "--once"); F.go("publish", "--replace", "--once"); check(n + ": then replaced", F.replaced(A), F.err)

@case
def statistics(n):
    F = Farm("stats", {A: "GOOD", B: "GOOD", "a/s.mp4": "SKIP"}); w = F.start("work", "--once", SLOW="4"); live = None; end = time.time() + 15
    while not live and time.time() < end: live = F.sql("SELECT step, share, detail FROM runs WHERE step IS NOT NULL"); time.sleep(.1)
    check(n + ": live progress", live and live[0] == ["encode", "0.4", "crf 30"], live); check(n + ": worker is known", F.sql("SELECT kind, doing FROM programs") == [["worker", "working"]]); check(n + ": status", F.go("status") == 0 and "encode 40% crf 30" in F.out, F.out + F.err); w.wait(60)
    F.go("publish", "--replace", "--once"); check(n + ": saved", F.saved() and True, F.sql("SELECT * FROM published"))
    check(n + ": facts of every try", F.sql("SELECT outcome, facts->>'codec', (facts->'times'->>'encode')::float > 1 FROM runs ORDER BY outcome") == [["ready", "h264", "t"], ["ready", "h264", "t"], ["skipped", "h264", "t"]], F.sql("SELECT outcome, facts FROM runs"))
    F.sql("TRUNCATE files, history, runs, published, farm, scans, programs"); F.go("scan"); F.go("publish", "--replace", "--once"); F.go("publish", "--replace", "--once"); check(n + ": back after the database was lost", F.sql("SELECT count(*), sum(old_bytes) FROM published") == [["2", str(len(F.files[A]) + len(F.files[B]))]], F.sql("SELECT * FROM published") + [F.err])
    with open(F.st + "/published.jsonl", "ab") as f: f.write(b'{"token": "cut off')
    G = F.files[f"a/{SECRET} 9.mp4"] = b"GOOD" + random.randbytes(60_000); p = f"{F.lib}/a/{SECRET} 9.mp4"; open(p, "wb").write(G); os.utime(p, ns=(T0, T0)); F.go("scan"); F.go("work", "--once"); F.go("publish", "--replace", "--once"); F.sql("TRUNCATE published"); F.go("publish", "--replace", "--once"); check(n + ": a cut line does no harm", F.sql("SELECT count(*) FROM published") == [["3"]], F.err)

@case
def same_name_on_another_machine(n):
    F = Farm("node", {A: "GOOD", B: "GOOD"}); same = "os.getpid = lambda: 7"   # like a pod that moved
    for k in ("one", "two"): F.go("work", "--once", "--limit", "1", NODE_NAME=k, EVIL=same)
    check(n, F.sql("SELECT node FROM programs WHERE kind = 'worker'") == [["two"]] and F.sql("SELECT node FROM runs ORDER BY started") == [["one"], ["two"]], F.sql("SELECT * FROM programs"))

@case
def files_move_and_go(n):
    F = Farm("move", {A: "GOOD", B: "GOOD", "a/s.mp4": "SKIP", "a/f.mp4": "FAIL", "a/t1.mp4": "SKIP", "a/t2.mp4": "SKIP"}); shutil.copy2(f"{F.lib}/a/t1.mp4", f"{F.lib}/a/t2.mp4"); F.go("scan"); F.go("work", "--once"); F.go("publish", "--replace", "--once"); runs = F.sql("SELECT count(*) FROM runs")
    os.makedirs(F.lib + "/new/deep"); mv = lambda a, b: os.rename(f"{F.lib}/{a}", f"{F.lib}/{b}"); mv(A, "new/done.mp4"); mv(B[:-3] + "mp4", "new/deep/done2.mp4"); mv("a/s.mp4", "new/s.mp4"); mv("a/f.mp4", "new/deep/f.mp4"); F.go("scan"); check(n + ": counted", "4 renamed" in F.out and "0 new" in F.out and "0 gone" in F.out, F.out + F.err)
    check(n + ": keep what is known", [F.state(x)[0] for x in ("new/done.mp4", "new/deep/done2.mp4", "new/s.mp4", "new/deep/f.mp4")] == ["done", "done", "skipped", "failed"]); F.go("work", "--once"); check(n + ": no work for it", F.sql("SELECT count(*) FROM runs") == runs)
    mv("a/t1.mp4", "a/t3.mp4"); mv("a/t2.mp4", "a/t4.mp4"); F.go("scan"); check(n + ": twins are told apart", "2 renamed" in F.out and "0 new" in F.out and F.state("a/t3.mp4")[0] == "skipped", F.out); F.sql("UPDATE files SET state = 'queued' WHERE id IN ('" + fleet.short("a/t3.mp4") + "', '" + fleet.short("a/t4.mp4") + "')")
    os.rename(F.lib + "/new", F.d + "/away"); F.go("scan"); check(n + ": gone", "4 gone" in F.out and F.sql("SELECT count(*) FROM files WHERE here") == [["2"]], F.out); os.rename(F.d + "/away", F.lib + "/new"); F.go("scan"); check(n + ": back again", F.sql("SELECT count(*) FROM files WHERE here") == [["6"]] and F.state("new/s.mp4")[0] == "skipped" and "0 new" in F.out, F.out)
    F.sql("UPDATE files SET state = 'skipped', reason = 'the file is gone' WHERE id = '" + fleet.short("new/s.mp4") + "'"); F.go("scan"); check(n + ": passing reasons do not last", F.state("new/s.mp4")[0] == "queued", F.out)
    os.unlink(F.lib + "/a/t3.mp4"); F.go("scan"); F.go("work", "--limit", "9", "--once"); check(n + ": nobody works on a file that is gone", F.state("a/t3.mp4")[0] == "queued" and F.state("a/t4.mp4")[0] == "skipped")

@case
def results_below_the_limit(n):
    F = Farm("small", {A: "GOOD", B: "GOOD"}); open(F.lib + "/a/tiny.mp4", "wb").write(b"GOOD" * 100); big = lambda do, *a: F.go(do, *a, "--min-size", "50000"); big("scan"); check(n + ": small ones are only counted", F.out.startswith("2 files: 0 new") and F.sql("SELECT files, small, small_bytes FROM scans ORDER BY at DESC LIMIT 1") == [["2", "1", "400"]], F.out + F.err)
    big("work", "--once"); F.go("publish", "--replace", "--once"); big("scan"); check(n + ": still there after they shrank", F.saved() and F.sql("SELECT state, count(*) FROM files WHERE here GROUP BY 1") == [["done", "2"]] and F.out.startswith("2 files: 0 new, 0 changed, 1 renamed, 0 gone"), F.out + F.err); big("scan"); check(n + ": again", F.out.startswith("2 files: 0 new, 0 changed, 0 renamed, 0 gone"), F.out)
    check(n + ": no names of files that are not in the queue", "tiny" not in open(F.st + "/names.jsonl").read() and fleet.short(M.final_name(B, "mp4")) in open(F.st + "/names.jsonl").read())

@case
def files_that_are_still_arriving(n):
    F = Farm("settle", {A: "GOOD"}); p = F.lib + "/a/late.mp4"; open(p, "wb").write(b"GOOD" + random.randbytes(9000)); os.utime(p, ns=(T0, T0)); F.go("scan", "--settle", "24"); check(n + ": waits, whatever its date says", "1 waiting" in F.out and "0 new" in F.out and F.sql("SELECT count(*) FROM files") == [["1"]], F.out)
    open(f"{F.lib}/{A}", "ab").write(b"more"); F.go("scan", "--settle", "24"); check(n + ": changed ones too", "2 waiting" in F.out and "0 changed" in F.out, F.out); time.sleep(1.1); F.go("scan", "--settle", "0.0003"); check(n + ": then its turn", "1 new" in F.out and "1 changed" in F.out and "0 waiting" in F.out, F.out)

@case
def new_rules(n):
    F = Farm("rules", {"a/1.mp4": "SKIP", "a/2.mp4": "SKIP"}); F.go("work", "--once"); F.go("requeue", "skipped", "--old-rules"); check(n + ": nothing to do", F.out.startswith("0"), F.out + F.err); F.sql("UPDATE files SET rules = 0 WHERE id = '" + fleet.short("a/1.mp4") + "'"); F.go("requeue", "skipped", "--old-rules"); check(n, F.out.startswith("1 ") and F.state("a/1.mp4")[0] == "queued" and F.state("a/2.mp4")[0] == "skipped", F.out)
    A, B, N = "a/1.mp4", "a/2.mp4", "a/3.mp4"; F = Farm("redo", dict.fromkeys((A, B, N), "GOOD")); F.go("work", "--once"); two = ["requeue", "ready", "--old-rules"]; before = F.staged(); old, other, newer = (fleet.short(k) for k in (A, B, N))
    def made_by(i, rules):   # as if other rules had made it
        F.sql(f"UPDATE files SET result = jsonb_set(result, '{{rules}}', '{rules}') WHERE id = '{i}'"); p = next(f"{F.st}/files/{q}" for q in F.staged() if q.startswith(i) and q.endswith(".json")); r = json.load(open(p)); open(p, "w").write(json.dumps(dict(r, rules=rules)))
    made_by(old, 1); made_by(newer, 99); states = lambda: [F.state(k)[0] for k in (A, B, N)]
    check(n + ": finished ones only with --old-rules", F.go("requeue", "ready") == 2 and states() == ["ready"] * 3, F.err)
    check(n + ": only those that do not fit any more", F.go(*two) == 0 and F.out.startswith("1 ") and states() == ["queued", "ready", "ready"], (F.out, F.err, states())); check(n + ": nothing is deleted", F.staged() == before, F.staged())
    c = F.go("publish", "--replace", "--once"); left = F.staged(); check(n + ": the publisher tidies up and does not use it", c == 0 and F.state(A)[0] == "queued" and not F.replaced(A) and F.replaced(B) and not any(q.startswith(old) for q in left), (c, F.err, F.state(A), left))
    F.go("work", "--once"); c = F.go("publish", "--replace", "--once"); check(n + ": made again and replaced", c == 0 and F.state(A)[0] == "done" and F.replaced(A), (c, F.err, F.state(A)))
    F = Farm("redomark", {A: "GOOD"}); F.go("work", "--once"); made_by(old, 1); open(next(f"{F.st}/files/{q[:-5]}.swap" for q in F.staged() if q.endswith(".json")), "w").close(); F.go(*two); c = F.go("publish", "--replace", "--once")   # an old database came back in the middle of a swap
    check(n + ": back in the queue with an open swap", c == 0 and F.state(A)[0] == "queued" and not F.replaced(A) and not F.staged(), (c, F.err, F.state(A), F.staged()))
    for state, token in (("queued", None), ("working", "other")):   # and somebody decides about the video while the publisher sorts the swap out
        F = Farm("redolate" + state, {A: "GOOD"}); F.go("work", "--once"); open(next(f"{F.st}/files/{q[:-5]}.swap" for q in F.staged() if q.endswith(".json")), "w").close()
        c = F.go("publish", "--replace", "--once", EVIL=f"real = fleet.save\ndef save(*a):\n real(*a); fleet.DB()(lambda c: fleet.move(c, '{old}', '{state}', 'meanwhile', token={token!r}))\nfleet.save = save")
        check(n + f": {state} while the publisher sorts out an open swap", c == 0 and F.state(A)[0] == state and not F.replaced(A) and not F.staged(), (c, F.err, F.state(A), F.staged()))
    F = Farm("redorace", {A: "GOOD"}); F.go("work", "--once"); made_by(old, 1); c = F.go("publish", "--replace", "--once", EVIL="real = fleet.Publisher.place\ndef place(self, f):\n self.db(lambda c: fleet.move(c, f['id'], 'queued', 'again', tries=0, token=None)); return real(self, f)\nfleet.Publisher.place = place")
    check(n + ": back in the queue just before the publisher starts", c == 0 and F.state(A)[0] == "queued" and not F.replaced(A), (c, F.err, F.state(A)))

@case
def two_scans(n):
    F = Farm("scans", {A: "GOOD"}); a = F.start("scan", EVIL=WAIT + f"real = fleet.save\ndef sv(*q): wait({F.d + '/w1'!r}); return real(*q)\nfleet.save = sv"); until(F.d + "/w1"); c = F.go("scan"); open(F.d + "/w1.go", "w").close(); check(n, c == 5 and a.wait(20) == 0, (c, F.err))

@case
def note_lost_after_the_swap(n):
    for i, change in enumerate((dict(token="x"), dict(id="x"), dict(new_bytes=5), dict(old_bytes=None), dict(sha_new=None), dict(target=None), None)):
        F = Farm(f"odd{i}", {A: "GOOD"}); F.go("work", "--once"); F.go("publish", "--replace", "--once", AV1_REENCODE_CRASH_AT="fleet-swapped"); j = f"{F.st}/files/" + [x for x in F.staged() if x.endswith(".json")][0]; r = json.load(open(j)); open(j, "w").write(json.dumps({} if change is None else {**r, **change}))
        c = F.go("publish", "--replace", "--once"); check(f"{n} {change}", c == 4 and os.path.exists(F.st + "/STOP") and F.good_copy(A) and F.sql("SELECT count(*) FROM published") == [["0"]] and not os.path.exists(F.st + "/published.jsonl"), (c, F.state(A), F.err)); c = F.go("resume", "--discard", os.path.basename(j)[:-5]); check(f"{n} {change}: settled by hand", c == 0 and F.go("publish", "--replace", "--once") == 0 and not F.staged(), (F.staged(), F.err))
    for i, kind in enumerate(("cut", "missing")):
        F = Farm(f"note{i}", {A: "GOOD"}); F.go("work", "--once"); F.go("publish", "--replace", "--once", AV1_REENCODE_CRASH_AT="fleet-swapped"); os.truncate(f"{F.lib}/{A}", 0); j = f"{F.st}/files/" + [x for x in F.staged() if x.endswith(".json")][0]
        open(j, "w").write("{") if kind == "cut" else os.unlink(j); c = F.go("publish", "--replace", "--once"); F.go("resume"); d = F.go("publish", "--replace", "--once"); check(f"{n} {kind}", c == d == 4 and F.good_copy(A) and len(F.staged()) == 2 + (kind == "cut"), (c, d, F.staged(), F.err))

@case
def first_publisher_goes_on_after_the_second_took_over(n):
    # it lost both locks right before the swap, the second one found the original in place, and the new file gets damaged
    for i, (r, harm, before) in enumerate((r, h, b) for r in (A, B) for h in (True, False) for b in (True, False)):
        F = Farm(f"race{i}", {r: "GOOD"}); F.go("work", "--once"); w, x, new = F.d + "/a", F.d + "/b", f"{F.lib}/{M.final_name(r, 'mp4')}"
        hold = f"real = swap.replace\ndef rp(*q): wait({w!r}); return real(*q)\nswap.replace = rp" if before else f"real = swap._stage\ndef st(*q): real(*q); wait({w!r})\nswap._stage = st"
        a = F.start("publish", "--replace", "--once", EVIL=WAIT + hold); until(w); F.sql("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE pid <> pg_backend_pid() AND datname = current_database()"); os.rename(F.st + "/publisher.lock", F.st + "/old.lock")
        b = F.start("publish", "--replace", "--once", EVIL=WAIT + f"real = fleet.Publisher.ready\ndef rd(*q, **z): wait({x!r}); return real(*q, **z)\nfleet.Publisher.ready = rd"); until(x); open(w + ".go", "w").close(); a.wait(30); hit = open(new, "rb").read() == new_of(F.files[r]) if os.path.exists(new) else False
        if harm and hit: os.truncate(new, 500)
        open(x + ".go", "w").close(); b.wait(30); c = F.go("publish", "--replace", "--once")
        if harm and hit: check(f"{n} {i}: good copy kept", c == 4 and F.good_copy(r), (c, F.state(r), F.staged(), F.err))
        else: check(f"{n} {i}", c == 0 and F.replaced(r) and F.state(r)[0] == "done" and F.saved() and not F.staged(), (hit, c, F.state(r), F.staged(), F.err))
        check(f"{n} {i}: who was cut off cannot start any more", hit != before, hit)

@case
def first_publisher_starts_while_the_second_takes_back(n):
    # it opens the staged video right after the second one looked for open swaps, and right before the video gets another name
    for i, r in enumerate((A, B)):
        F = Farm(f"tight{i}", {r: "GOOD"}); F.go("work", "--once"); w, x, y, new = F.d + "/a", F.d + "/b", F.d + "/c", f"{F.lib}/{M.final_name(r, 'mp4')}"
        a = F.start("publish", "--replace", "--once", EVIL=WAIT + f"real = swap.replace\ndef rp(*q): wait({w!r}); return real(*q)\nswap.replace = rp\nst = swap._stage\ndef sg(*q): st(*q); wait({y!r})\nswap._stage = sg"); until(w); F.sql("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE pid <> pg_backend_pid() AND datname = current_database()"); os.rename(F.st + "/publisher.lock", F.st + "/old.lock")
        b = F.start("publish", "--replace", "--once", EVIL=WAIT + f"import re\nreal = os.rename\ndef rn(p, q):\n if re.search(r'-[0-9a-f]{{16}}\\.\\d+$', str(q)): wait({x!r})\n return real(p, q)\nos.rename = rn"); reached = until(x); open(w + ".go", "w").close(); until(y); open(x + ".go", "w").close(); b.wait(30); kept = bool(F.good_copy(r)) and any(q.endswith(".swap") for q in F.staged())
        open(y + ".go", "w").close(); a.wait(30); hit = os.path.exists(new) and open(new, "rb").read() == new_of(F.files[r]); hit and os.truncate(new, 500); c = F.go("publish", "--replace", "--once"); check(f"{n} {i}", reached and kept and hit and c == 4 and F.good_copy(r), (reached, kept, hit, c, F.staged(), F.err))

@case
def crash_while_taking_back(n):
    for i, r in enumerate((A, B)):
        F = Farm(f"back{i}", {r: "GOOD"}); F.go("work", "--once"); a = F.go("publish", "--replace", "--once", AV1_REENCODE_CRASH_AT="fleet-marked"); b = F.go("publish", "--replace", "--once", AV1_REENCODE_CRASH_AT="fleet-taken-back"); c = F.go("publish", "--replace", "--once"); d = F.go("publish", "--replace", "--once"); check(f"{n} {i}", (a, b, c, d) == (77, 77, 0, 0) and F.replaced(r) and F.saved() and not F.staged(), (a, b, c, d, F.state(r), F.staged(), F.err))

@case
def second_publisher_looked_too_early(n):
    # the first one does its whole swap between the look of the second one at the library and the new name for the staged video
    for i, (r, harm, point) in enumerate((r, h, p) for r in (A, B) for h in (True, False) for p in ("read", "rename")):
        F = Farm(f"early{i}", {r: "GOOD"}); F.go("work", "--once"); w, x, new = F.d + "/a", F.d + "/b", f"{F.lib}/{M.final_name(r, 'mp4')}"
        a = F.start("publish", "--replace", "--once", EVIL=WAIT + f"real = swap.replace\ndef rp(*q): wait({w!r}); return real(*q)\nswap.replace = rp"); until(w); F.sql("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE pid <> pg_backend_pid() AND datname = current_database()"); os.rename(F.st + "/publisher.lock", F.st + "/old.lock")
        b = F.start("publish", "--replace", "--once", EVIL=WAIT + f"import re\nk = []; rn = os.rename; sh = swap.sha256\ndef hold(): k.clear(); k.extend('xxxx'); wait({x!r})\ndef f(p, q):\n if len(k) < 4 and re.search(r'-[0-9a-f]{{16}}\\.\\d+$', str(q)): hold()\n return rn(p, q)\ndef g(p, *q, **z):\n if {point!r} == 'read' and str(p).startswith({F.lib!r}) and len(k) < 4:\n  k.append(p)\n  if len(k) == 2: hold()\n return sh(p, *q, **z)\nos.rename = f; swap.sha256 = g")
        reached = until(x); open(w + ".go", "w").close(); a.wait(30); hit = os.path.exists(new) and open(new, "rb").read() == new_of(F.files[r]); harm and hit and os.truncate(new, 500); open(x + ".go", "w").close(); b.wait(30); c = F.go("publish", "--replace", "--once")
        if harm: check(f"{n} {i}: good copy kept", reached and hit and c == 4 and F.good_copy(r), (reached, hit, c, F.state(r), F.staged(), F.err))
        else: check(f"{n} {i}: counted", reached and hit and c == 0 and F.replaced(r) and F.state(r)[0] == "done" and F.saved() and not F.staged(), (reached, hit, c, F.state(r), F.staged(), F.err))

@case
def crash_while_the_staged_files_are_deleted(n):
    for i, (r, k) in enumerate((r, k) for r in (A, B) for k in (1, 2, 3)):
        F = Farm(f"del{i}", {r: "GOOD"}); F.go("work", "--once"); a = F.go("publish", "--replace", "--once", EVIL=f"un = os.unlink; ls = os.listdir; k = []\ndef u(p, *q, **z):\n un(p, *q, **z)\n if str(p).startswith({F.st + '/files/'!r}):\n  k.append(p)\n  if len(k) == {k}: os._exit(77)\nos.unlink = u; os.listdir = lambda *q: sorted(ls(*q), reverse=True)")
        b = F.go("publish", "--replace", "--once"); check(f"{n} {i}", (a, b) == (77, 0) and F.replaced(r) and F.state(r)[0] == "done" and F.saved() and not F.staged(), (a, b, F.state(r), F.staged(), F.err))

@case
def skipped_right_away_still_has_its_size(n):
    F = Farm("linked", {"a/video0.mp4": "GOOD"}); p = F.lib + "/a/video0.mp4"; os.link(p, F.d + "/second name"); F.go("work", "--once", REAL="1")
    check(n, F.state("a/video0.mp4")[2] == "has other hard links" and F.sql("SELECT facts->>'old_bytes' FROM runs") == [[str(os.path.getsize(p))]], (F.state("a/video0.mp4"), F.sql("SELECT outcome, facts FROM runs"), F.err))

@case
def video_moved_or_deleted_while_a_worker_looks_at_it(n):
    for i, what in enumerate((f"os.rename(p, os.path.dirname(p) + '/moved.mp4')", "os.unlink(p)")):
        F = Farm(f"looked{i}", {"a/video0.mp4": "GOOD"}); c = F.go("work", "--once", REAL="1", EVIL=f"real = M.probe\ndef f(p): {what}; return real(p)\nM.probe = f"); check(f"{n} {i}", c == 0 and F.state("a/video0.mp4")[0] == "skipped" and F.state("a/video0.mp4")[2] == "the file is gone", (c, F.state("a/video0.mp4"), F.err))
        F.go("scan")
        if not i: check(n + ": the new name gets its turn", F.state("a/moved.mp4")[0] == "queued", F.out)

STALE = "import errno\nk = []; real = {f}\ndef f(p, *q, **z):\n if {when} and len(k) < {times}:\n  k.append(p); {then}; raise OSError(errno.ESTALE, 'Stale file handle', p)\n return real(p, *q, **z)\n{f} = f"
@case
def file_exchanged_while_the_publisher_reads_it(n):
    C = "z/2.mp4"; here = lambda F: f"str(p) == {F.lib + '/' + A!r}"
    for i, (then, want) in enumerate((("pass", "done"), ("os.unlink(p)", "skipped"), ("os.rename(p, p + '.away')", "skipped"), ("open(p, 'ab').write(b'more')", "queued"))):
        F = Farm(f"stale{i}", {A: "GOOD", C: "GOOD"}); F.go("work", "--once"); c = F.go("publish", "--replace", "--once", EVIL=STALE.format(f="swap.sha256", when=here(F), times=1, then=then)); check(f"{n} {i}", c == 0 and F.state(A)[0] == want and F.replaced(C) and not os.path.exists(F.st + "/STOP"), (c, F.state(A), F.err))
    for i, (then, want) in enumerate((("os.unlink(p)", "skipped"), ("os.rename(p, p + '.away')", "skipped"), ("open(p, 'ab').write(b'more')", "queued"))):   # and when the server gives no error at all
        F = Farm(f"quiet{i}", {A: "GOOD", C: "GOOD"}); F.go("work", "--once"); c = F.go("publish", "--replace", "--once", EVIL=f"k = []; real = swap.sha256\ndef f(p, *q, **z):\n x = real(p, *q, **z)\n if {here(F)} and not k: k.append(1); {then}\n return x\nswap.sha256 = f"); check(f"{n}, no error {i}", c == 0 and F.state(A)[0] == want and F.replaced(C), (c, F.state(A), F.err))
    for i, (step, times) in enumerate((s, k) for s in ("fleet-marked", "fleet-swapped") for k in (1, 99)):
        F = Farm(f"stalemark{i}", {A: "GOOD"}); F.go("work", "--once"); F.go("publish", "--replace", "--once", AV1_REENCODE_CRASH_AT=step); c = F.go("publish", "--replace", "--once", EVIL=STALE.format(f="swap.sha256", when=here(F), times=times, then="pass")); check(f"{n}: after {step} {times}", c == (0 if times == 1 else 4) and (F.replaced(A) and not F.staged() if times == 1 else F.good_copy(A) and os.path.exists(F.st + "/STOP")), (c, F.state(A), F.err))
    F = Farm("stalelast", {A: "GOOD"}); F.go("work", "--once"); c = F.go("publish", "--replace", "--once", EVIL=STALE.format(f="swap.identity", when="any(x.endswith('.swap') for x in os.listdir(" + repr(F.st + "/files") + "))", times=1, then="pass")); check(n + ": right before the swap", c == 0 and F.state(A)[0] in ("ready", "done") and F.good_copy(A) and not os.path.exists(F.st + "/STOP"), (c, F.state(A), F.err)); F.sql("UPDATE files SET not_before = now()"); check(n + ": then replaced", F.go("publish", "--replace", "--once") == 0 and F.replaced(A) and F.saved(), F.err)

@case
def another_client_exchanges_the_file_while_the_publisher_reads_it(n):
    # AV1_REENCODE_OTHER=/mnt/x=/mnt/y: the same folder mounted a second time with a cache of its own, so that the first mount does not know about the change
    if "AV1_REENCODE_OTHER" not in os.environ: return
    mnt, srv = os.environ["AV1_REENCODE_OTHER"].split("="); C = "z/2.mp4"
    for i, (do, want) in enumerate((("os.unlink(s)", ("skipped",)), ("os.rename(s, s + '.away')", ("skipped",)), ("open(s + '.tmp', 'wb').write(b'GOOD' * 20000); os.rename(s + '.tmp', s)", ("queued",)), ("open(s, 'r+b').write(b'more')", ("queued",)))):
        F = Farm(f"client{i}", {A: "GOOD", C: "GOOD"}); F.go("work", "--once"); p = f"{F.lib}/{A}"; s = p.replace(mnt, srv, 1); log = F.d + "/said"
        c = F.go("publish", "--replace", "--once", EVIL=f"k = []; real = os.readv\ndef f(fd, *q):\n if not k and os.readlink(f'/proc/self/fd/{{fd}}') == {p!r}:\n  k.append(1); s = {s!r}; {do}\n  try: x = real(fd, *q); open({log!r}, 'w').write(f'{{x}} bytes'); return x\n  except OSError as e: open({log!r}, 'w').write(repr(e)); raise\n return real(fd, *q)\nos.readv = f")
        print(f"  {do[:28]:30} the read ends in {open(log).read() if os.path.exists(log) else 'nothing, it was not reached'}", flush=True); check(f"{n} {i}", c == 0 and F.state(A)[0] in want and F.replaced(C) and not os.path.exists(F.st + "/STOP") and os.path.exists(log), (c, F.state(A), F.err))

@case
def nobody_works_on_a_file_that_was_just_touched(n):
    F = Farm("young", {A: "GOOD", B: "GOOD"}); F.go("work", "--once", "--settle", "24"); check(n + ": worker waits", F.state(A)[:2] == ["queued", "0"] and not F.staged() and F.sql("SELECT min(not_before) > now() + interval '23 hours' FROM files") == [["t"]], F.sql("SELECT * FROM files"))
    F.sql("UPDATE files SET not_before = now()"); F.go("work", "--once"); F.go("publish", "--replace", "--once", "--settle", "24"); check(n + ": publisher waits", F.tree()[A][0] == F.files[A] and F.state(A)[0] == F.state(B)[0] == "ready" and len(F.videos()) == 2 and F.sql("SELECT min(not_before) > now() + interval '23 hours' FROM files") == [["t"]], F.sql("SELECT * FROM files"))
    F.sql("UPDATE files SET not_before = now()"); check(n + ": dry run", F.go("publish", "--settle", "24") == 3 and "0 of 2" in F.out, F.out + F.err); F.go("publish", "--replace", "--once"); check(n + ": then replaced", F.replaced(A) and F.replaced(B), F.err)

@case
def storage_error_that_went_away(n):
    for i, (r, op) in enumerate((r, o) for r in (A, B) for o in ("rename", "renamed", "look", "unlink", "utime")):
        F = Farm(f"blip{i}", {r: "GOOD", "z/2.mp4": "SKIP"}); F.go("work", "--once"); do = {"look": "swap.fresh"}.get(op, "os." + op.replace("renamed", "rename"))
        evil = f"import errno, os\nreal = {do}; hit = []; seen = []; st = swap._step\ndef step(x): seen.append(x); st(x)\nswap._step = step\ndef f(p, *q, **k):\n now = not hit and 'claimed' in seen and ({op!r}.startswith('rename') and str(q[0]).endswith('.old') or {op!r} in ('look', 'unlink') and str(p).endswith('.old') or {op!r} == 'utime' and os.path.isdir(p))\n if now:\n  hit.append(1)\n  if {op!r} == 'renamed': real(p, *q, **k)\n  raise OSError(errno.EIO, 'I/O error', p)\n return real(p, *q, **k)\n{do} = f"
        c = F.go("publish", "--replace", "--once", EVIL=evil); t = F.tree(); v = t.get(M.final_name(r, "mp4")); check(f"{n} {op} {r[-3:]}: clean end, then a stop", c == 4 and v and v[0] == new_of(F.files[r]) and F.good_copy(r) and "I/O error" in open(F.st + "/STOP").read() and "Geheim" not in F.err, (c, t.keys(), F.staged(), F.err)); F.go("resume"); c = F.go("publish", "--replace", "--once"); check(f"{n} {op} {r[-3:]}: goes on", c == 0 and F.replaced(r) and F.saved() and not F.staged() and os.stat(f"{F.lib}/{r[0]}").st_mtime_ns == D0, (c, F.err))

@case
def folder_date_cannot_be_put_back(n):
    for i, (r, how) in enumerate((r, h) for r in (A, B) for h in ("raise PermissionError(1, 'no', p)", "return")):
        F = Farm(f"keep{i}", {r: "GOOD"}); F.go("work", "--once"); evil = f"real = os.utime; seen = []\ndef u(p, *a, **k):\n if os.path.isdir(p):\n  seen.append(1)\n  if len(seen) > 1: {how}\n return real(p, *a, **k)\nos.utime = u"
        c = F.go("publish", "--replace", "--once", EVIL=evil); check(f"{n} {i}: stops", c == 4 and F.good_copy(r) and F.state(r)[0] != "done" and "date" in open(F.st + "/STOP").read(), (c, F.state(r), F.err)); F.go("resume"); c = F.go("publish", "--replace", "--once"); check(f"{n} {i}: put back later", c == 0 and F.replaced(r) and os.stat(f"{F.lib}/{r[0]}").st_mtime_ns == D0 and not F.staged(), (c, F.err))

@case
def list_of_names_damaged(n):
    for i, x in enumerate(("../out/f.mp4", "a/../../out/f.mp4", "a/other.mp4")):
        F = Farm(f"names{i}", {A: "GOOD"}); F.go("work", "--once"); os.makedirs(F.d + "/out"); [shutil.copy2(f"{F.lib}/{A}", p) for p in (F.d + "/out/f.mp4", F.lib + "/a/other.mp4")]; open(F.st + "/names.jsonl", "w").write(json.dumps([fleet.short(A), x]) + "\n")
        c, d = F.go("publish", "--replace", "--once"), F.go("work", "--once"); check(f"{n} {i}", c == 1 and "damaged" in F.err + str(d) or c == 1 and d == 0, (c, d, F.err)); check(f"{n} {i}: nothing replaced", all(open(p, "rb").read() == F.files[A] for p in (F.d + "/out/f.mp4", F.lib + "/a/other.mp4", f"{F.lib}/{A}")))

@case
def folder_exchanged_while_the_original_moves(n):
    for i, r in enumerate((A, B)):
        for crash in (True, False):
            F = Farm(f"swapdir{i}{crash:d}", {r: "GOOD"}); F.go("work", "--once"); d = f"{F.lib}/{r[0]}"; f = os.path.basename(r)
            evil = f"real = os.rename\ndef rn(a, b):\n if str(b).endswith('.old'):\n  os.rename = real; real({d!r}, {F.d + '/away'!r}); os.mkdir({d!r}); open({d + '/' + f!r}, 'wb').write(b'theirs'); real(a, b)\n  if {crash}: os._exit(77)\n  return\n return real(a, b)\nos.rename = rn"
            F.go("publish", "--replace", "--once", EVIL=evil); F.go("resume"); F.go("publish", "--replace", "--once"); check(f"{n} {i} {crash}: their file has its name", os.path.exists(d + "/" + f) and open(d + "/" + f, "rb").read() == b"theirs" and not [x for x in os.listdir(d) if x.endswith(".old")], (os.listdir(d), F.err)); away = [open(f"{F.d}/away/{x}", "rb").read() for x in os.listdir(F.d + "/away")]; check(f"{n} {i} {crash}: original still there", F.files[r] in away and F.good_copy(r), (F.staged(), F.err))

@case
def long_names_in_messages_of_the_tools(n):
    x = "a/" + "x" * 150 + "Geheim.mp4"; F = Farm("longname", {x: "GOOD"}); F.go("work", "--once", REAL="1"); log = F.err; F.go("status"); check(n, F.state(x)[0] == "skipped" and "Invalid data" in F.state(x)[2] and "xxxx" not in log + F.out + F.state(x)[2] and not re.search("Geheim|xxxx", subprocess.run([PG + "pg_dump", F.name], capture_output=True, text=True).stdout), (F.state(x), log))
    p = "/lib/one/" + "y" * 90 + "/" + "z" * 200 + ".mp4"; check(n + ": cut by the tool", not re.search("yyy|zzz", "".join(job.scrub("[in] Error opening " + p[:k] + "\nmore text", p) for k in range(12, 310, 7))) and job.scrub(p + ": bad", p) == "<file>: bad" and len(job.scrub("q" * 5000, p)) < 700)

@case
def old_database_leaves_nothing_open(n):
    F = Farm("open", {A: "GOOD"}); F.go("work", "--once"); F.go("publish", "--replace", "--once", AV1_REENCODE_CRASH_AT="fleet-swapped"); F.sql("UPDATE runs SET ended = NULL, outcome = NULL"); F.sql("UPDATE files SET state = 'working', lease = now() + interval '1 hour'"); F.sql("INSERT INTO runs (token, id, worker, node) VALUES ('x', 'y', 'z', 'z')"); F.go("publish", "--replace", "--once"); check(n + ": run ended", F.sql("SELECT token FROM runs WHERE ended IS NULL") == [["x"]], F.sql("SELECT * FROM runs")); F.go("scan"); check(n + ": strays end with a scan", F.saved(), F.sql("SELECT * FROM runs"))
    F = Farm("open2", {A: "GOOD"}); F.go("work", "--once"); F.go("publish", "--replace", "--once", AV1_REENCODE_CRASH_AT="fleet-swapped"); F.sql("TRUNCATE files, runs, published, history, farm"); F.go("scan", "--settle", "24"); F.go("publish", "--replace", "--once"); F.go("scan"); check(n + ": result is not a changed file", F.state(A)[0] == "done" and "0 changed" in F.out, F.out)

@case
def another_file_with_the_same_size_and_date(n):
    F = Farm("same", {A: "GOOD"}); F.go("work", "--once"); F.go("publish", "--replace", "--once"); z = os.stat(f"{F.lib}/{A}"); q = F.lib + "/a/else.mp4"; open(q, "wb").write(b"GOOD" + random.randbytes(z.st_size - 4)); os.utime(q, ns=(T0, T0)); os.unlink(f"{F.lib}/{A}"); F.go("scan"); check(n, "1 new" in F.out and "0 renamed" in F.out and F.state("a/else.mp4")[0] == "queued", F.out)

@case
def paused_workers(n):
    F = Farm("paused", {A: "GOOD", B: "GOOD", "a/three.mp4": "GOOD"}); count = lambda s: int(F.sql(f"SELECT count(*) FROM files WHERE state = '{s}'")[0][0]); doing = lambda: F.sql("SELECT doing FROM programs ORDER BY seen DESC LIMIT 1")[0][0]; me = socket.gethostname()
    def until(f, s=40):
        end = time.time() + s
        while not (r := f()) and time.time() < end: time.sleep(.1)
        return r
    F.sql("INSERT INTO paused VALUES ('somebody else')"); x = F.d + "/w1"; w = F.start("work", "--pause", "1", EVIL=WAIT + f"real = job.process\ndef pr(*q, **k): wait({x!r}); return real(*q, **k)\njob.process = pr"); check(n + ": only the one that is meant", until(lambda: os.path.exists(x)) and count("working") == 1)
    F.sql("INSERT INTO paused VALUES ('*')"); open(x + ".go", "w").close()   # the video is only finished after this
    check(n + ": the video is finished, then no other one", until(lambda: doing() == "paused") and (count("ready"), count("working"), count("queued")) == (1, 0, 2), F.sql("SELECT state FROM files")); seen = lambda: float(F.sql("SELECT extract(epoch FROM max(seen)) FROM programs")[0][0]); t = seen(); time.sleep(2.5); check(n + ": still there, says so and waits", w.poll() is None and seen() > t + 1 and doing() == "paused" and count("queued") == 2)
    w.terminate(); w.wait(20); w = F.start("work", "--pause", "1", SLOW="3"); check(n + ": also after a restart", until(lambda: F.sql("SELECT count(*) FROM programs") == [["2"]]) and until(lambda: doing() == "paused") and not time.sleep(2) and count("queued") == 2)
    F.sql(f"DELETE FROM paused WHERE worker = '*'; INSERT INTO paused VALUES ('{me}')"); time.sleep(2.5); check(n + ": itself", count("queued") == 2); F.sql(f"DELETE FROM paused WHERE worker = '{me}'"); check(n + ": then it goes on", until(lambda: count("ready") == 3), F.sql("SELECT state FROM files")); w.terminate(); w.wait(20)

@case
def tables_of_another_version(n):
    F = Farm("layout", {A: "GOOD"}); F.sql("UPDATE layout SET n = n + 1"); check(n, all(F.go(*q) == 1 and "layout" in F.err for q in (("scan",), ("work", "--once"), ("publish", "--replace", "--once"))), F.err); F.sql("UPDATE layout SET n = 1"); F.sql("DROP TABLE verdicts, paused"); old = F.sql("SELECT * FROM files"); check(n + ": looking does not change them", F.go("publish", "--once") == 0 and F.sql("SELECT n, to_regclass('verdicts') IS NULL FROM layout") == [["1", "t"]], F.err); c = F.go("scan"); check(n + ": the first one is brought up to date", c == 0 and F.sql("SELECT n FROM layout") == [[str(fleet.LAYOUT)]] and F.sql("SELECT count(*) FROM verdicts") == [["0"]] and F.sql("SELECT * FROM files") == old and F.go("work", "--once") == 0 and F.state(A)[0] == "ready", F.err)
    F.sql("DROP TABLE layout"); check(n + ": from before there were numbers", F.go("scan") == 1 and "layout 0" in F.err, F.err)

@case
def note_that_does_not_fit(n):
    for i, (c, want) in enumerate(((dict(rules=job.RULES_FROM - 1), "failed"), (dict(preset=6), "failed"), (dict(score=job.Rules.score - .1), "failed"), (dict(score_low=job.Rules.score_min - .1), "failed"), (dict(crf=None), "failed"), (dict(old_bytes=10 ** 12), "queued"), (dict(new_bytes=5), "queued"), (dict(token="x"), "queued"), (dict(id="x"), "queued"))):
        F = Farm(f"unfit{i}", {A: "GOOD"}); F.go("work", "--once"); j = f"{F.st}/files/" + [x for x in F.staged() if x.endswith(".json")][0]; r = dict(json.load(open(j)), **c); open(j, "w").write(json.dumps(r)); e = F.go("publish", "--replace", "--once"); check(f"{n} {c}", e == 0 and F.tree()[A][0] == F.files[A] and F.state(A)[0] == want and F.sql("SELECT count(*) FROM published") == [["0"]], (e, F.state(A), F.err))

@case
def note_that_just_fits(n):
    F = Farm("fits", {A: "GOOD"}); F.go("work", "--once"); j = f"{F.st}/files/" + [x for x in F.staged() if x.endswith(".json")][0]; r = dict(json.load(open(j)), rules=job.RULES_FROM, score=job.Rules.score, score_low=job.Rules.score_min); open(j, "w").write(json.dumps(r)); e = F.go("publish", "--replace", "--once"); check(n, e == 0 and F.state(A)[0] == "done" and F.sql("SELECT count(*) FROM published") == [["1"]], (e, F.state(A), F.err))

@case
def original_with_a_part_that_is_not_played(n):
    for i, (what, want) in enumerate((("M.Skip(f'a part of {p} is in the file but not played')", "skipped"), ("subprocess.TimeoutExpired('ffprobe', 1800)", "ready"))):
        F = Farm(f"leftout{i}", {A: "GOOD", B: "GOOD"}); F.go("work", "--once"); F.sql("UPDATE files SET result = jsonb_set(result, '{rules}', '3')")
        for j in (f"{F.st}/files/{x}" for x in F.staged() if x.endswith(".json")): r = json.load(open(j)); open(j, "w").write(json.dumps(dict(r, rules=3)))   # made before the workers looked at this
        c = F.go("publish", "--replace", "--once", EVIL=f"def f(p):\n if str(p) == {F.lib + '/' + A!r}: raise {what}\nM.all_played = f"); s = F.state(A)
        check(f"{n} {i}", c == 0 and s[0] == want and not F.replaced(A) and F.tree()[A][0] == F.files[A] and F.replaced(B) and F.good_copy(A) == (want == "ready"), (c, s, F.staged(), F.err)); check(f"{n} {i}: no name", SECRET not in s[2] + F.err, s)

@case
def new_file_has_another_length(n):
    F = Farm("length", {A: "GOOD", B: "GOOD"}); F.go("work", "--once"); c = F.go("publish", "--replace", "--once", EVIL=f"def f(old, new):\n if old == {F.lib + '/' + A!r}:\n  assert new.startswith({F.st!r}); raise M.Failed('another length than the original')\nM.same_length = f"); s = F.state(A)
    check(n, c == 0 and s[0] == "failed" and "another length" in s[2] and F.tree()[A][0] == F.files[A] and F.replaced(B) and not F.videos(), (c, s, F.staged(), F.err))

@case
def rated_not_good(n):
    C = "c/third.mp4"; F = Farm("rated", {A: "GOOD", B: "GOOD", C: "GOOD"}); F.go("work", "--once"); q = lambda rel: "'" + hashlib.sha256(os.fsencode(rel)).hexdigest()[:16] + "'"
    rate = lambda rel, good: F.sql(f"INSERT INTO verdicts (id, token, good) SELECT id, token, {good} FROM files WHERE id = {q(rel)}"); rate(A, "true"); rate(A, "false"); rate(B, "false"); rate(B, "true"); F.sql(f"INSERT INTO verdicts (id, token, good) VALUES ({q(C)}, 'an older try', false)")
    check(n + ": dry run", F.go("publish") == 0 and "2 of 2" in F.out and "1 are held back" in F.out, F.out + F.err); one = [x for x in F.results() if x[:16] == q(A)[1:-1]]; check(n + ": also when it is on the list", F.go("publish", "--only", *one) == 3 and "1 are held back" in F.out and "not waiting" not in F.out, F.out)
    c = F.go("publish", "--replace", "--once"); check(n, c == 0 and F.state(A)[0] == "ready" and F.good_copy(A) and F.tree()[A][0] == F.files[A] and F.replaced(B) and F.replaced(C), (c, F.state(A), F.err)); rate(A, "true"); F.go("publish", "--replace", "--once"); check(n + ": until somebody thinks better of it", F.replaced(A), F.err)
    F = Farm("rated2", {A: "GOOD", B: "GOOD"}); F.go("work", "--once"); c = F.go("publish", "--replace", "--once", EVIL=f"def f(old, new):\n if old == {F.lib + '/' + A!r}: fleet.DB()(lambda c: c.execute(\"INSERT INTO verdicts (id, token, good) SELECT id, token, false FROM files WHERE state = 'publishing'\"))\nM.same_length = f")
    check(n + ": while it is being looked at", c == 0 and F.state(A)[0] == "ready" and F.good_copy(A) and F.tree()[A][0] == F.files[A] and F.replaced(B) and not any(x.endswith(".swap") for x in F.staged()), (c, F.state(A), F.staged(), F.err))

@case
def finished_a_short_time_ago(n):
    F = Farm("fresh", {A: "GOOD", B: "GOOD"}); F.go("work", "--once"); F.sql("UPDATE runs SET ended = now() - interval '47 hours'"); c = F.go("publish", "--replace", "--once", "--wait", "2"); check(n + ": waits", c == 0 and F.tree()[A][0] == F.files[A] and F.tree()[B][0] == F.files[B] and len(F.videos()) == 2 and F.go("publish", "--wait", "2") == 0 and "2 are held back" in F.out, F.out + F.err)
    F.sql(f"UPDATE runs SET ended = now() - interval '49 hours' WHERE id = '{hashlib.sha256(os.fsencode(A)).hexdigest()[:16]}'"); F.go("publish", "--replace", "--once", "--wait", "2"); check(n + ": then replaced", F.replaced(A) and F.state(B)[0] == "ready" and F.tree()[B][0] == F.files[B], F.err)
    check(n + ": no nonsense", all(F.go("publish", "--wait", x) == 2 for x in ("-2", "nan", "inf", "x")), F.err)

@case
def only_the_rights_changed(n):
    F = Farm("rights", {A: "GOOD"}); F.go("work", "--once"); os.chmod(f"{F.lib}/{A}", 0o640); F.go("publish", "--replace", "--once"); check(n, F.replaced(A) and os.stat(f"{F.lib}/{A}").st_mode & 0o777 == 0o640, F.err)

@case
def staged_copy_damaged_or_missing(n):
    for k in ("cut", "gone", "flip"):
        F = Farm("staged" + k, {B: "GOOD"}); F.go("work", "--once"); p = f"{F.st}/files/{F.videos()[0]}"
        if k == "gone": os.unlink(p)
        else:
            with open(p, "r+b") as f: f.truncate(1000) if k == "cut" else (f.seek(500), f.write(b"xxxx"))
        F.go("publish", "--replace", "--once"); check(f"{n} {k}: original stays", F.tree()[B][0] == F.files[B] and F.state(B)[0] == "queued", F.err); F.go("work", "--once"); F.go("publish", "--replace", "--once"); check(f"{n} {k}: then replaced", F.replaced(B), F.err)

@case
def new_file_damaged_after_the_swap(n):
    F = Farm("damaged", {A: "GOOD", B: "GOOD"}); F.go("work", "--once"); F.go("publish", "--replace", "--once", AV1_REENCODE_CRASH_AT="fleet-swapped"); hit = [r for r in (A, B) if F.replaced(r)]; check(n + ": one swapped", len(hit) == 1); p = f"{F.lib}/{M.final_name(hit[0], 'mp4')}"; os.truncate(p, 500)
    c = F.go("publish", "--replace", "--once"); check(n + ": stops", c == 4 and F.state(hit[0])[0] == "attention", (c, F.err)); good = new_of(F.files[hit[0]]); check(n + ": good copy is kept", any(open(f"{F.st}/files/{x}", "rb").read() == good for x in F.videos())); c = F.go("publish", "--replace", "--once"); check(n + ": and stays stopped", c == 4 and F.good_copy(hit[0]), F.err)

@case
def library_not_mounted(n):
    F = Farm("mount", {A: "GOOD", B: "GOOD"}); F.go("work", "--limit", "1"); os.rename(F.lib, F.lib + "2"); os.makedirs(F.lib)
    a, b, c = F.go("publish", "--replace", "--once"), F.go("work", "--once"), F.go("scan"); check(n, a and b and c and len(F.videos()) == 1 and sorted(s for s, in F.sql("SELECT state FROM files")) == ["queued", "ready"], (a, b, c, F.err)); os.rmdir(F.lib); os.rename(F.lib + "2", F.lib); F.go("work", "--once"); F.go("publish", "--replace", "--once"); check(n + ": goes on afterwards", F.replaced(A) and F.replaced(B), F.err)

@case
def new_name_is_taken(n):
    F = Farm("taken", {B: "GOOD"}); F.go("work", "--once"); t = f"{F.lib}/{B[:-3]}mp4"; open(t, "wb").write(b"theirs"); F.go("publish", "--replace", "--once"); check(n, open(t, "rb").read() == b"theirs" and F.tree()[B][0] == F.files[B] and F.state(B)[0] == "skipped" and not F.staged(), F.err)

@case
def person_deleted_the_original(n):
    F = Farm("deleted", {B: "GOOD", A: "GOOD"}); F.go("work", "--once"); os.unlink(f"{F.lib}/{B}"); shutil.rmtree(f"{F.lib}/a"); F.go("publish", "--replace", "--once"); check(n, not F.tree() and F.state(A)[0] == F.state(B)[0] == "skipped" and not F.staged(), (F.err, F.tree().keys()))

@case
def folder_deleted_and_old_database(n):
    F = Farm("gone", {A: "GOOD", B: "GOOD"}); F.go("work", "--once"); F.sql("UPDATE files SET state = 'queued', token = NULL, result = NULL, tries = 0"); shutil.rmtree(f"{F.lib}/a"); c = F.go("publish", "--replace", "--once"); d = F.go("publish", "--replace", "--once"); check(n, c == d == 0 and F.replaced(B) and not F.staged(), (c, d, F.err, F.staged()))

@case
def worker_was_frozen_too_long(n):
    F = Farm("frozen", {A: "GOOD"}); w = F.start("work", "--once", SLOW="4")
    end = time.time() + 30
    while F.state(A)[0] != "working" and time.time() < end: time.sleep(.1)
    os.killpg(w.pid, signal.SIGSTOP); time.sleep(3.5); v = F.start("work", "--limit", "1")
    v.wait(60); os.killpg(w.pid, signal.SIGCONT); c = w.wait(60); check(n + ": only one result", F.state(A)[0] == "ready" and F.sql("SELECT count(*) FROM history WHERE state = 'ready'") == [["1"]], (c, F.staged())); F.go("publish", "--replace", "--once"); check(n + ": replaced", F.replaced(A) and not F.staged(), F.err)

@case
def what_a_dead_worker_leaves(n):
    """Killed because the memory was full, or stopped: the statistics still know what it was doing with what kind of video."""
    for i, (sig, outcome) in enumerate(((signal.SIGKILL, "lost"), (signal.SIGTERM, "stopped"))):
        F = Farm(f"dead{i}", {A: "GOOD"}); p = F.start("work", "--once", SLOW="30"); live = None; end = time.time() + 15
        while not live and time.time() < end: live = F.sql("SELECT facts->>'codec', facts->>'old_bytes' FROM runs WHERE step = 'encode'"); time.sleep(.1)
        check(f"{n}: facts while it runs {i}", live == [["h264", str(len(F.files[A]))]], live); check(f"{n}: version of the worker {i}", F.sql("SELECT info->>'version' FROM programs") == [[M.VERSION]], F.sql("SELECT * FROM programs"))
        (os.killpg if sig == signal.SIGKILL else os.kill)(p.pid, sig); p.wait(10); time.sleep(3.5); F.sql("UPDATE files SET not_before = now()"); F.go("work", "--once")
        q = F.sql("SELECT outcome, facts->>'codec', facts->>'last', facts->>'share', facts->>'detail' FROM runs ORDER BY started"); check(f"{n} {i}", q == [[outcome, "h264", "encode", "0.4", "crf 30"], ["ready", "h264", "", "", ""]], q)
    F = Farm("dead3", {A: "GOOD"}); p = F.start("work", "--once", EVIL="fleet.save = lambda *a: time.sleep(60)"); end = time.time() + 15   # after the last step, before the note is there
    while time.time() < end and F.sql("SELECT 1 FROM runs WHERE step IS NULL AND facts->>'last' = 'encode'") != [["1"]]: time.sleep(.1)
    os.killpg(p.pid, signal.SIGKILL); p.wait(10); time.sleep(3.5); F.go("work", "--once"); q = F.sql("SELECT outcome, facts->>'last' FROM runs ORDER BY started LIMIT 1"); check(n + ": between two steps", q == [["lost", "encode"]], q)
    F = Farm("dead2", {A: "BOOM"}); F.go("work", "--once"); q = F.sql("SELECT outcome, facts->>'last' FROM runs"); check(n + ": trouble with the machine", q == [["retry", "encode"]], q)

@case
def worker_was_stopped(n):
    F = Farm("stopped", {A: "GOOD"}); w = F.start("work", "--once", SLOW="30")
    end = time.time() + 30
    while F.state(A)[0] != "working" and time.time() < end: time.sleep(.1)
    w.send_signal(signal.SIGTERM); c = w.wait(20); check(n, c == 0 and F.state(A)[:2] == ["queued", "0"], (c, F.state(A)))

@case
def broken_machine(n):
    F = Farm("broken", {A: "BOOM", B: "GOOD"}); codes = []
    for _ in range(60):
        codes.append(F.go("work", "--once")); check(n + ": no names", "Geheim" not in F.err, F.err)
        if F.state(A)[0] == "error": break
        time.sleep(1)
    check(n, F.state(A)[0] == "error" and codes.count(1) == 3 and F.state(B)[0] == "ready", (codes, F.sql("SELECT * FROM files")))

@case
def publisher_limits(n):
    F = Farm("limits", {f"a/{i}.mp4": "GOOD" for i in range(5)}); F.go("work", "--once", "--max-staged", "0.00006"); check(n + ": workers wait for the publisher", len(F.videos()) == 2, F.staged()); p = F.start("publish", "--replace"); time.sleep(3); check(n + ": only one publisher", F.go("publish", "--replace", "--once") == 5, F.err); os.killpg(p.pid, signal.SIGKILL); p.wait()

@case
def new_file_changed_during_the_last_look(n):
    for i, (r, do) in enumerate(((A, "os.truncate(p, 500)"), (B, "os.truncate(p, 500)"), (A, "os.rename(p, p + 'x'); open(p, 'wb').write(b'other')"))):
        F = Farm(f"during{i}", {r: "GOOD"}); F.go("work", "--once"); sha = hashlib.sha256(new_of(F.files[r])).hexdigest()
        evil = f"real = swap.sha256\ndef h(p, **k):\n x = real(p, **k)\n if x == {sha!r} and p.startswith({F.lib!r}) and '.av1-reencode' not in p: {do}\n return x\nswap.sha256 = h"
        c = F.go("publish", "--replace", "--once", EVIL=evil); check(f"{n} {i}", c == 4 and F.state(r)[0] == "attention" and F.good_copy(r), (c, F.state(r), F.staged(), F.err))

@case
def publisher_lost_its_connection(n):
    for i, r in enumerate((A, B)):
        F = Farm(f"conn{i}", {r: "GOOD"}); F.go("work", "--once"); w = F.d + "/wait"
        a = F.start("publish", "--replace", "--once", EVIL=WAIT + f"real = fleet.Publisher.look\ndef look(s, f):\n x = real(s, f); wait({w!r}); return x\nfleet.Publisher.look = look")
        until(w); F.sql("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE application_name <> 'psql' AND datname = current_database()"); c = F.go("publish", "--replace", "--once"); check(f"{n} {i}: no second publisher while the first is alive", c == 5, (c, F.err)); open(w + ".go", "w").close(); a.wait(30)
        F.go("publish", "--replace", "--once"); check(f"{n} {i}: settled afterwards", F.replaced(r) and F.state(r)[0] == "done" and not F.staged(), (F.state(r), F.err))
        # the same, but the lock in the file system got lost as well, and the new file is damaged before the second one looks
        F = Farm(f"conn{i}b", {r: "GOOD"}); F.go("work", "--once"); w = F.d + "/wait"; v = F.d + "/wait2"
        a = F.start("publish", "--replace", "--once", AV1_REENCODE_CRASH_AT="fleet-swapped", EVIL=WAIT + f"real = fleet.Publisher.look\ndef look(s, f):\n x = real(s, f); wait({w!r}); return x\nfleet.Publisher.look = look"); until(w)
        F.sql("SELECT pg_advisory_unlock_all()"); evil = WAIT + f"import fcntl\nfcntl.flock = lambda *a: None\nfleet.LOCK += 7\nreal = swap.sha256\ndef h(p, **k):\n if p == {F.lib + '/' + r!r}: wait({v!r})\n return real(p, **k)\nswap.sha256 = h"
        b = F.start("publish", "--replace", "--once", EVIL=evil); until(v); open(w + ".go", "w").close(); a.wait(30); new = f"{F.lib}/{M.final_name(r, 'mp4')}"; hit = open(new, "rb").read() == new_of(F.files[r]); os.truncate(new, 500); open(v + ".go", "w").close(); c = b.wait(30)
        check(f"{n} {i}: good copy survives two publishers", hit and c == 4 and F.good_copy(r) and F.state(r)[0] == "attention", (hit, c, F.state(r), F.staged()))

@case
def database_from_yesterday(n):
    def one(z):
        i, (r, sql, harm) = z
        F = Farm(f"old{i}", {r: "GOOD"}); F.go("work", "--once"); F.go("publish", "--replace", "--once", AV1_REENCODE_CRASH_AT="fleet-swapped"); new = f"{F.lib}/{M.final_name(r, 'mp4')}"; m = f"{n} {r[-3:]} {sql[:44]}"
        if harm: os.truncate(new, 500)
        F.sql(sql); c0 = F.go("publish", "--replace", "--once"); kept = F.good_copy(r) or not harm; F.go("scan"); c = F.go("publish", "--replace", "--once"); F.go("work", "--once"); F.go("publish", "--replace", "--once")
        if harm: check(m + ": good copy kept", kept and c == 4 and F.good_copy(r), (c0, c, F.staged(), F.err))
        else: check(m + ": settled", F.replaced(r) and not F.staged(), (c0, c, F.staged(), F.err, F.sql("SELECT * FROM files")))
    with ThreadPoolExecutor(4) as ex: list(ex.map(one, enumerate((r, q, h) for r in (A, B) for q in ("UPDATE files SET state = 'ready'", "UPDATE files SET state = 'queued', token = NULL, result = NULL, tries = 0", "TRUNCATE files", "TRUNCATE files, farm, runs, published") for h in (True, False))))
    F = Farm("oldwork", {A: "GOOD", B: "GOOD"}); F.go("work", "--once"); F.sql("TRUNCATE files, farm, runs, published"); F.go("publish", "--replace", "--once"); check(n + ": finished work is kept", len([x for x in F.staged() if not x.endswith((".json", ".swap"))]) == 2, F.staged()); F.go("scan"); F.go("publish", "--replace", "--once"); F.go("publish", "--replace", "--once"); check(n + ": and used", F.replaced(A) and F.replaced(B) and F.sql("SELECT count(*) FROM history WHERE state = 'working'") == [["2"]], (F.err, F.staged()))

@case
def folder_leads_outside(n):
    for i, (rel, top) in enumerate(((A, "a"), ("top/" + A, "top"))):
        F = Farm(f"outside{i}", {rel: "GOOD"}); F.go("work", "--once"); os.rename(f"{F.lib}/{top}", F.d + "/else"); os.symlink(F.d + "/else", f"{F.lib}/{top}"); F.go("publish", "--replace", "--once"); p = F.d + "/else" + rel[len(top):]
        check(f"{n} {i}", open(p, "rb").read() == F.files[rel] and len(os.listdir(os.path.dirname(p))) == 1 and F.state(rel)[0] == "skipped", (F.err, F.state(rel)))

@case
def folder_renamed_in_the_middle_and_old_database(n):
    for i, r in enumerate((A, B)):
        F = Farm(f"moved{i}", {r: "GOOD", "z/2.mp4": "SKIP"}); F.go("work", "--once"); F.go("publish", "--replace", "--once", AV1_REENCODE_CRASH_AT="unlinked"); d = f"{F.lib}/{r[0]}"; os.rename(d, F.d + "/away"); F.sql("UPDATE files SET state = 'queued', token = NULL, result = NULL, tries = 0 WHERE state = 'publishing'")
        F.go("publish", "--replace", "--once"); check(f"{n} {i}: good copy kept", F.good_copy(r), (F.staged(), F.err)); os.rename(F.d + "/away", d); F.go("publish", "--replace", "--once"); check(f"{n} {i}: finished when it is back", F.replaced(r) and not F.staged(), (F.staged(), F.err))

@case
def another_library(n):
    F = Farm("other", {A: "GOOD"}); F.go("work", "--once"); F.go("publish", "--replace", "--once", AV1_REENCODE_CRASH_AT="taken"); before = F.tree(); os.makedirs(F.d + "/lib2/x"); lib, F.lib = F.lib, F.d + "/lib2"
    a, b, c = F.go("publish", "--replace", "--once"), F.go("work", "--once"), F.go("scan"); F.lib = lib; check(n + ": refused", a and b and c and F.tree() == before, (a, b, c, F.err)); G = Farm("other2", {A: "GOOD"}); e = G.env; G.env = lambda x: {**e(x), "PGDATABASE": "other"}; check(n + ": queue of somebody else", G.go("work", "--once") and G.go("publish", "--replace", "--once") and G.go("scan"), G.err)
    F.go("publish", "--replace", "--once"); check(n + ": goes on with the right one", F.replaced(A), F.err)

@case
def folder_date_not_allowed(n):
    evil = "real = os.utime\ndef u(p, *a, **k):\n if os.path.isdir(p): raise PermissionError(1, 'no', p)\n return real(p, *a, **k)\nos.utime = u"
    for i, r in enumerate((A, B)): F = Farm(f"date{i}", {r: "GOOD"}); F.go("work", "--once"); F.go("publish", "--replace", "--once", EVIL=evil); check(f"{n} {i}", F.tree()[r] == (F.files[r], T0) and len(F.tree()) == 1 and "Geheim" not in F.err, F.err)

@case
def storage_error(n):
    for i, (r, once) in enumerate(((A, True), (B, True), (A, False))):
        F = Farm(f"eio{i}", {r: "GOOD", "z/2.mp4": "GOOD"}); F.go("work", "--once"); F.sql("UPDATE files SET changed = now() - interval '1 day' WHERE id <> '" + hashlib.sha256(b"z/2.mp4").hexdigest()[:16] + "'")
        evil = f"real = swap._sync_dir; hit = []\ndef s(d):\n if d.startswith({F.lib!r}) and any(x.endswith('.old') for x in os.listdir(d)) and not ({once} and hit): hit.append(1); raise OSError(5, 'I/O error', d)\n return real(d)\nswap._sync_dir = s\nstep = swap._step\ndef st(n):\n step(n)\n if n == 'taken': swap._confirm({F.lib + '/' + os.path.dirname(r)!r})\nswap._step = st"
        c = F.go("publish", "--replace", "--once", EVIL=evil); t = [b for b, _ in F.tree().values()]; check(f"{n} {i}: stops at once, original still there", c == 4 and F.files[r] in t and F.files["z/2.mp4"] in t, (c, F.err)); c = F.go("publish", "--replace", "--once"); check(f"{n} {i}: stays stopped", c == 4 and F.files[r] in [b for b, _ in F.tree().values()], (c, F.err)); F.go("resume"); c = F.go("publish", "--replace", "--once"); check(f"{n} {i}: goes on when told to", c == 0 and F.replaced(r) and F.replaced("z/2.mp4") and not F.staged(), (c, F.err))

@case
def dry_run(n):
    F = Farm("dry", {A: "GOOD", B: "GOOD"}); F.go("work", "--once"); i, j = F.results(); F.go("publish", "--replace", "--once", AV1_REENCODE_CRASH_AT="ready"); c = F.go("publish"); check(n + ": counts an interrupted swap", c == 0 and "1 interrupted" in F.out, (c, F.out))
    F = Farm("dry2", {A: "GOOD", B: "GOOD"}); F.go("work", "--once"); i, j = F.results(); os.unlink(f"{F.st}/files/{i}"); c = F.go("publish"); check(n + ": one is not all right", c == 3 and "1 of 2" in F.out, (c, F.out)); c = F.go("publish", "--only", j); check(n + ": looks only at what the publisher would take", c == 0 and "1 of 1" in F.out, (c, F.out))
    c = F.go("publish", "--only", j, "0" * 16 + "-" + "0" * 16); check(n + ": an approved one is missing", c == 3 and "1 of 2" in F.out, (c, F.out)); open(F.st + "/STOP", "w").write("x"); c = F.go("publish", "--only", j); check(n + ": stopped", c == 3, (c, F.out)); os.unlink(F.st + "/STOP")
    F.sql(f"UPDATE files SET not_before = now() + interval '1 hour' WHERE id = '{j[:16]}'"); c = F.go("publish", "--only", j); check(n + ": has to wait", c == 3 and "0 of 1" in F.out, (c, F.out)); F.sql("UPDATE files SET not_before = now()"); open(f"{F.st}/files/{j}.swap", "w").close(); c = F.go("publish", "--only", j); check(n + ": an interrupted one is not looked at yet", c == 3 and "1 interrupted" in F.out and "0 of 1" in F.out, (c, F.out))

@case
def only_what_was_approved(n):
    F = Farm("only", {f"a/{i}.mp4": "GOOD" for i in range(6)}); F.go("work", "--once"); R = F.results(); done = lambda: sorted(f"{i}-{t}" for i, t in F.sql("SELECT id, token FROM published"))
    for bad_ in ([], ["x"], [R[0][:16]]): check(f"{n}: {bad_} is not an approval", F.go("publish", "--replace", "--once", "--only", *bad_) == 2 and not done(), F.err)
    F.go("publish", "--replace", "--once", "--only", R[0][:17] + R[1][17:]); check(n + ": another try of the same video", not done(), done())
    for k in range(3):   # like a pod that is started again and again
        p = F.start("publish", "--replace", "--only", R[1], R[4]); end = time.time() + 20
        while len(done()) < 2 and time.time() < end: time.sleep(.1)
        time.sleep(1.5); check(f"{n}: start {k}, waits for more", p.poll() is None and done() == sorted((R[1], R[4])), done()); os.killpg(p.pid, signal.SIGKILL); p.wait()
    check(n + ": the others are still there", len(F.sql("SELECT 1 FROM files WHERE state = 'ready'")) == 4 and len(F.videos()) == 4, F.staged())
    F.go("publish", "--replace", "--once", "--only", R[0], AV1_REENCODE_CRASH_AT="fleet-marked"); c = F.go("publish", "--replace", "--once", "--only", R[2]); check(n + ": an interrupted one is taken back, not started", c == 0 and done() == sorted((R[1], R[4], R[2])) and not [x for x in F.staged() if x.endswith(".swap")], (c, done(), F.staged(), F.err))

@case
def every_spelling_of_the_ending(n):
    N = ["a/1.m4v", "a/2.M4V", "a/3.MP4", "a/4.MKV", "a/5.mkv", "a/6.AVI"]; F = Farm("ending", dict.fromkeys(N, "GOOD")); F.go("work", "--once"); T = [json.load(open(f"{F.st}/files/{x}"))["target"] for x in F.staged() if x.endswith(".json")]; check(n + ": the note names the container", sorted(T) == ["mkv"] * 2 + ["mp4"] * 4, T)
    F.go("publish", "--replace", "--once"); t = F.tree(); want = {x.replace(".AVI", ".mp4"): (new_of(b), T0) for x, b in F.files.items()}; check(n, t == want and not F.staged(), (sorted(t), F.sql("SELECT state, reason FROM files"), F.err))
    F = Farm("ending2", dict.fromkeys(N[:4], "GOOD")); F.go("work", "--once")
    for x in N[:4]:   # up to 0.8.0 it was the ending of the file
        i = fleet.short(x); f = next(f"{F.st}/files/{y}" for y in F.staged() if y.startswith(i) and y.endswith(".json")); r = json.load(open(f)); r["target"] = x.split(".")[1]; open(f, "w").write(json.dumps(r))
    c = F.go("publish"); check(n + ": older notes, dry run", c == 0 and "4 of 4" in F.out, (c, F.out)); F.go("publish", "--replace", "--once"); check(n + ": older notes", F.tree() == {x: (new_of(b), T0) for x, b in F.files.items()}, (F.sql("SELECT state, reason FROM files"), F.err))

@case
def result_always_gets_lost(n):
    F = Farm("lost", {A: "GOOD"})
    for i in range(6):
        F.go("work", "--once")
        for x in F.staged(): os.unlink(f"{F.st}/files/{x}")
        F.go("publish", "--replace", "--once")
    check(n, F.state(A)[:2] == ["error", "3"], F.state(A))

@case
def strange_file_in_place_of_the_original(n):
    F = Farm("link", {A: "GOOD", B: "GOOD"}); F.go("work", "--once"); p = f"{F.lib}/{A}"; os.unlink(p); os.symlink("/nowhere/" + SECRET, p); c = F.go("publish", "--replace", "--once"); check(n, c == 0 and os.path.islink(p) and F.replaced_only(B) and "Geheim" not in F.err, (c, F.err))
    F = Farm("crash", {A: "GOOD"}); F.go("work", "--once"); F.go("publish", "--replace", "--once", EVIL=f"def no(*a): raise RuntimeError('trouble with ' + {F.lib!r} + '/' + {A!r})\nfleet.Publisher.look = no"); check(n + ": no names from a crash either", "Geheim" not in F.err and "trouble with" in F.err, F.err)

@case
def result_below_the_rules(n):
    F = Farm("weak", {A: "WEAK"}); F.go("work", "--once"); F.go("publish", "--replace", "--once"); check(n, F.tree()[A][0] == F.files[A] and F.state(A)[0] == "failed", (F.state(A), F.err))

@case
def somebody_accepts_a_file(n):
    F = Farm("accept", {A: "GOOD", B: "GOOD"}); F.go("work", "--once"); F.go("publish", "--replace", "--once", AV1_REENCODE_CRASH_AT="fleet-swapped"); hit = [r for r in (A, B) if F.replaced(r)][0]; p = f"{F.lib}/{M.final_name(hit, 'mp4')}"; open(p, "wb").write(b"mine"); F.go("publish", "--replace", "--once"); F.go("resume"); c = F.go("publish", "--replace", "--once"); check(n + ": still not clear", c == 4 and F.good_copy(hit), F.err)
    i = next(f"{i}-{t}" for i, t in F.sql("SELECT id, token FROM files WHERE state = 'attention'")); check(n + ": it says which one", i in open(F.st + "/STOP").read(), F.err)
    F.go("resume"); c = F.go("resume", "--discard", i); check(n + ": only while the publisher has stopped", c == 2 and F.good_copy(hit), (c, F.err)); F.go("publish", "--replace", "--once")
    for x in (i[:16], i[:17] + "0" * 16, "0" * 16 + i[16:]): c = F.go("resume", "--discard", x); check(f"{n}: {x} is unknown", c == 2 and os.path.exists(F.st + "/STOP") and F.good_copy(hit), (c, F.err))
    os.rename(p, F.d + "/away"); c = F.go("resume", "--discard", i); check(n + ": the staged copy may be the last one", c == 2 and os.path.exists(F.st + "/STOP") and F.good_copy(hit), (c, F.err)); open(p, "w").close(); c = F.go("resume", "--discard", i); check(n + ": an empty file is no copy", c == 2 and F.good_copy(hit), (c, F.err)); os.rename(F.d + "/away", p)
    c = F.go("resume", "--discard", i); check(n + ": resumed", c == 0 and not os.path.exists(F.st + "/STOP"), (c, F.err)); c = F.go("publish", "--replace", "--once"); check(n, c == 0 and open(p, "rb").read() == b"mine" and not F.staged() and sorted(s for s, in F.sql("SELECT state FROM files")) == ["done", "skipped"], (c, F.err, F.staged()))

@case
def person_puts_the_staged_copy_back(n):
    F = Farm("back", {A: "GOOD"}); F.go("work", "--once"); F.go("publish", "--replace", "--once", AV1_REENCODE_CRASH_AT="fleet-swapped"); p = f"{F.lib}/{A}"; os.unlink(p); c = F.go("publish", "--replace", "--once"); check(n + ": stops", c == 4 and F.good_copy(A), (c, F.err))
    shutil.copy(f"{F.st}/files/{F.videos()[0]}", p); os.utime(p, ns=(T0, T0)); F.go("resume"); c = F.go("publish", "--replace", "--once"); check(n, c == 0 and F.replaced(A) and F.state(A)[0] == "done" and not F.staged(), (c, F.err, F.staged()))

@case
def discard_without_a_note(n):
    gone = "old = swap.sha256\ndef sha256(p, **k):\n    h = old(p, **k)\n    if p.startswith(os.environ['LIB']): os.unlink(p)\n    return h\nswap.sha256 = sha256"
    waits = "old = fleet.in_library\ndef has(*a):\n    x = old(*a)\n    os.unlink(x[0])\n    return x\nfleet.in_library = has"
    for i, (put, want) in enumerate((("other", 2), ("same", 0), ("deleted meanwhile", 2), ("deleted while the database is busy", 2))):   # beside a .wmv that was replaced there may be an .mkv that has nothing to do with it
        F = Farm(f"nonote{i}", {B: "GOOD"}); F.go("work", "--once"); F.go("publish", "--replace", "--once", AV1_REENCODE_CRASH_AT="fleet-swapped"); r = F.sql("SELECT id || '-' || token FROM files")[0][0]; new = f"{F.lib}/{B[:-3]}"; open(f"{F.st}/files/{r}.json", "w").write("{"); c = F.go("publish", "--replace", "--once")
        if put == "other": os.unlink(new + "mp4"); open(new + "mkv", "wb").write(b"another video")
        was = F.sql("SELECT state, token FROM files"); d = F.go("resume", "--discard", r, LIB=F.lib, **({"EVIL": waits if "busy" in put else gone} if put.startswith("deleted") else {})); check(f"{n}: {put}", c == 4 and d == want and (F.sql("SELECT state, token FROM files") == was) == bool(want) and F.good_copy(B) == bool(want) and os.path.exists(F.st + "/STOP") == bool(want), (c, d, F.err))

@case
def resume_is_careful(n):
    F = Farm("careful", {A: "GOOD"}); F.go("work", "--once"); F.go("publish", "--replace", "--once", AV1_REENCODE_CRASH_AT="fleet-marked"); r = F.sql("SELECT id || '-' || token FROM files")[0][0]; open(F.st + "/STOP", "w").write("x")
    with open(F.st + "/publisher.lock", "a") as f: fcntl.flock(f, fcntl.LOCK_EX); c, d = F.go("resume"), F.go("resume", "--discard", r)
    check(n + ": not while a publisher runs", c == d == 5 and os.path.exists(F.st + "/STOP") and F.good_copy(A), (c, d, F.err)); F.sql(f"UPDATE files SET state = 'ready', token = '{'0' * 16}'"); c = F.go("resume", "--discard", r); check(n + ": another try of the same video stays", c == 0 and not F.staged() and F.sql("SELECT state, token FROM files") == [["ready", "0" * 16]], (c, F.err, F.sql("SELECT state, token FROM files")))

AWAY = "import errno\nk = []; job.PAUSE = .05\ndef away(p, code):\n k.append(1); raise OSError(code, 'x', p)\n"

@case
def finished_video_waits_for_the_storage(n):
    """The NAS is back after a restart, but its datasets are still locked: every call fails for a while. Hours of work must not be lost by that."""
    T = [("the copy cannot begin", "real = open\ndef f(p, *a, **z):\n if str(p).endswith('.part') and len(k) < 5: away(p, {e})\n return real(p, *a, **z)\njob.open = f"),
         ("the copy began, the answer was lost", "real = open\ndef f(p, *a, **z):\n x = real(p, *a, **z)\n if str(p).endswith('.part') and not k: x.close(); away(p, {e})\n return x\njob.open = f"),
         ("it breaks off and leaves a part", "real = shutil.copyfileobj; un = os.unlink\ndef f(a, b, *q):\n if len(k) < 3: b.write(b'half'); away('p', {e})\n return real(a, b, *q)\ndef u(p, *q, **z):\n if str(p).endswith('.part') and len(k) < 3: away(p, {e})\n return un(p, *q, **z)\nshutil.copyfileobj = f; os.unlink = u"),
         ("reading it back", "real = swap.sha256\ndef f(p, *a, **z):\n if str(p).endswith('.part') and len(k) < 5: away(p, {e})\n return real(p, *a, **z)\nswap.sha256 = f"),
         ("the name was given, the answer was lost", "real = os.link\ndef f(a, b, *q, **z):\n real(a, b, *q, **z)\n if len(k) < 1: away(b, {e})\nos.link = f"),
         ("the folder is not confirmed", "real = swap._sync_dir\ndef f(d):\n if len(k) < 5: away(d, {e})\n return real(d)\nswap._sync_dir = f"),
         ("the note", "real = os.rename\ndef f(a, b, *q, **z):\n if str(b).endswith('.json') and len(k) < 5: away(b, {e})\n return real(a, b, *q, **z)\nos.rename = f"),
         ("the note is there, the answer was lost", "real = os.rename\ndef f(a, b, *q, **z):\n real(a, b, *q, **z)\n if str(b).endswith('.json') and not k: away(b, {e})\nos.rename = f")]
    for i, (what, evil) in enumerate(T):
        for e in ("ESTALE", "EIO"):
            F = Farm(f"away{i}{e.lower()}", {A: "GOOD"}); c = F.go("work", "--once", EVIL="import shutil\n" + AWAY + evil.replace("{e}", "errno." + e)); t = F.staged()
            check(f"{n}: {what}, {e}", c == 0 and F.state(A)[:2] == ["ready", "1"] and F.good_copy(A) and len(t) == 2 and "Geheim" not in F.err and "waiting for the storage" in F.err, (c, F.state(A), t, F.err))
    for i, (what, evil) in enumerate((("link", "real = os.link\ndef f(a, b, *q, **z): real(a, b, *q, **z); raise OSError(errno.EEXIST, 'x', b)\nos.link = f"), ("rename", "real = os.rename\ndef f(a, b, *q, **z): real(a, b, *q, **z); raise OSError(errno.ENOENT, 'x', a)\nos.rename = f"))):
        F = Farm(f"replay{i}", {A: "GOOD"}); c = F.go("work", "--once", EVIL="import errno\n" + evil); check(f"{n}: a restarted server denies a {what} that worked", c == 0 and F.state(A)[:2] == ["ready", "1"] and F.good_copy(A) and len(F.staged()) == 2, (c, F.state(A), F.staged(), F.err))
    F = Farm("awaylease", {A: "GOOD"}); w = F.start("work", "--once", EVIL="import shutil\n" + AWAY + T[0][1].replace("{e}", "errno.ESTALE").replace("len(k) < 5", "len(k) < 200")); time.sleep(4.5)   # longer than the lease
    c = F.go("work", "--once"); check(n + ": nobody else gets it meanwhile", F.state(A)[0] == "working" and c == 0, F.state(A)); w.wait(60); check(n + ": then it is ready", F.state(A)[:2] == ["ready", "1"] and F.good_copy(A), F.state(A))
    F = Farm("awaystop", {A: "GOOD"}); w = F.start("work", "--once", EVIL="import shutil\n" + AWAY + T[0][1].replace("{e}", "errno.ESTALE").replace("len(k) < 5", "True")); time.sleep(2); os.kill(w.pid, signal.SIGTERM); w.wait(10); check(n + ": can be stopped while it waits", F.state(A)[:2] == ["queued", "0"], F.state(A))
    F = Farm("awayever", {A: "GOOD"}); c = F.go("work", "--once", EVIL="import shutil\n" + AWAY + "job.PATIENCE = 1\n" + T[0][1].replace("{e}", "errno.ESTALE").replace("len(k) < 5", "True")); check(n + ": not forever", c == 1 and F.state(A)[:2] == ["queued", "1"], (c, F.state(A)))
    F = Farm("awayright", {A: "GOOD"}); c = F.go("work", "--once", EVIL="import shutil\n" + AWAY + T[0][1].replace("{e}", "errno.EACCES").replace("len(k) < 5", "True")); check(n + ": missing rights are no reason to wait", c == 1 and F.state(A)[:2] == ["queued", "1"], (c, F.state(A)))

@case
def scans_take_turns_from_the_start(n):
    """Everything a scan reads or creates in the staging folder happens while it holds the lock, or it goes on with the names of yesterday."""
    F = Farm("turns", {A: "GOOD"}); w = F.d + "/w1"; a = F.start("scan", EVIL=WAIT + f"real = fleet.Folder.load\ndef f(s):\n x = real(s); wait({w!r}); return x\nfleet.Folder.load = f"); until(w)
    p = f"{F.lib}/{B}"; os.makedirs(os.path.dirname(p), exist_ok=True); b = b"GOOD" + random.randbytes(60_000); open(p, "wb").write(b); F.files[B] = b; c = F.go("scan"); open(w + ".go", "w").close(); a.wait(30); check(n + ": one at a time", c == 5 and a.returncode == 0, (c, a.returncode)); c = F.go("scan")
    ids = {x[0] for x in F.sql("SELECT id FROM files")}; names = {json.loads(l)[0] for l in open(F.st + "/names.jsonl")}; check(n + ": every file has its name", c == 0 and len(ids) == 2 and ids <= names, (c, ids, names))
    F = Farm("turnsnew", {A: "GOOD"}); shutil.rmtree(F.st); os.makedirs(F.st); F.sql("TRUNCATE files, history, runs, published, farm, scans, programs"); w = F.d + "/w1"
    a = F.start("scan", EVIL=WAIT + f"real = fleet.save\ndef f(p, *q):\n if p.endswith('farm.json'): wait({w!r})\n return real(p, *q)\nfleet.save = f"); until(w); c = F.go("scan"); open(w + ".go", "w").close(); a.wait(30)
    check(n + ": one farm", c == 5 and F.go("work", "--once") == 0 and F.state(A)[0] == "ready", (c, F.err))

@case
def copy_keeps_foreign_files(n):
    d = W + "/part"; os.makedirs(d); open(d + "/o", "wb").write(b"x"); open(d + "/k.part", "wb").write(b"theirs")
    job.store(d + "/o", d + "/k", swap.sha256(d + "/o")); check(n + ": a part", open(d + "/k", "rb").read() == b"x" and open(d + "/k.part", "rb").read() == b"theirs"); open(d + "/k", "wb").write(b"theirs")
    try: job.store(d + "/o", d + "/k", swap.sha256(d + "/o")); r = "stored"
    except FileExistsError: r = "refused"
    check(n + ": the name itself", r == "refused" and open(d + "/k", "rb").read() == b"theirs" and sorted(os.listdir(d)) == ["k", "k.part", "o"], (r, os.listdir(d)))

@case
def crash_at_every_step(n):
    S = "fleet-publishing fleet-marked fleet-swapped fleet-recorded fleet-ended journaled copying copied tried staged ready linked before-claim claimed taken placed sealed unlinked unstaged dated".split()
    def one(q):
        i, (s, r) = q; F = Farm(f"crash{i}", {r: "GOOD"}); c = 77
        if s in ("fleet-staged", "fleet-reported"):
            c = F.go("work", "--once", AV1_REENCODE_CRASH_AT=s); time.sleep(3.2)
            if F.state(r)[0] == "working": time.sleep(3)
        F.go("work", "--once"); d = F.go("publish", "--replace", "--once", AV1_REENCODE_CRASH_AT=s)
        t = F.tree(); ok = any(b in (F.files[r], new_of(F.files[r])) for b, _ in t.values()); check(f"{n} {s}: a good file is there", ok, t.keys())
        e = F.go("publish", "--replace", "--once"); check(f"{n} {s} {r[-3:]}", c == 77 and F.replaced(r) and F.state(r)[0] == "done" and not F.staged() and e == 0 and F.saved(), (c, d, e, F.sql("SELECT token, id, old_bytes, new_bytes FROM published"), F.sql("SELECT token, ended, outcome FROM runs"), F.state(r), F.staged(), F.err)); return d == 77
    with ThreadPoolExecutor(6) as ex: hit = list(ex.map(one, enumerate((s, r) for s in S + ["fleet-staged", "fleet-reported"] for r in (A, B))))
    check(n + ": the steps are really there", sum(hit) >= 2 * len(S) - 4, hit)


def chaos():
    kinds = ["GOOD"] * 8 + ["SKIP", "FAIL"]; F = Farm("chaos", {f"{i % 4}/{SECRET} {i}.{'mp4' if i % 2 else 'wmv'}": kinds[i % 10] for i in range(120)}); P = []; n = kills = restarts = loss = 0; end = time.time() + SEC; nextpg = time.time() + SEC / 3; STEPS = "fleet-publishing fleet-marked fleet-swapped fleet-taken-back fleet-recorded fleet-ended fleet-staged fleet-reported journaled copied staged linked claimed taken placed sealed unlinked unstaged".split()
    while time.time() < end:
        P = [p for p in P if p[1].poll() is None]
        while sum(k == "work" for k, _ in P) < 5: P.append(("work", F.start("work", **({"AV1_REENCODE_CRASH_AT": random.choice(STEPS)} if random.random() < .3 else {})))); n += 1
        while sum(k == "publish" for k, _ in P) < 2: P.append(("publish", F.start("publish", "--replace", **({"AV1_REENCODE_CRASH_AT": random.choice(STEPS)} if random.random() < .6 else {})))); n += 1
        time.sleep(random.uniform(.1, .7))
        if random.random() < .5: _, p = random.choice(P); s = random.choice((signal.SIGKILL, signal.SIGTERM)); kills += 1; (os.killpg if s == signal.SIGKILL else os.kill)(p.pid, s)
        if time.time() > nextpg: subprocess.run([PG + "pg_ctl", "-D", DATA + "/pg", "-m", "immediate", "-w", "-l", DATA + "/pg.log", "restart"], stdout=subprocess.DEVNULL); restarts += 1; nextpg += SEC / 3
        for rel in random.sample(list(F.files), 10):
            b = F.files[rel]; f = M.final_name(rel, "mp4"); d = f"{F.lib}/{os.path.dirname(rel)}"
            def there():
                for x in (rel, f, *(os.path.relpath(f"{d}/{h}", F.lib) for h in os.listdir(d) if h.startswith("."))):
                    try:
                        if open(f"{F.lib}/{x}", "rb").read() in (b, new_of(b)): return True
                    except FileNotFoundError: pass
            if not (there() or there() or there()): loss += 1
    for _, p in P:
        if p.poll() is None: os.killpg(p.pid, signal.SIGKILL)
        p.wait()
    time.sleep(3.5); stop = time.time() + 60
    while time.time() < stop:
        F.go("requeue", "error"); F.go("requeue", "failed", "interrupted"); F.sql("UPDATE files SET not_before = now()"); Q = [F.start("work", "--once") for _ in range(4)]; [q.wait() for q in Q]; c = F.go("publish", "--replace", "--once")
        left = F.sql("SELECT state, count(*) FROM files WHERE state NOT IN ('done', 'skipped', 'failed') GROUP BY 1")
        if not left: break
    t = F.tree(); wrong = []
    for rel, b in F.files.items():
        good = b[:4] == b"GOOD"; f = M.final_name(rel, "mp4") if good else rel; want = (new_of(b) if good else b, T0)
        if t.pop(f, None) != want: wrong.append((rel, F.state(rel)))
    check("chaos: every file as it should be", not wrong and not t and not loss, (len(wrong), wrong[:3], list(t)[:3], loss)); check("chaos: queue empty", not left and c == 0, (left, c, F.err)); check("chaos: staging empty", not F.staged(), F.staged()); check("chaos: every video counted once", F.saved(), F.sql("SELECT count(*), sum(old_bytes), count(DISTINCT id) FROM published")); check("chaos: folder dates", all(os.stat(f"{F.lib}/{k}").st_mtime_ns == D0 for k in range(4)))
    check("chaos: no names in the database", "Geheim" not in subprocess.run([PG + "pg_dump", F.name], capture_output=True, text=True).stdout); print(f"chaos: {n} processes, {kills} killed, {restarts} database restarts, {F.sql('SELECT count(*) FROM history')[0][0]} changes of state")


if __name__ == "__main__":
    shutil.rmtree(W, ignore_errors=True); os.makedirs(W); os.makedirs(DATA + "/sock"); random.seed(sys.argv[3] if len(sys.argv) > 3 else 1)
    subprocess.run([PG + "initdb", "-D", DATA + "/pg", "-U", "t", "-A", "trust", "-E", "UTF8", "--no-sync"], check=True, stdout=subprocess.DEVNULL)
    open(DATA + "/pg/postgresql.conf", "a").write(f"\nlisten_addresses=''\nunix_socket_directories='{DATA}/sock'\nmax_connections=200\nfsync=on\n"); subprocess.run([PG + "pg_ctl", "-D", DATA + "/pg", "-w", "-l", DATA + "/pg.log", "start"], check=True, stdout=subprocess.DEVNULL)
    try:
        def run(q):
            t = time.time()
            try: q[1](q[0])
            except Exception as e: check(f"{q[0]}: {type(e).__name__}", False, e)
            print(f"{time.time() - t:5.0f}s {q[0]}", flush=True)
        with ThreadPoolExecutor(6) as ex: list(ex.map(run, sorted(((k, v) for k, v in CASES.items() if re.search(ONLY, k)), key=lambda q: q[0] != "crash at every step")))
        if SEC and ONLY in ("", "chaos"): chaos()
    finally:
        subprocess.run([PG + "pg_ctl", "-D", DATA + "/pg", "-m", "immediate", "stop"], stdout=subprocess.DEVNULL); [os.chmod(d, 0o755) for d, _, _ in os.walk(W)]; shutil.rmtree(W); shutil.rmtree(DATA, ignore_errors=True)
    print("checks passed", checks - len(bad), "failed", len(bad)); sys.exit(bool(bad))
