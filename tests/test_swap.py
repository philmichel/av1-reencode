"""Crash the swap at every step, recover, and check that no data and no date is ever lost. Usage: test_swap.py <empty dir on the filesystem to test> [shard/shards]"""
import os, subprocess, sys, shutil, random
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import swap
K, N = map(int, (sys.argv[2] if len(sys.argv) > 2 else '0/1').split('/')); B = os.path.join(sys.argv[1], f'shard{K}'); case = 0; T0 = 1262304000_123456789; D0 = 1300000000_987654321; ok = bad = 0
CHILD = "import sys,json,os;sys.path.insert(0,%r);import swap;a=json.loads(sys.argv[1]);swap.%s"
root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
def check(name, cond, info=""):
    global ok, bad
    if cond: ok += 1
    else: bad += 1; print("FAIL", name, info)
def setup(ext):
    d = os.path.join(B, "lib"); j = os.path.join(B, "journal"); w = os.path.join(B, "work")
    for x in (d, j, w): shutil.rmtree(x, ignore_errors=True); os.makedirs(x, exist_ok=True); assert not os.listdir(x)   # a killed NFS server can make a folder and never say so
    o = os.path.join(d, "clip äö 'x'." + ext); n = os.path.join(w, "new.mp4")
    open(o, "wb").write(random.randbytes(9_000_000)); open(n, "wb").write(random.randbytes(3_000_000)); open(os.path.join(d, "neighbour.txt"), "w").write("keep")
    os.chmod(o, 0o640); os.utime(o, ns=(T0, T0)); os.utime(d, ns=(D0, D0))
    return d, j, o, n, os.path.splitext(o)[0] + ".mp4"
def child(call, args, crash=None):
    import json
    e = dict(os.environ); e.pop("AV1_REENCODE_CRASH_AT", None)
    if crash: e["AV1_REENCODE_CRASH_AT"] = crash
    return subprocess.run([sys.executable, "-c", CHILD % (root, call), json.dumps(args)], env=e, capture_output=True, text=True)
def state(name, d, o, f, so, sn, want):
    files = sorted(os.listdir(d)); has_o = os.path.exists(o) and swap.sha256(o) == so; has_n = os.path.exists(f) and swap.sha256(f) == sn
    check(name + " exactly one valid version", has_o != has_n, files); check(name + " nothing left over", len(files) == 2 and "neighbour.txt" in files, files)
    if want: check(name + " outcome", (want == "new") == has_n, files)
    p = f if has_n else o; s = os.stat(p); check(name + " file date", s.st_mtime_ns == T0, s.st_mtime_ns); check(name + " folder date", os.stat(d).st_mtime_ns == D0, os.stat(d).st_mtime_ns); check(name + " mode", s.st_mode & 0o777 == 0o640)
CALL = "replace(a['o'],a['n'],a['f'],a['e'],a['s'],swap.Journal(a['j']))"; REC = "recover(swap.Journal(a['j']))"
STEPS = "journaled copying copied tried staged ready linked before-claim claimed taken placed sealed unlinked unstaged dated".split()
for ext in ("mp4", "wmv"):
    for step in [None] + STEPS:
        if ext == "mp4" and step == "linked" or ext == "wmv" and step == "placed": continue
        for second in [None] + (["linked", "claimed", "taken", "placed", "sealed", "unlinked", "undo-claimed", "undo-staged", "unstaged", "dated"] if step else []):
            case += 1
            if case % N != K: continue
            d, j, o, n, f = setup(ext); so, sn = swap.sha256(o), swap.sha256(n); a = dict(o=o, n=n, f=f, e=swap.identity(o), s=sn, j=j); name = f"{ext} crash={step} again={second}"
            r = child(CALL, a, step); check(name + " exit", r.returncode == (77 if step else 0), r.stderr[-300:])
            alive = [p for p in {o, f} if os.path.exists(p) and swap.sha256(p) in (so, sn)]; check(name + " a valid version visible right after the crash", bool(alive) or (ext, step) == ("mp4", "taken") and {so, sn} <= {swap.sha256(os.path.join(d, x)) for x in os.listdir(d)})
            if second: child(REC, a, second)
            r = child(REC, a); check(name + " recover", r.returncode == 0, r.stderr[-300:]); state(name, d, o, f, so, sn, None if step else "new"); check(name + " journal closed", not swap.Journal(j).open_jobs())
