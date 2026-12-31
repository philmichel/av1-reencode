"""Many workers, one publisher, a queue in Postgres.

scan      list the library and fill the queue. Repeat it every few hours: it finds new, changed, renamed and removed files
work      take a file, encode and check it, put the result into the staging folder. Needs the library read-only
publish   the only one that writes to the library: looks at original and result once more, swaps them, and keeps the staged copy until the new file was read back from its final place
resume    go on after the publisher stopped by itself. With --discard ID-TOKEN: this file is fine as it is now, delete the staged copy
status    what is done, what is open
requeue   put skipped or failed files back into the queue

A result is a video (ID-TOKEN), a note about it (.json) and, from the moment the publisher goes near the library with it, a mark (.swap). A marked video is only deleted once the library was seen to hold the original or the checked new file. The database may be lost or old, this rule needs only the staging folder and the library.

Statistics: runs has a line for every try of a worker, published one for every replaced video, scans one for every scan. published.jsonl in the staging folder holds the same as published and fills it again after the database was lost. A video counts once, no matter how often a step was repeated.

The database never sees a file name, only a short id. The names are in the staging folder (names.jsonl). Connection settings come from the usual PG* variables."""
import argparse, contextlib, errno, fcntl, hashlib, json, os, re, secrets, shutil, signal, socket, stat, subprocess, sys, threading, time, traceback
import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
import job, media as M, swap

LEASE = float(os.environ.get("AV1_REENCODE_LEASE", "900"))   # seconds without a sign of life until somebody else gets the file
TRIES = 3
LOCK = 0x617631
NODE = os.environ.get("NODE_NAME") or socket.gethostname()
HELD = ("ready", "publishing", "attention")             # states with a staged file
KIND = {"mp4": "mp4", "m4v": "mp4", "mkv": "mkv"}       # endings of the finished files, and what is in them
LAYOUT = 3   # of the tables. A change needs a new number and a step in STEPS
SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
  id text PRIMARY KEY,
  size bigint NOT NULL,
  mtime_ns bigint NOT NULL,
  ino bigint,                            -- the number of the file on the server, stays the same when it is renamed
  state text NOT NULL DEFAULT 'queued' CHECK (state IN ('queued', 'working', 'ready', 'publishing', 'done', 'skipped', 'failed', 'error', 'attention')),
  priority int NOT NULL DEFAULT 0,
  tries int NOT NULL DEFAULT 0,
  not_before timestamptz NOT NULL DEFAULT now(),
  token text, worker text, lease timestamptz,
  reason text, result jsonb,
  rules int,                             -- the rules that decided about it
  here boolean NOT NULL DEFAULT true,    -- seen by the last scan
  changed timestamptz NOT NULL DEFAULT now());
CREATE INDEX IF NOT EXISTS files_open ON files (state, priority DESC, id);
CREATE TABLE IF NOT EXISTS history (
  n bigserial PRIMARY KEY, at timestamptz NOT NULL DEFAULT now(),
  id text NOT NULL, state text NOT NULL, worker text, reason text, result jsonb);
CREATE TABLE IF NOT EXISTS farm (id text PRIMARY KEY);
CREATE TABLE IF NOT EXISTS layout (n int PRIMARY KEY);
CREATE TABLE IF NOT EXISTS runs (
  token text PRIMARY KEY, id text NOT NULL, worker text NOT NULL, node text NOT NULL,
  started timestamptz NOT NULL DEFAULT now(), ended timestamptz, outcome text, reason text,
  step text, since timestamptz, share real, detail text, seen timestamptz NOT NULL DEFAULT now(),
  facts jsonb);
CREATE INDEX IF NOT EXISTS runs_ended ON runs (ended);
CREATE TABLE IF NOT EXISTS published (
  token text PRIMARY KEY, id text NOT NULL, at timestamptz NOT NULL,
  old_bytes bigint NOT NULL, new_bytes bigint NOT NULL, facts jsonb NOT NULL);
CREATE TABLE IF NOT EXISTS scans (
  at timestamptz PRIMARY KEY DEFAULT now(), seconds real NOT NULL, files int NOT NULL, bytes bigint NOT NULL,
  small int NOT NULL, small_bytes bigint NOT NULL, new int NOT NULL, changed int NOT NULL, renamed int NOT NULL, gone int NOT NULL, waiting int NOT NULL);
CREATE TABLE IF NOT EXISTS programs (
  name text PRIMARY KEY, node text NOT NULL, kind text NOT NULL, started timestamptz NOT NULL DEFAULT now(), seen timestamptz NOT NULL, doing text, info jsonb);
"""
STEPS = {2: """
CREATE TABLE verdicts (                  -- of a person who compared a finished video with the original. The last one about an encode counts
  n bigserial PRIMARY KEY, at timestamptz NOT NULL DEFAULT now(),
  id text NOT NULL, token text NOT NULL, good boolean NOT NULL,
  place real,                            -- seconds from the first picture on, where it was noticed
  blind boolean,                         -- without knowing which one is the original
  note text);
CREATE INDEX verdicts_token ON verdicts (token, n);
""", 3: """
CREATE TABLE paused (                    -- workers that finish their video and then take no other one. '*' is all of them
  worker text PRIMARY KEY,               -- the host name, a restart does not change it
  since timestamptz NOT NULL DEFAULT now());