def refuse(name, prep, ext="wmv"):
    if K: return
    d, j, o, n, f = setup(ext); e = swap.identity(o); so, sn = swap.sha256(o), swap.sha256(n); extra = prep(d, o, n, f) or {}
    before = {x: swap.sha256(os.path.join(d, x)) for x in os.listdir(d) if not os.path.islink(os.path.join(d, x))}
    try: swap.replace(o, n, f, e, extra.get("sha", sn), swap.Journal(j)); check(name + " refused", False)
    except swap.SwapError: check(name + " refused", True)
    after = {x: swap.sha256(os.path.join(d, x)) for x in os.listdir(d) if not os.path.islink(os.path.join(d, x))}; check(name + " nothing changed", before == after, (sorted(before), sorted(after)))
refuse("name taken", lambda d, o, n, f: open(f, "w").write("other") and None)
refuse("name taken by dangling link", lambda d, o, n, f: os.symlink("/nowhere", f))
refuse("original edited", lambda d, o, n, f: open(o, "ab").write(b"x") and None)
refuse("original edited, date faked", lambda d, o, n, f: (open(o, "r+b").write(b"zz"), os.utime(o, ns=(T0, T0))) and None, "mp4")
refuse("hard link", lambda d, o, n, f: os.link(o, os.path.join(d, "second name")), "mp4")
refuse("wrong hash", lambda d, o, n, f: dict(sha="0" * 64), "mp4")
refuse("empty output", lambda d, o, n, f: open(n, "w").close(), "mp4")
def meddle(name, step, act, want, ext="wmv", date=True):
    """a person does something in the folder at the worst moment. want = {file name: content} afterwards"""
    if K: return
    d, j, o, n, f = setup(ext); so, sn = swap.sha256(o), swap.sha256(n); J = swap.Journal(j); seen = []; real = swap._step
    def hook(s):
        if s == step and not seen: seen.append(1); act(d, o, f)
    swap._step = hook
    try: swap.replace(o, n, f, swap.identity(o), sn, J)
    except swap.SwapError: pass
    except swap.Unresolved as e: check(name + " left unresolved", False, e)
    finally: swap._step = real
    got = {(".2.mp4" if " (2)" in x else os.path.splitext(x)[1]) or x: {so: "original", sn: "new"}.get(swap.sha256(os.path.join(d, x)), "theirs") for x in os.listdir(d) if x != "neighbour.txt"}
    check(name, got == want, got); check(name + " happened", bool(seen)); check(name + " journal closed", not J.open_jobs())
    if date is not None: check(name + " folder date", (os.stat(d).st_mtime_ns == D0) == date)
def theirs(p):
    def g(d, o, f): q = {"o": o, "f": f}.get(p) or os.path.join(d, p); open(q + ".x", "wb").write(b"their own file"); os.rename(q + ".x", q)
    return g
def unanswered(ext, broken=False):
    """the server does what it was asked, crashes before it can say so, and answers the repeated request: exists already, or not there. For every such call in turn. broken = it reports an error instead"""
    if K: return
    n = 0; more = True
    while more:
        n += 1; d, j, o, new, f = setup(ext); so, sn = swap.sha256(o), swap.sha256(new); J = swap.Journal(j); e = swap.identity(o); count = [0]; what = []; real = {k: getattr(os, k) for k in ("link", "rename", "unlink")}
        def wrap(k):
            def g(*a, **q):
                r = real[k](*a, **q); count[0] += 1
                if count[0] == n: what.append(k + " " + os.path.basename(str(a[-1]))[-12:]); raise OSError(5 if broken else 17 if k == "link" else 2, "asked twice")
                return r
            return g
        for k in real: setattr(os, k, wrap(k))
        try: swap.replace(o, new, f, e, sn, J); err = ""
        except Exception as x: err = f"{type(x).__name__}: {x}"
        finally:
            for k in real: setattr(os, k, real[k])
        more = bool(what)
        if more: name = f"{ext} answer {n} {'is an error' if broken else 'lost'} ({what[0]})"; check(name + " went on", broken or not err, err); broken and swap.recover(J); state(name, d, o, f, so, sn, None if broken else "new"); check(name + " journal closed", not J.open_jobs())
    check(ext + " every answer was lost once", n > 8, n)