"""}   # from the layout before to this one. SCHEMA is the first one


class DB:
    """One connection that comes back after an outage. When the answer to a commit gets lost, fn runs a second time, so every fn first looks whether its change is already there."""
    def __init__(self, patience=0):
        self.c, self.patience = None, patience

    def __call__(self, fn):
        end = time.time() + self.patience
        while True:
            try:
                if self.c is None:
                    self.c = psycopg.connect("", row_factory=dict_row, connect_timeout=10, keepalives_idle=30, tcp_user_timeout=60000, options="-c statement_timeout=60s")
                with self.c.transaction():
                    return fn(self.c)
            except (psycopg.OperationalError, psycopg.InterfaceError):
                with contextlib.suppress(Exception):
                    self.c.close()
                self.c = None
                if time.time() >= end:
                    raise
                time.sleep(min(5, self.patience / 10))


def setup(c, farm, new=False, change=True):
    """Queue and staging folder belong together. Only a scan may fill an empty database. change: whether older tables may be brought up to date."""
    c.execute("SELECT pg_advisory_xact_lock(%s)", (LOCK + 1,)); r = c.execute("SELECT to_regclass('files') IS NOT NULL AS old, to_regclass('layout') IS NOT NULL AS known").fetchone()
    n = (c.execute("SELECT n FROM layout").fetchone() or dict(n=0))["n"] if r["known"] else 0 if r["old"] else None
    if n is None:
        c.execute(SCHEMA); c.execute("INSERT INTO layout VALUES (1)"); n = 1
    if not 1 <= n <= LAYOUT:
        raise RuntimeError(f"the tables have layout {n}, this program needs {LAYOUT}")
    for k in range(n + 1, LAYOUT + 1 if change else 0):
        c.execute(STEPS[k]); c.execute("UPDATE layout SET n = %s", (k,))
    r = c.execute("SELECT id FROM farm").fetchone()
    if r is None and new:
        c.execute("INSERT INTO farm VALUES (%s)", (farm,))
    elif r is None:
        raise RuntimeError("the database is empty, run a scan first")
    elif r["id"] != farm:
        raise RuntimeError("this database belongs to another staging folder")


def alive(c, me, kind, doing, **info):
    c.execute("""INSERT INTO programs (name, node, kind, seen, doing, info) VALUES (%s, %s, %s, now(), %s, %s)
        ON CONFLICT (name) DO UPDATE SET node = excluded.node, seen = now(), doing = excluded.doing, info = excluded.info""", (me, NODE, kind, doing, Jsonb(dict(info, version=M.VERSION))))


def finish(c, token, outcome, reason=None, facts=None):
    """The end of one try. Only the first one counts. Of a worker that cannot tell any more, the last sign of life has to do."""
    c.execute("UPDATE runs SET ended = now(), outcome = %s, reason = %s, facts = coalesce(%s, coalesce(facts, '{}') || jsonb_strip_nulls(jsonb_build_object('share', share, 'detail', detail))), step = NULL, since = NULL, share = NULL, detail = NULL WHERE token = %s AND ended IS NULL", (outcome, reason, facts and Jsonb(facts), token))


def plain(r):
    return {k: v for k, v in r.items() if k != "name"}


def move(c, ident, state, reason=None, wait=None, **cols):
    """Every change of state goes through here and leaves a line in the history. wait = seconds until anybody may take it."""
    cols.update(state=state, reason=reason)
    if cols.get("result") is not None:   # the note in the staging folder has the name, the database must not
        cols["result"] = Jsonb(plain(cols["result"]))
    r = c.execute(f"UPDATE files SET changed = now(), {', '.join(f'{k} = %({k})s' for k in cols)} WHERE id = %(id)s RETURNING *", dict(cols, id=ident)).fetchone()
    if wait is not None:
        c.execute("UPDATE files SET not_before = now() + %s * interval '1 second' WHERE id = %s", (wait, ident))
    c.execute("INSERT INTO history (id, state, worker, reason, result) VALUES (%s, %s, %s, %s, %s)", (ident, state, r["worker"], reason, Jsonb(r["result"]) if r["result"] and state in ("ready", "done", "attention") else None))
    return r


def paused(c, me):
    return c.execute("SELECT 1 FROM paused WHERE worker IN ('*', %s)", (me.rsplit("-", 1)[0],)).fetchone() is not None


def claim(c, token, worker, max_staged):
    r = c.execute("SELECT * FROM files WHERE token = %s AND state = 'working'", (token,)).fetchone()
    if r:
        return r
    # after a restart of the database everybody gets the time to report again
    for x in c.execute("""SELECT id, tries, token FROM files WHERE state = 'working' AND lease < now() AND pg_postmaster_start_time() < now() - %s * interval '1 second' FOR UPDATE SKIP LOCKED""", (LEASE,)).fetchall():
        finish(c, x["token"], "lost", "the worker disappeared"); move(c, x["id"], "error" if x["tries"] >= TRIES else "queued", "the worker disappeared", token=None)
    if paused(c, worker):
        return None
    if c.execute("SELECT coalesce(sum((result->>'new_bytes')::bigint), 0) AS s FROM files WHERE state = ANY(%s)", (list(HELD),)).fetchone()["s"] > max_staged:
        return None   # the publisher has to catch up first
    r = c.execute("SELECT id, tries FROM files WHERE state = 'queued' AND here AND not_before <= now() ORDER BY priority DESC, id LIMIT 1 FOR UPDATE SKIP LOCKED").fetchone()
    if r is None:
        return None
    r = move(c, r["id"], "working", token=token, worker=worker, tries=r["tries"] + 1, result=None)
    c.execute("UPDATE files SET lease = now() + %s * interval '1 second' WHERE id = %s", (LEASE, r["id"]))
    c.execute("INSERT INTO runs (token, id, worker, node) VALUES (%s, %s, %s, %s)", (token, r["id"], worker, NODE))
    return r


def renew(c, token, now):
    mine = c.execute("UPDATE files SET lease = now() + %s * interval '1 second' WHERE token = %s AND state = 'working'", (LEASE, token)).rowcount == 1
    c.execute("UPDATE runs SET step = %(step)s, since = to_timestamp(%(since)s), share = %(share)s, detail = %(detail)s, facts = %(facts)s, seen = now() WHERE token = %(token)s AND ended IS NULL", dict(now, token=token))
    return mine


def report(c, ident, token, state, reason, result, facts, wait=0, **more):
    """False when the file belongs to somebody else by now."""
    r = c.execute("SELECT state FROM files WHERE id = %s AND token = %s FOR UPDATE", (ident, token)).fetchone()
    if r is None:
        return False
    if r["state"] == "working":
        finish(c, token, "retry" if state == "queued" else state, reason, facts)
        move(c, ident, state, reason, wait, result=result, rules=job.RULES, **more, **({"token": None} if state != "ready" else {}))
    return True


class Folder:
    """The staging folder: farm.json says which library it belongs to, names.jsonl has the names, files/ the results, journal/ the swaps. STOP keeps the publisher from going on."""
    def __init__(self, staging, library):
        self.root, self.library, self.files, self.list, self.names = staging, os.path.abspath(library), os.path.join(staging, "files"), os.path.join(staging, "names.jsonl"), {}
        self.stop, self.ledger = os.path.join(staging, "STOP"), os.path.join(staging, "published.jsonl")

    def mounted(self):
        with os.scandir(self.library) as d:
            if next(d, None) is None:
                raise RuntimeError("the library is empty or not mounted")

    def farm(self, new=False, same_path=True):
        """The id of this set of folders, after a look whether it is still the same library."""
        self.mounted(); p = os.path.join(self.root, "farm.json"); ino = os.stat(self.library).st_ino
        if new and not os.path.exists(p):
            os.makedirs(self.files, exist_ok=True); save(p, json.dumps(dict(id=secrets.token_hex(8), path=self.library, ino=ino)))
        try:
            with open(p) as f:
                f = json.load(f)
        except FileNotFoundError:
            raise RuntimeError("the staging folder is new or not mounted, run a scan first") from None
        if f["ino"] != ino or same_path and f["path"] != self.library:
            raise RuntimeError("this staging folder belongs to another library")
        return f["id"]

    def load(self):
        with contextlib.suppress(FileNotFoundError), open(self.list) as f:
            self.names = dict(json.loads(l) for l in f)

    def path(self, ident):
        if ident not in self.names:
            self.load()
        if ident not in self.names:
            raise RuntimeError("the list of names does not know this id, run a scan")
        n = self.names[ident]
        if short(n) != ident or os.path.isabs(n) or os.path.normpath(n) != n or n.startswith("../"):
            raise RuntimeError("the list of names is damaged")
        return os.path.join(self.library, n)

    def inside(self, path):
        """No link on the way leads somewhere else."""
        d = os.path.dirname(path)
        return os.path.realpath(d) == os.path.normpath(os.path.join(os.path.realpath(self.library), os.path.relpath(d, self.library)))

    def staged(self, ident, token):
        return os.path.join(self.files, f"{ident}-{token}")

    def video(self, ident, token):
        """The staged video, or None. Every time the publisher takes a swap back it renames it, so whoever was cut off in the middle cannot use it any more."""
        swap.fresh_folder(self.files); m = [x for n in os.listdir(self.files) if (x := re.fullmatch(rf"{ident}-{token}(?:\.(\d+))?", n))]
        return os.path.join(self.files, max(m, key=lambda x: int(x[1] or 0))[0]) if m else None

    def note(self, ident, token):
        """What the worker wrote about its video. None when that is missing, damaged or about another video."""
        try:
            with open(self.staged(ident, token) + ".json") as f:
                r = json.load(f)
        except (FileNotFoundError, ValueError):
            return None
        if isinstance(r, dict):   # up to 0.8.0 it was the ending of the file, so also m4v or MP4
            r["target"] = KIND.get(str(r.get("target")).lower())
        good = isinstance(r, dict) and (r.get("id"), r.get("token")) == (ident, token) and r["target"] and all(re.fullmatch("[0-9a-f]{64}", str(r.get(k))) for k in ("sha_old", "sha_new"))
        return r if good and all(type(r.get(k, 0)) is int for k in ("old_bytes", "new_bytes", "placed")) and min(r.get("old_bytes", 0), r.get("new_bytes", 0)) > 0 else None

    def record(self, r):
        """One more line about a published video. A crash can repeat or cut a line, reading takes care of that."""
        with open(self.ledger, "a+b") as f:
            f.seek(0, os.SEEK_END)
            if n := f.tell():
                f.seek(n - 1); f.write(b"" if f.read(1) == b"\n" else b"\n")
            f.write(json.dumps(r).encode() + b"\n"); f.flush(); os.fsync(f.fileno())

    def records(self):
        out = {}
        with contextlib.suppress(FileNotFoundError), open(self.ledger, "rb") as f:
            for l in f:
                with contextlib.suppress(ValueError):
                    r = json.loads(l); out.setdefault(r["token"], r)
        return out

    def marked(self, ident, token):
        return swap.fresh(self.staged(ident, token) + ".swap") is not None

    def forget(self, ident, token):
        """First the video, then the note, then the mark. After a crash a video without a note always means trouble."""
        for n in sorted((n for n in os.listdir(self.files) if n.startswith(f"{ident}-{token}")), key=lambda n: (n.endswith(".swap"), n.endswith(".json"))):
            with contextlib.suppress(FileNotFoundError):
                os.unlink(os.path.join(self.files, n))

    def all(self):
        return sorted({(m[1], m[2]) for n in os.listdir(self.files) if (m := re.match(r"([0-9a-f]{16})-([0-9a-f]{16})(\.|$)", n))})


def save(path, text):
    """Complete and safely stored, or not there."""
    t = f"{path}.{os.getpid()}.tmp"
    with open(t, "w") as f:
        f.write(text); f.flush(); os.fsync(f.fileno())
    try:
        os.rename(t, path)
    except FileNotFoundError:   # a server that has just restarted may say this about a rename that worked
        with open(path) as f:
            if f.read() != text:
                raise
    swap._sync_dir(os.path.dirname(path))


def clean(text, library):
    """Without anything that comes after the path of the library."""
    return re.sub(re.escape(library) + r"[^\n]*", "<file>", str(text))


def say(ident, text, path=None):
    print(time.strftime("%H:%M:%S"), ident, job.scrub(str(text), path) if path else text, file=sys.stderr, flush=True)


# ---------------------------------------------------------------- scan

def short(rel):
    return hashlib.sha256(os.fsencode(rel)).hexdigest()[:16]


def unsettled(path, hours):
    """Seconds until nobody touched the file for that long. The server itself sets this time on every write, a download cannot fake it as it can the visible date."""
    with contextlib.suppress(FileNotFoundError, NotADirectoryError):
        s = swap.fresh(path) if hours else None
        return max(0, s.st_ctime + hours * 3600 - time.time()) if s else 0
    return 0


def number(ino):
    return ino & (1 << 63) - 1


BAD = "coalesce((SELECT NOT good FROM verdicts v WHERE v.token = files.token ORDER BY n DESC LIMIT 1), false)"   # the last word of a person about this result
YOUNG = "somebody touched it a short time ago"
PASSING = ("the file is gone", "the folder is gone", "changed while it was being read")   # reasons that say nothing about the file itself
BY_NAME = ("VR or 3D", "the new name would be too long", "a file with the new name already exists")


def scan(x):
    F = Folder(x.staging, x.library); seen, names = {}, {}
    def stop(e): raise e
    os.makedirs(F.root, exist_ok=True)
    with open(os.path.join(F.root, "scan.lock"), "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("another scan is running", file=sys.stderr); return 5
        farm = F.farm(new=True); t0 = time.time(); F.load()
        for d, ds, fs in os.walk(F.library, onerror=stop):
            ds[:] = sorted(n for n in ds if not n.startswith("."))
            for n in fs:
                p = os.path.join(d, n)
                if n.startswith(".") or os.path.splitext(n)[1][1:].lower() not in M.EXTS:
                    continue
                with contextlib.suppress(FileNotFoundError):
                    s = os.lstat(p)
                    if stat.S_ISREG(s.st_mode):
                        rel = os.path.relpath(p, F.library); i = short(rel)
                        if names.setdefault(i, rel) != rel or F.names.get(i, rel) != rel:
                            raise RuntimeError("two names with the same id")
                        seen[i] = (s.st_size, s.st_mtime_ns, number(s.st_ino), time.time() - s.st_ctime > x.settle * 3600, s.st_size < x.min_size)

        def keep(ids):   # before the database knows them
            F.names.update((i, names[i]) for i in ids); save(F.list, "".join(json.dumps(q) + "\n" for q in F.names.items()))
        files, n = DB(60)(lambda c: compare(c, farm, seen, keep, time.time() - t0))
    print(f"{files} files: " + ", ".join(f"{v} {k}" for k, v in n.items())); return 0


def compare(c, farm, seen, keep, seconds):
    """Bring the table in line with what the scan saw. Files that somebody is working on are left to them. Small files only matter when they are known already, most of them are our own results."""
    setup(c, farm, new=True); n = dict(new=0, changed=0, renamed=0, gone=0, waiting=0)
    have = {r["id"]: r for r in c.execute("SELECT id, size, mtime_ns, ino, state, reason, here FROM files FOR UPDATE").fetchall()}
    gone = [i for i, r in have.items() if i not in seen]; n["gone"] = sum(have[i]["here"] for i in gone)
    c.execute("UPDATE files SET here = NOT here WHERE here <> (id = ANY(%s))", (list(seen),))
    at, to = {}, {}
    for i in gone:   # a file that vanished under one name and appeared under another keeps what is known about it
        r = have[i]
        if r["state"] in ("done", "skipped", "failed", "error") and r["reason"] not in PASSING + BY_NAME:
            at.setdefault((r["size"], r["mtime_ns"], r["ino"]), []).append(i)
    for i in seen.keys() - have.keys():
        to.setdefault(seen[i][:3], []).append(i)
    fresh, known = [], set(have)
    for key, new in to.items():
        if len(new) == 1 and len(at.get(key, ())) == 1:
            old = at[key][0]; n["renamed"] += 1; n["gone"] -= have[old]["here"]; known.add(new[0])
            c.execute("""INSERT INTO files (id, size, mtime_ns, ino, state, priority, tries, token, worker, reason, result, rules) SELECT %s, size, mtime_ns, ino, state, priority, tries, token, worker, reason, result, rules FROM files WHERE id = %s""", (new[0], old))
            c.execute("INSERT INTO history (id, state, reason) VALUES (%s, %s, %s)", (new[0], have[old]["state"], "renamed, was " + old)); c.execute("DELETE FROM files WHERE id = %s", (old,))
        else:
            new = [i for i in new if not seen[i][4]]; fresh += [i for i in new if seen[i][3]]; n["waiting"] += sum(not seen[i][3] for i in new)
    keep(fresh + [i for i in known if i in seen and i not in have])
    with c.cursor() as q:
        q.executemany("INSERT INTO files (id, size, mtime_ns, ino) VALUES (%s, %s, %s, %s)", [(i, *seen[i][:3]) for i in fresh]); n["new"] = len(fresh)
        q.executemany("UPDATE files SET ino = %s WHERE id = %s", [(seen[i][2], i) for i in seen.keys() & have.keys() if seen[i][:2] == (have[i]["size"], have[i]["mtime_ns"]) and seen[i][2] != have[i]["ino"]])
    for i in seen.keys() & have.keys():
        r = have[i]; other = (r["size"], r["mtime_ns"]) != seen[i][:2]
        if r["state"] not in ("queued", "done", "skipped", "failed", "error") or not other and not (r["state"] == "skipped" and r["reason"] in PASSING):
            continue
        if seen[i][3]:
            n["changed"] += 1; move(c, i, "queued", "the file changed" if other else "again", 0, size=seen[i][0], mtime_ns=seen[i][1], ino=seen[i][2], tries=0, token=None, result=None)
        else:
            n["waiting"] += 1
    big, small = ([v[0] for i, v in seen.items() if (v[4] and i not in known) == k] for k in (False, True))
    c.execute("INSERT INTO scans (seconds, files, bytes, small, small_bytes, new, changed, renamed, gone, waiting) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)", (seconds, len(big), sum(big), len(small), sum(small), *n.values()))
    c.execute("UPDATE runs SET ended = now(), outcome = 'lost', step = NULL WHERE ended IS NULL AND NOT EXISTS (SELECT 1 FROM files f WHERE f.token = runs.token AND f.state = 'working')")   # after an old database came back
    c.execute("DELETE FROM programs WHERE seen < now() - interval '7 days'")
    return len(big), n


# ---------------------------------------------------------------- work

class Later(Exception):
    """Not now. The file has to wait for so many seconds, and this try does not count."""


def work(x):
    F = Folder(x.staging, x.library); db = DB(6 * 3600); me = f"{socket.gethostname()}-{os.getpid()}"; rules = job.Rules(min_size=x.min_size, simple=x.simple); now = {}
    with contextlib.suppress(PermissionError):
        os.setpgid(0, 0)

    def leave(code):   # at once, together with every running tool. The next start clears the scratch folder
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        with contextlib.suppress(OSError):
            os.killpg(0, signal.SIGTERM)
        os._exit(code)

    def stopped(*_):   # the pod has to go: give the file back, this was not its fault
        def back(c):
            r = c.execute("SELECT id, tries FROM files WHERE token = %s AND state = 'working' FOR UPDATE", (now["token"],)).fetchone()
            if r:
                finish(c, now["token"], "stopped", "the worker was stopped"); move(c, r["id"], "queued", "the worker was stopped", token=None, tries=r["tries"] - 1)
        if now:
            with contextlib.suppress(Exception):
                with psycopg.connect("", row_factory=dict_row, connect_timeout=5, options="-c statement_timeout=5s") as c:
                    back(c)
        leave(0)
    signal.signal(signal.SIGTERM, stopped)

    def beat(token, over, watch):
        q = DB(6 * 3600)
        while not over.wait(min(10, LEASE / 10)):
            def tell(c):
                alive(c, me, "worker", "working"); return renew(c, token, dict(watch.now(), facts=Jsonb(dict(watch.facts, times=dict(watch.times), last=watch.last))))
            if not q(tell) and not over.is_set():
                say(now.get("id"), "somebody else has this file now"); leave(3)
        if q.c:
            q.c.close()

    farm = F.farm(same_path=False); db(lambda c: setup(c, farm)); done = 0
    while not x.limit or done < x.limit:
        token = secrets.token_hex(8); now["token"] = token; F.mounted()
        def ask(c):
            f = claim(c, token, me, x.max_staged * 1e9); alive(c, me, "worker", "working" if f else "paused" if paused(c, me) else "waiting"); return f
        f = db(ask)
        if f is None:
            if x.once:
                break
            time.sleep(x.pause); continue
        ident = now["id"] = f["id"]; watch = job.Watch(); watch.facts["old_bytes"] = f["size"]; over = threading.Event(); threading.Thread(target=beat, args=(token, over, watch), daemon=True).start(); done += 1; staged = F.staged(ident, token); path = result = reason = None; machine = False; wait = 0; more = {}
        try:
            path = F.path(ident)
            if not F.inside(path):
                raise M.Skip("a link leads out of the library")
            if rest := unsettled(path, x.settle):
                raise Later(rest)
            result = job.process(path, x.work, rules, lambda m: say(ident, m, path), keep=staged, watch=watch); result["target"] = KIND[os.path.splitext(result.pop("final"))[1][1:].lower()]; state = "ready"
            result = dict(watch.facts, **result, times=watch.times, node=NODE); note = json.dumps(dict(result, id=ident, token=token, name=F.names[ident])); job.patient(lambda: save(staged + ".json", note), lambda m: say(ident, m, path))
        except Later as e:
            state, reason, wait, more = "queued", YOUNG, e.args[0], dict(tries=f["tries"] - 1)
        except M.Skip as e:
            state, reason = "skipped", str(e)
        except M.Failed as e:
            state, reason = "failed", str(e)
        except Exception as e:   # this machine or the storage, not the video
            state, reason, machine, wait = "error" if f["tries"] >= TRIES else "queued", swap._why(e), True, 3600 * f["tries"] * x.pause / 30
        reason = reason and (job.scrub(reason, path) if path else reason); swap._step("fleet-staged")
        facts = result or dict(watch.facts, times=watch.times, node=NODE, last=watch.last); mine = db(lambda c: report(c, ident, token, state, reason, result, facts, wait, **more)); over.set(); swap._step("fleet-reported")
        say(ident, f"{state} {reason or ''}" if mine else "somebody else has this file now")
        if mine and state != "ready":   # what nobody waits for is sorted out by the publisher
            F.forget(ident, token)
        if machine:
            return 1   # a broken machine must not run through the whole queue. The cluster restarts it, later each time
    return 0


# ---------------------------------------------------------------- publish

class Stop(Exception):
    """Somebody has to look before anything else is published."""


def again(f, *a):
    """On NFS a file that somebody deletes or exchanges while it is read can end in ESTALE. Then a new look by its name tells what is there now. Only when that does not help it is the storage."""
    for k in range(3):
        try:
            return f(*a)
        except OSError as e:
            if e.errno != errno.ESTALE or k == 2:
                raise
            time.sleep(.2)


def storage(e, stale=True):
    """Trouble with the storage itself, not with this one file."""
    while e is not None:
        if isinstance(e, swap.Storage) or isinstance(e, OSError) and e.errno in (*swap.BROKEN, *[errno.ESTALE][:stale]):
            return True
        e = e.__cause__
    return False


def fit(r, rules=job.Rules()):
    """The rules hold for every file that gets into the library, no matter who made it."""
    try:
        return r["ok"] is True and r["rules"] >= job.RULES_FROM and r["preset"] == int(M.PRESET) and rules.crf_min <= r["crf"] <= rules.crf_max and r["score"] >= rules.score and r["score_low"] >= rules.score_min and 0 < r["new_bytes"] <= r["old_bytes"] * (1 - rules.saving)
    except (KeyError, TypeError):
        return False


def add(c, r):
    c.execute("INSERT INTO published (token, id, at, old_bytes, new_bytes, facts) VALUES (%s, %s, to_timestamp(%s), %s, %s, %s) ON CONFLICT DO NOTHING", (r["token"], r["id"], r["published"], r["old_bytes"], r["new_bytes"], Jsonb(plain(r))))


class Publisher:
    def __init__(self, x):
        self.x, self.F, self.db, self.notes = x, Folder(x.staging, x.library), DB(), {}   # without patience: when the connection is lost, so is the lock, and a new start sorts everything out

    def paths(self, ident, r):
        p = self.F.path(ident); return p, M.final_name(p, r["target"])

    def content(self, path):
        """Hash and identity of the file, read from the server. Nothing when there is none or somebody touched it meanwhile."""
        try:
            s = swap.fresh(path)
            if s is None or not stat.S_ISREG(s.st_mode):
                return None, None
            now = swap.identity(path); sha = swap.sha256(path, drop_cache=True)
            return (sha, now) if swap.identity(path) == now else (None, None)
        except (FileNotFoundError, NotADirectoryError):   # also when the folder is gone
            return None, None

    def holds(self, path, sha):
        return again(self.content, path)[0] == sha

    def end(self, f, state, reason=None, wait=None, was=(), **cols):
        """For a video that never went near the library, or whose outcome is certain. was: only while the row still has this token, else somebody decided about the video meanwhile and the staged copy goes."""
        if state == "queued":
            cols["token"] = None
            if f["tries"] >= TRIES:
                state = "error"
        def write(c):
            if was != () and c.execute("SELECT token FROM files WHERE id = %s FOR UPDATE", (f["id"],)).fetchone()["token"] != was:
                return False
            if state == "done":
                add(c, cols["result"])
            if cols.get("result"):   # still open when an old database came back
                finish(c, f["token"], "ready", None, plain(cols["result"]))
            return move(c, f["id"], state, reason, wait, **cols)
        if not self.db(write):
            return self.F.forget(f["id"], f["token"])
        swap._step("fleet-ended"); say(f["id"], f"{state} {reason or ''}")
        if state not in HELD:
            self.F.forget(f["id"], f["token"])

    def look(self, f):
        """None when everything is as the worker left it, else the new state and why."""
        r = self.F.note(f["id"], f["token"])
        if r is None:
            return None, ("queued", "the staged copy is missing or damaged")
        if not fit(r):
            return None, ("failed", "the result does not meet the rules")
        path, final = self.paths(f["id"], r)
        if not self.F.inside(path):
            return None, ("skipped", "a link leads out of the library")
        if not os.path.isdir(os.path.dirname(path)):
            self.F.mounted(); return None, ("skipped", "the folder is gone")
        s = swap.fresh(path)
        if s is None or not stat.S_ISREG(s.st_mode):
            return None, ("skipped", "the file is gone" if s is None else "not a regular file")
        if rest := unsettled(path, self.x.settle):
            return None, ("ready", YOUNG, rest)
        sha, now = self.content(path)
        if sha is None and not os.path.lexists(path):   # moved or deleted while it was read
            self.F.mounted(); return None, ("skipped", "the file is gone")
        if sha != r["sha_old"] or now["size"] != r["old_bytes"]:
            return None, ("queued", "the original changed")
        if final != path and swap.fresh(final) is not None:
            return None, ("skipped", "a file with the new name already exists")
        video = self.F.video(f["id"], f["token"])
        if video is None or not self.holds(video, r["sha_new"]) or os.path.getsize(video) != r["new_bytes"]:
            return None, ("queued", "the staged copy is missing or damaged")
        try:
            M.all_played(path)   # the workers look at all of this only since RULES 5
            M.same_length(path, video)
        except (M.Skip, M.Failed) as e:
            return None, ("skipped" if isinstance(e, M.Skip) else "failed", job.scrub(str(e), path))
        except (subprocess.TimeoutExpired, RuntimeError):   # trouble with this machine, not with the video
            return None, ("ready", "looking at the original did not work, again later", 3600)
        return now, None

    def place(self, f):
        i, t = f["id"], f["token"]; path = self.F.path(i)
        def begin(c):   # the lock first and the rating in a second look, so that one of the two waits for the other. From here on the page takes no answer
            return c.execute("SELECT 1 FROM files WHERE id = %s AND token = %s AND state = 'ready' FOR UPDATE", (i, t)).fetchone() and not c.execute(f"SELECT 1 FROM files WHERE id = %s AND {BAD}", (i,)).fetchone() and move(c, i, "publishing")
        if not self.db(begin):
            return   # somebody put it back into the queue meanwhile, or said no
        swap._step("fleet-publishing")
        try:
            now, other = again(self.look, f)
        except OSError as e:
            if storage(e):
                raise
            now, other = None, ("failed", swap._why(e))
        if self.F.marked(i, t):   # another publisher was here meanwhile, the outcome decides
            return
        if other:
            return self.end(f, *other)
        save(self.F.staged(i, t) + ".swap", ""); swap._step("fleet-marked")
        r, video = self.F.note(i, t), self.F.video(i, t) or self.F.staged(i, t)
        self.db(lambda c: c.execute("SELECT 1"))   # still connected, so still the only one. Whoever comes later renames the video before anything else, then this one cannot start any more
        try:
            swap.replace(path, video, self.paths(i, r)[1], now, r["sha_new"], self.journal)
        except (swap.SwapError, swap.Unresolved, OSError) as e:
            if storage(e, stale=False):   # a stale file is no reason to stop yet, the next look at the library decides
                raise
            self.notes[i] = job.scrub(swap._why(e), path); say(i, self.notes[i])
        self.quiet()
        swap._step("fleet-swapped")

    def quiet(self):
        if self.journal.trouble:
            raise Stop("storage trouble: " + "; ".join(self.journal.trouble))

    def conclude(self, i, t):
        """A marked video: what happened is decided by what the library holds now, not by what the database or anybody else remembers."""
        r = self.F.note(i, t); note = self.notes.pop(i, None)
        if r is None and self.F.video(i, t):
            raise Stop(f"{i}-{t}: the note next to the staged copy is missing or damaged, the copy is kept")
        if r is None:   # the video goes first and the mark last, so this one was already settled
            return self.F.forget(i, t)
        path, final = self.paths(i, r); d = os.path.dirname(path)
        self.db(lambda c: c.execute("INSERT INTO files (id, size, mtime_ns, token) VALUES (%s, %s, 0, %s) ON CONFLICT DO NOTHING", (i, r["old_bytes"], t)))
        row = self.rows("id = %s", i)[0]; f = dict(row, token=t); mine = row["token"] == t or row["token"] is None and fit(r)
        n, video, b = r.get("placed", 0) + 1, self.F.video(i, t), self.F.staged(i, t); renamed = False
        while True:
            old = new = False
            if os.path.isdir(d) and self.F.inside(path):
                sha, seen = again(self.content, path); old = sha == r["sha_old"]; q, there = (sha, seen) if final == path else again(self.content, final); new = q == r["sha_new"]
            else:
                self.F.mounted()
            if new and not old:
                if there["size"] != r["new_bytes"]:
                    raise Stop(f"{i}-{t}: the note next to the staged copy is damaged, the copy is kept")
                r = dict(r, published=round(time.time())); self.F.record(r); swap._step("fleet-recorded")
                return self.end(f, "done", note, token=t, result=r, size=r["new_bytes"], here=True, mtime_ns=there["mtime_ns"], ino=number(there["ino"]))
            if new or not old:
                self.end(f, "attention", "neither the original nor the checked file is in its place, the staged copy is kept", token=t, result=r)
                raise Stop(f"{i}-{t} needs a look")
            if video and not renamed:   # from here on nobody can start with it who was cut off before
                os.rename(video, f"{b}.{n}"); swap._sync_dir(self.F.files); swap._step("fleet-taken-back"); r = dict(r, placed=n); save(b + ".json", json.dumps(r))
            renamed = True
            if any(q.get("original") == path for q in self.journal.open_jobs()):   # somebody did right before that, and finishes or is finished first
                return
            try:
                if again(swap.identity, path) == seen:
                    break
            except (FileNotFoundError, NotADirectoryError):
                pass   # somebody was done with it before the video got its new name, so everything is different now
        if not mine or n >= TRIES:
            return self.end(f, "failed", note or "could not be swapped", was=row["token"]) if mine else self.F.forget(i, t)
        self.end(f, "ready", note or "interrupted", self.x.pause * 20 if note else 0, was=row["token"], token=t, result=r)
        with contextlib.suppress(FileNotFoundError):
            os.unlink(b + ".swap")

    def tidy(self):
        """Videos without a mark never went near the library. Those the database forgot are used if they still fit, the rest goes."""
        for i, t in self.F.all():
            if self.F.marked(i, t):
                continue
            q = self.rows("id = %s", i); r = self.F.note(i, t)
            if q and q[0]["token"] == t and q[0]["state"] in ("working", *HELD) or not q and r:   # still in use, or the database is older than the video
                continue
            if r and fit(r) and q[0]["state"] == "queued" and self.holds(self.F.path(i), r["sha_old"]):
                self.db(lambda c: move(c, i, "ready", "found in the staging folder", token=t, result=r) if c.execute("SELECT 1 FROM files WHERE id = %s AND state = 'queued' FOR UPDATE", (i,)).fetchone() else None); continue
            self.F.forget(i, t)

    def rows(self, where, *a):
        return self.db(lambda c: c.execute(f"SELECT * FROM files WHERE {where}", a).fetchall())

    def ready(self, now=False, held=False):
        """What may be swapped, the oldest first. With --only nothing but these results. now: only the next one. held: also what has to wait or was rated not good by a person, with held = true."""
        why = f"({BAD if self.rated else 'false'} OR coalesce((SELECT ended FROM runs r WHERE r.token = files.token), changed) > now() - %s * interval '1 day')"
        return self.db(lambda c: c.execute(f"SELECT * FROM (SELECT *, {why} AS held FROM files WHERE state = 'ready' AND (%s::text[] = '{{}}' OR id || '-' || token = ANY(%s))) f WHERE (%s OR NOT held) {'AND not_before <= now()' * now} ORDER BY changed {'LIMIT 1' * now}", (self.x.wait, self.x.only, self.x.only, held)).fetchall())

    def run(self):
        x, F = self.x, self.F; farm = F.farm(); self.db(lambda c: setup(c, farm, change=x.replace))
        self.rated = self.db(lambda c: c.execute("SELECT to_regclass('verdicts') IS NOT NULL AS ok").fetchone()["ok"])   # a dry run leaves older tables as they are
        if not x.replace:
            Q = self.ready(held=True); R, H = ([f for f in Q if f["held"] == k] for k in (False, True)); bad = 0; open_ = sum(F.marked(*q) for q in F.all()); n = max(len(R), len(set(x.only)) - len(H)); stopped = os.path.exists(F.stop)
            for f in R:
                if F.marked(f["id"], f["token"]):
                    other = ("ready", "an interrupted swap has to be finished first")
                else:
                    other = again(self.look, f)[1] or f["not_before"].timestamp() > time.time() and ("ready", "a try went wrong a short time ago")
                bad += bool(other); say(f["id"], f"would become {' '.join(other[:2])}" if other else "would replace")
            print(f"{open_} interrupted swaps would be finished first\n{len(R) - bad} of {n} could be swapped now, nothing was changed" + (f"\n{len(H)} are held back, rated not good or finished less than {x.wait:g} days ago" if H else "") + (f"\n{n - len(R)} are not waiting to be swapped" if n > len(R) else "") + ("\nThe publisher has stopped, see resume" if stopped else "")); return 3 if stopped or len(R) - bad < n or x.only and H else 0
        with open(os.path.join(F.root, "publisher.lock"), "a") as lock:   # holds as long as this process lives, also without the database
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB); ok = self.db(lambda c: c.execute("SELECT pg_try_advisory_lock(%s) AS ok", (LOCK,)).fetchone()["ok"])
            except BlockingIOError:
                ok = False
            if not ok:
                print("another publisher is running", file=sys.stderr); return 5
            try:
                if os.path.exists(F.stop):
                    raise Stop(open(F.stop).read())
                return self.loop()
            except Exception as e:
                if not isinstance(e, Stop) and not storage(e):
                    raise
                if not os.path.exists(F.stop):
                    with contextlib.suppress(OSError):
                        save(F.stop, clean(str(e) if isinstance(e, Stop) else "storage trouble: " + swap._why(e), F.library))
                with contextlib.suppress(Exception):
                    self.db(lambda c: alive(c, f"{socket.gethostname()}-{os.getpid()}", "publisher", "stopped", why=clean(str(e), F.library)))
                print("stopped, nothing more is published until somebody has looked and runs resume:", clean(str(e) if isinstance(e, Stop) else swap._why(e), F.library), file=sys.stderr); return 4

    def loop(self):
        me = f"{socket.gethostname()}-{os.getpid()}"; x, F = self.x, self.F; self.journal = swap.Journal(os.path.join(F.root, "journal")); tidied = recovered = 0
        R = F.records(); known = {q["token"] for q in self.db(lambda c: c.execute("SELECT token FROM published").fetchall())}
        self.db(lambda c: [add(c, r) for t, r in R.items() if t not in known])   # after the database was lost
        for f in self.rows("state = 'publishing'"):
            if not F.marked(f["id"], f["token"]):
                self.end(f, "ready", "interrupted")
        while True:
            F.mounted(); jobs = self.journal.open_jobs(); space = {k: shutil.disk_usage(v).free for k, v in (("staging_free", F.root), ("library_free", F.library))}
            self.db(lambda c: alive(c, me, "publisher", "running", **space))
            for j in jobs:
                if j.get("broken") or not j["original"].startswith(F.library + "/") or not F.inside(j["original"]):
                    raise Stop("a journal entry is unreadable or leads out of the library")
            if jobs or time.time() - recovered > 3600:
                for k, v in swap.recover(self.journal).items():
                    if str(v).startswith("unresolved"):
                        say(k[:16], clean(v, F.library))
                        if "Storage" in v or "Input/output error" in v:
                            raise Stop(f"storage trouble: {v}")
                self.quiet(); recovered = time.time(); jobs = self.journal.open_jobs()
            busy = {j["original"] for j in jobs}   # not settled yet, or a player still has the original open
            for i, t in F.all():
                if F.marked(i, t) and F.path(i) not in busy:
                    self.conclude(i, t)
            if time.time() - tidied > 3600 or x.once:
                self.tidy(); tidied = time.time()
            f = next(iter(self.ready(now=True)), None)
            if f is None:
                if x.once:
                    return 0
                time.sleep(x.pause); continue
            self.place(f)


def resume(x):
    F = Folder(x.staging, x.library); farm = F.farm(); db = DB(); db(lambda c: setup(c, farm))
    with open(os.path.join(F.root, "publisher.lock"), "a") as lock:   # nobody may start or stop meanwhile
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("a publisher is running, so it has not stopped", file=sys.stderr); return 5
        if x.discard:
            i, t = x.discard.split("-")
            if not os.path.exists(F.stop) or not F.marked(i, t):
                print("the publisher has not stopped, or not because of this one", file=sys.stderr); return 2
            has = in_library(F, i, t); here = lambda: has and unchanged(*has)
            db(lambda c: c.execute("SELECT 1 FROM files WHERE id = %s AND token = %s FOR UPDATE", (i, t)).fetchone() and here() and move(c, i, "skipped", "settled by hand", token=None))
            if not here():   # again, the last thing before the copy goes
                print("the library does not have this video, so the staged copy may be the last one. Put a copy of it back first", file=sys.stderr); return 2
            F.forget(i, t)
        with contextlib.suppress(FileNotFoundError):
            os.unlink(F.stop)
    return 0


def unchanged(path, known=None):
    """What identifies this file, None if it is empty, no file or not the known one any more."""
    with contextlib.suppress(FileNotFoundError):
        s = swap.fresh(path); k = swap.identity(path)
        return k if s and stat.S_ISREG(s.st_mode) and s.st_size and known in (None, k) else None


def in_library(F, i, t):
    """(path, identity) of a file that the library has for this video: the original, the new one or what a person put there. None if there is nothing."""
    p, r, video = F.path(i), F.note(i, t), F.video(i, t)
    if not os.path.isdir(os.path.dirname(p)) or not F.inside(p):
        return None
    for q in (p, *([M.final_name(p, r["target"])] if r else [])):
        if k := unchanged(q):
            return q, k
    if r or not video:
        return None
    want = swap.sha256(video, drop_cache=True)   # without the note a file with a similar name may be any other video
    for q in (M.final_name(p, x) for x in ("mp4", "mkv")):
        with contextlib.suppress(FileNotFoundError):   # it may go away while it is read
            if (k := unchanged(q)) and swap.sha256(q, drop_cache=True) == want:
                return q, k
    return None


# ---------------------------------------------------------------- the rest

def status(x):
    def q(c):
        return (c.execute("SELECT state, count(*) AS n, sum(size)::float AS size FROM files WHERE here GROUP BY state ORDER BY state").fetchall(),
                c.execute("SELECT count(*) AS n, coalesce(sum(old_bytes), 0)::float AS old, coalesce(sum(new_bytes), 0)::float AS new FROM published").fetchone(),
                c.execute("SELECT node, id, step, share, detail, now() - started AS age, now() - seen AS quiet FROM runs WHERE ended IS NULL ORDER BY started").fetchall(),
                c.execute("SELECT state, regexp_replace(reason, '[0-9.]+', 'N', 'g') AS why, count(*) AS n FROM files WHERE here AND state IN ('skipped', 'failed', 'error', 'attention') GROUP BY 1, 2 ORDER BY 3 DESC LIMIT 20").fetchall(),
                c.execute("SELECT now() - at AS age FROM scans ORDER BY at DESC LIMIT 1").fetchone())
    a, p, w, b, z = DB()(q); age = lambda t: str(t).split(".")[0]
    for r in a:
        print(f"{r['state']:11}{r['n']:7}{r['size'] / 1e12:9.2f} TB")
    print(f"replaced {p['n']} files, {p['old'] / 1e12:.2f} TB became {p['new'] / 1e12:.2f} TB" + (f", {1 - p['new'] / p['old']:.0%} saved" if p["n"] else "") + (f". Last scan {age(z['age'])} ago" if z else ""))
    for r in w:
        print(f"  {r['node']} {r['id']} {r['step'] or 'starting'}" + (f" {r['share']:.0%}" if r["share"] is not None else "") + f" {r['detail'] or ''} for {age(r['age'])}, last sign of life {age(r['quiet'])} ago")
    for r in b:
        print(f"{r['n']:7}  {r['state']}: {r['why']}")
    return 0


def requeue(x):
    if x.state not in ("skipped", "failed", "error") and not (x.state == "ready" and x.old_rules):
        print("only skipped, failed or error, or ready with --old-rules", file=sys.stderr); return 2
    def q(c):
        if x.state == "ready":   # only what the publisher would not take any more. The staged copies stay until it tidies up
            R = c.execute("SELECT id FROM files WHERE state = 'ready' AND coalesce(reason, '') LIKE %s AND (result->>'rules')::int < %s FOR UPDATE", (x.reason, job.RULES_FROM)).fetchall()
        else:
            R = c.execute("SELECT id FROM files WHERE state = %s AND reason LIKE %s AND (NOT %s OR rules IS DISTINCT FROM %s) FOR UPDATE", (x.state, x.reason, x.old_rules, job.RULES)).fetchall()
        for r in R:
            move(c, r["id"], "queued", "again", tries=0, token=None)
        return len(R)
    print(DB()(q), "files"); return 0


def token_of(s):
    if not re.fullmatch("[0-9a-f]{16}-[0-9a-f]{16}", s):
        raise argparse.ArgumentTypeError("an id and a token are needed, like in the names of the staged videos")
    return s


def days(s):
    if not 0 <= float(s) < 1000:   # also refuses nan
        raise ValueError
    return float(s)


def main():
    A = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter); S = A.add_subparsers(dest="do", required=True)
    P = {k: S.add_parser(k) for k in ("scan", "work", "publish", "resume", "status", "requeue")}
    for k in ("scan", "work", "publish", "resume"):
        P[k].add_argument("--library", required=True); P[k].add_argument("--staging", required=True)
    for k in ("scan", "work"):
        P[k].add_argument("--min-size", type=int, default=job.Rules.min_size)
    for k in ("work", "publish"):
        P[k].add_argument("--once", action="store_true", help="stop when nothing is left to do"); P[k].add_argument("--pause", type=float, default=30)
    P["work"].add_argument("--limit", type=int, default=0, help="stop after this many files")
    P["work"].add_argument("--work", required=True, help="scratch folder on a local disk"); P["work"].add_argument("--simple", action="store_true", help="only plain MP4 files with H.264 and one AAC track")
    P["work"].add_argument("--max-staged", type=float, default=500, help="GB of results that may wait for the publisher")
    P["publish"].add_argument("--replace", action="store_true", help="really replace originals, without this it only says what it would do")
    P["publish"].add_argument("--only", type=token_of, nargs="+", default=[], metavar="ID-TOKEN", help="replace nothing but these results")
    P["publish"].add_argument("--wait", type=days, default=0, metavar="DAYS", help="replace a video only this long after it was finished, so that somebody can still say no")
    P["resume"].add_argument("--discard", type=token_of, metavar="ID-TOKEN", help="the library is fine as it is now, delete the staged copy")
    P["requeue"].add_argument("state"); P["requeue"].add_argument("reason", nargs="?", default="%", help="SQL LIKE pattern"); P["requeue"].add_argument("--old-rules", action="store_true", help="only files that older rules decided about")
    for k in ("scan", "work", "publish"):
        P[k].add_argument("--settle", type=float, default=24, help="hours nobody may have touched a file before anything happens to it")
    x = A.parse_args()
    try:
        return Publisher(x).run() if x.do == "publish" else globals()[x.do](x)
    except Exception as e:   # Python would print the name of the file
        print(" < ".join(f"{os.path.basename(q.filename)}:{q.lineno}" for q in reversed(traceback.extract_tb(e.__traceback__))), clean(swap._why(e), os.path.abspath(getattr(x, "library", "/nowhere"))), file=sys.stderr); return 1


if __name__ == "__main__":
    sys.exit(main())