for ext in ("mp4", "wmv"): unanswered(ext); unanswered(ext, True)
gone = lambda d, o, f: os.unlink(o)
for s in ("copying", "staged", "ready"):
    meddle(f"original deleted at {s}", s, gone, {}, date=None); meddle(f"original replaced at {s}", s, theirs("o"), {".wmv": "theirs"}, date=None); meddle(f"new name taken at {s}", s, theirs("f"), {".wmv": "original", ".mp4": "theirs"}, date=None)
for s in ("copying", "staged"): meddle(f"mp4 replaced at {s}", s, theirs("o"), {".mp4": "theirs"}, "mp4", None); meddle(f"mp4 deleted at {s}", s, gone, {}, "mp4", None)
for s in ("linked", "before-claim"): meddle(f"original deleted at {s}", s, gone, {".mp4": "new"}, date=None)

for s in ("linked", "before-claim", "claimed"): meddle(f"new file deleted at {s}", s, lambda d, o, f: os.unlink(f), {".mp4": "new"}, date=None); meddle(f"new file replaced at {s}", s, theirs("f"), {".wmv": "original", ".mp4": "theirs"}, date=None)
meddle("new file deleted at unlinked", "unlinked", lambda d, o, f: os.unlink(f), {".mp4": "new"}, date=None); meddle("new file replaced at unlinked", "unlinked", theirs("f"), {".mp4": "theirs", ".2.mp4": "new"}, date=None); meddle("new file renamed at unlinked", "unlinked", lambda d, o, f: os.rename(f, d + "/nicer.mkv"), {".mkv": "new"}, date=None)
meddle("mp4 deleted at placed", "placed", gone, {".mp4": "new"}, "mp4", None); meddle("mp4 replaced at taken", "taken", theirs("o"), {".mp4": "theirs", ".2.mp4": "original"}, "mp4", None); meddle("new file replaced at sealed", "sealed", theirs("f"), {".mp4": "theirs", ".2.mp4": "new", ".wmv": "original"}, date=None); meddle("new file deleted at sealed", "sealed", lambda d, o, f: os.unlink(f), {".mp4": "new", ".wmv": "original"}, date=None); meddle("mp4 deleted at unlinked", "unlinked", gone, {".mp4": "new"}, "mp4", None); meddle("mp4 replaced at unlinked", "unlinked", theirs("o"), {".mp4": "theirs", ".2.mp4": "new"}, "mp4", None)
meddle("new file deleted at taken", "taken", lambda d, o, f: os.unlink(f), {".wmv": "original"}, date=None); meddle("new file replaced at taken", "taken", theirs("f"), {".wmv": "original", ".mp4": "theirs"}, date=None)
def edit(p, keep=True):
    def g(d, o, f):
        q = {"o": o, "f": f}[p]; h = open(q, "r+b"); h.write(b"MY EDIT"); h.close(); keep and os.utime(q, ns=(T0, T0))
    return g
for s in ("copying", "staged", "linked", "before-claim", "claimed"): meddle(f"original edited, date kept, at {s}", s, edit("o"), {".wmv": "theirs"}, date=None)
for s in ("copying", "staged", "before-claim", "claimed"): meddle(f"mp4 edited, date kept, at {s}", s, edit("o"), {".mp4": "theirs"}, "mp4", None)
meddle("mp4 replaced at claimed", "claimed", theirs("o"), {".mp4": "theirs"}, "mp4", None)
for ext in ("wmv", "mp4"): meddle(f"new file edited at unlinked {ext}", "unlinked", edit("f", False), {".mp4": "theirs"}, ext, None)
meddle("original replaced at linked", "linked", theirs("o"), {".wmv": "theirs", ".mp4": "new"}, date=None); meddle("original replaced at claimed", "claimed", theirs("o"), {".wmv": "theirs", ".mp4": "new"}, date=None); meddle("original replaced at taken", "taken", theirs("o"), {".wmv": "theirs", ".mp4": "new"}, date=None); meddle("original replaced at unlinked", "unlinked", theirs("o"), {".wmv": "theirs", ".mp4": "new"}, date=None)
meddle("other file added", "staged", theirs("extra.nfo"), {".mp4": "new", ".nfo": "theirs"}, date=False); meddle("nothing touched", "staged", lambda *a: None, {".mp4": "new"})
if not K:
    # two workers, one of them without its lock: only one decision can hold
    job = dict(id="x"); d, j, o, n, f = setup("wmv"); J = swap.Journal(j); J.write(job); check("claim removing", J.claim(job, "removing") and J.claim(job, "removing")); check("call it off", J.claim(job, "undoing") and not J.claim(job, "removing") and J.status(job) == "undoing"); J.close(job, "undone"); J.write(dict(id="z")); check("no way back", J.claim(dict(id="z"), "removing") and J.claim(dict(id="z"), "removed") and not J.claim(dict(id="z"), "undoing")); J.close(dict(id="z"), "done")
    J.write(dict(id="y")); check("undoing first", J.claim(dict(id="y"), "undoing") and not J.claim(dict(id="y"), "removing")); J.close(dict(id="y"), "undone"); check("closed stays closed", not J.claim(dict(id="y"), "removing") and J.status(dict(id="y")) == "undone" and not J.open_jobs())
    # one job that cannot be settled must not stop the others
    d, j, o, n, f = setup("wmv"); a = dict(o=o, n=n, f=f, e=swap.identity(o), s=swap.sha256(n), j=j); child(CALL, a, "linked"); J = swap.Journal(j); g = J.open_jobs()[0]
    J.write(dict(g, id="0gone", original="/nowhere/x.wmv", final="/nowhere/x.mp4")); open(j + "/1broken.json", "w").write("{"); r = swap.recover(J); check("no names in messages", "nowhere" not in str(r), r); check("bad jobs do not stop good ones", r.pop(g["id"]) == "done" and len(r) == 2 and all(v.startswith("unresolved") for v in r.values()), r)
    # somebody on this machine is still watching the original: NFS keeps it under a hidden name and changes the folder again on closing
    for ext in ("wmv", "mp4"):
        d, j, o, n, f = setup(ext); J = swap.Journal(j); h = open(o, "rb"); r = swap.replace(o, n, f, swap.identity(o), swap.sha256(n), J); check("open file " + ext, r["end"] in ("done", "pending") and h.read(1) != b"")
        h.close(); swap.recover(J); check("open file later " + ext, not J.open_jobs() and sorted(os.listdir(d)) == sorted(["neighbour.txt", os.path.basename(f)]) and os.stat(d).st_mtime_ns == D0, (os.listdir(d), r["end"], J.open_jobs()))
    def later(name, ext, step, act, want, where=lambda d: d):
        d, j, o, n, f = setup(ext); so, sn = swap.sha256(o), swap.sha256(n); a = dict(o=o, n=n, f=f, e=swap.identity(o), s=sn, j=j); child(CALL, a, step); act(d, o, f); J = swap.Journal(j); q = where(d); r = swap.recover(J)
        try: swap.ready(os.path.join(q, "neighbour.txt"), J); blocked = ""
        except swap.SwapError as e: blocked = str(e)
        got = sorted((x, {so: "original", sn: "new"}.get(swap.sha256(os.path.join(q, x)), "theirs")) for x in os.listdir(q) if x != "neighbour.txt"); check(name, got == sorted(want.items()) and not blocked and not J.open_jobs(), (got, blocked, r)); shutil.rmtree(d + " moved", ignore_errors=True)
    O, F = "clip äö 'x'.wmv", "clip äö 'x'.mp4"; tag = lambda d, o, f: open(f, "ab").write(b"tag")
    move = lambda d, o, f: os.rename(d, d + " moved"); def_ = lambda d: d + " moved"
    for s, w in (("copying", {O: "original"}), ("linked", {F: "new"}), ("taken", {F: "new"}), ("unlinked", {F: "new"})): later(f"folder renamed after a crash at {s}", "wmv", s, move, w, def_)
    later("folder renamed, a new one has the old name", "wmv", "linked", lambda d, o, f: (move(d, o, f), os.makedirs(d), open(d + "/neighbour.txt", "w").close()), {F: "new"}, def_)
    later("new file tagged after a crash before the claim", "wmv", "linked", tag, {O: "original", F: "theirs"}); later("new file tagged after the claim", "wmv", "claimed", tag, {O: "original", F: "theirs"}); later("new file tagged at the end", "wmv", "unlinked", tag, {F: "theirs"}); later("mp4 tagged at the end", "mp4", "unlinked", tag, {F: "theirs"})
    later("new file renamed at the end", "wmv", "unlinked", lambda d, o, f: os.rename(f, d + "/nicer.mp4"), {"nicer.mp4": "new"}); later("original renamed after a crash", "wmv", "linked", lambda d, o, f: os.rename(o, d + "/nicer.wmv"), {"nicer.wmv": "original", F: "new"})
    def again(d, o, f): os.unlink(o); open(o, "w").write("another video")   # the old name, and maybe its number, belongs to somebody else now
    for s in ("linked", "claimed", "taken", "sealed", "unlinked"): later(f"original deleted and its name used again after a crash at {s}", "wmv", s, again if s in ("linked", "claimed") else lambda d, o, f: open(o, "w").write("another video"), {O: "theirs", F: "new"})
    later("folder renamed while both names are hidden", "mp4", "taken", move, {F: "new"}, def_)
    def other(d, o, f): os.truncate(f, 1000); os.utime(f, ns=(T0, T0))   # another size, but the date of the original
    for s in ("linked", "before-claim", "claimed"):
        later(f"new file cut short after a crash at {s}, date kept", "wmv", s, other, {O: "original", F: "theirs"}); later(f"new file edited after a crash at {s}, date kept", "wmv", s, lambda d, o, f: edit("f")(d, o, f), {O: "original", F: "theirs"})
    later("new file cut short after a crash at placed, date kept", "mp4", "placed", other, {F: "theirs", "clip äö 'x' (2).mp4": "original"})
    later("both changed", "wmv", "linked", lambda d, o, f: (tag(d, o, f), open(o, "ab").write(b"x")), {O: "theirs", F: "theirs"})
    # a name so long that " (2)" does not fit any more
    d, j, o, n, f = setup("mp4"); so = swap.sha256(o); L = f"{d}/{'ä' * 125}.mp4"; os.rename(o, L); a = dict(o=L, n=n, f=L, e=swap.identity(L), s=swap.sha256(n), j=j); child(CALL, a, "taken"); open(L, "w").write("theirs"); r = swap.recover(swap.Journal(j)); x = sorted(os.listdir(d)); check("long name", len(x) == 3 and not any(y.startswith(".") for y in x) and any(swap.sha256(f"{d}/{y}") == so for y in x), (r, x))
    # an entry that cannot be read stops its own folder only
    d, j, o, n, f = setup("wmv"); a = dict(o=o, n=n, f=f, e=swap.identity(o), s=swap.sha256(n), j=j); child(CALL, a, "linked"); J = swap.Journal(j); e = next(f"{j}/{x}" for x in os.listdir(j) if x.endswith(".json")); os.rename(e, e + ".away"); os.mkdir(e); r = swap.recover(J); os.makedirs(d + " moved")   # a folder in its place cannot be read either, not even by root
    def free(p):
        try: swap.ready(p, J); return True
        except swap.SwapError: return False
    check("unreadable entry", "unreadable" in str(r) and not free(o) and free(d + " moved/x.mp4"), r); os.rmdir(e); os.rename(e + ".away", e); r = swap.recover(J); check("readable again", free(o) and os.path.exists(f) and not os.path.exists(o), r); shutil.rmtree(d + " moved")
    # the same without another file in the folder: the next run finds it on its own
    d, j, o, n, f = setup("mp4"); os.unlink(d + "/neighbour.txt"); J = swap.Journal(j); r = swap.replace(o, n, f, swap.identity(o), swap.sha256(n), J); os.rename(f, f"{d}/{swap.PREFIX}{r['id']}.abc.old"); r = swap.recover(J); check("late worker that died", os.listdir(d) == [os.path.basename(f)], (r, os.listdir(d)))
    # a worker comes back after its job was closed and leaves a hidden file: it goes back to its place
    d, j, o, n, f = setup("wmv"); so = swap.sha256(o); J = swap.Journal(j); r = swap.replace(o, n, f, swap.identity(o), swap.sha256(n), J); open(o, "w").write("a new video"); os.rename(o, f"{d}/{swap.PREFIX}{r['id']}.abc.old"); swap.ready(o, J); check("late worker", open(o).read() == "a new video" and sorted(os.listdir(d)) == sorted([O, F, "neighbour.txt"]), os.listdir(d))
    # a worker that hangs with the lock does not block the others forever
    with J.folder(d):
        try:
            with J.folder(d, wait=1): check("hanging worker", False)
        except swap.SwapError: check("hanging worker", True)
    # the server reports once that it could not store a change: nothing is deleted after that, the next run finishes the job
    for ext in ("mp4", "wmv"):
        for at in range(1, 9):
            d, j, o, n, f = setup(ext); so, sn = swap.sha256(o), swap.sha256(n); J = swap.Journal(j); real = swap._sync_dir; seen = []; have = lambda: {swap.sha256(os.path.join(d, x)) for x in os.listdir(d)} & {so, sn}
            def sync(p):
                seen.append(have())
                if len(seen) == at: raise OSError(5, "no", p)
                real(p)
            swap._sync_dir = sync
            try: r = swap.replace(o, n, f, swap.identity(o), sn, J)["end"]
            except (swap.SwapError, swap.Unresolved, OSError) as e: r = type(e).__name__
            finally: swap._sync_dir = real
            if len(seen) >= at: check(f"{ext} change {at} not confirmed: original still there", so in have() or so not in seen[at - 1], (r, os.listdir(d))); check(f"{ext} change {at} not confirmed: not called done", r != "done" or so not in seen[at - 1], r)
            swap.recover(J); state(f"{ext} change {at} not confirmed", d, o, f, so, sn, None); check(f"{ext} change {at} journal closed", not J.open_jobs(), r)
    # a crash before the new file got the rights of the original
    d, j, o, n, f = setup("wmv"); so, sn = swap.sha256(o), swap.sha256(n); a = dict(o=o, n=n, f=f, e=swap.identity(o), s=sn, j=j); child(CALL, a, "copied"); p = next(os.path.join(d, x) for x in os.listdir(d) if x.endswith(".partial")); os.chmod(p, 0o644); swap.recover(swap.Journal(j)); state("rights after a crash", d, o, f, so, sn, "new")
    # not allowed to give a file a second name, from the start or only later: the original stays or comes back
    for ext in ("mp4", "wmv"):
        for when in ("always", "later", "owner"):
            d, j, o, n, f = setup(ext); so, sn = swap.sha256(o), swap.sha256(n); link, uid, acc = os.link, os.geteuid, os.access
            def no(a, b, **k):
                if when == "always" or when == "later" and b == f and ".partial" in a: raise PermissionError(1, "no", b)
                return link(a, b, **k)
            os.link = no
            if when == "owner": os.geteuid = lambda: 12345; os.access = lambda *a, **k: False
            try: swap.replace(o, n, f, swap.identity(o), sn, swap.Journal(j)); r = "done"
            except swap.SwapError as e: r = str(e)
            finally: os.link, os.geteuid, os.access = link, uid, acc
            check(f"{ext} no second name, {when}", r != "done" and not swap.Journal(j).open_jobs(), r); state(f"{ext} no second name, {when}", d, o, f, so, sn, "old")
    # not allowed to set the folder date: nothing is replaced
    d, j, o, n, f = setup("wmv"); real = os.utime
    def no(p, *a, **k):
        if p == d: raise PermissionError(1, "no")
        real(p, *a, **k)
    os.utime = no
    try: swap.replace(o, n, f, swap.identity(o), swap.sha256(n), swap.Journal(j)); check("date not allowed", False)
    except swap.SwapError as e: check("date not allowed", "date" in str(e) and os.path.exists(o) and not os.path.exists(f), e)
    finally: os.utime = real
print("checks passed", ok, "failed", bad); sys.exit(bool(bad))
