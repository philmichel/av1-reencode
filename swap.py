"""Put a verified new file in place of an original without ever losing data.

Knows nothing about video. Rules:
- nothing is ever overwritten, and nothing is deleted under its public name. A file that has to go is first renamed to a private name and looked at again. If it is not the expected one after all, it goes back
- the original is only deleted while the new file, read back and hashed, has its public name
- the new file keeps a second, hidden name until the end, so it can come back if somebody deletes the visible one at a bad moment
- the journal entry is written before anything else. After that every step starts with a new look at the server, so it does not matter who made the step before, or whether a crash, a lost lock or a suspended machine lies in between
- one job per folder at a time, across all machines that share the journal
- when the server cannot confirm that a change is safely stored, everything stops there. Nothing is deleted after that until a later run has looked at it again
- a new file whose content is not the one that was checked belongs to somebody else and is never deleted
- decisions rest on what the server says now, never on an error code alone (an NFS rename can succeed and still report failure) and never on cached names or attributes
"""
import contextlib, errno, fcntl, hashlib, json, mmap, os, random, stat, time, uuid

PREFIX = ".av1-reencode-"
BUF = 8 << 20


class SwapError(Exception):
    """Nothing was replaced, the original is intact."""


class Unresolved(Exception):
    """Cannot be settled now. Nothing more is touched and the job stays in the journal for the next try."""


class Storage(Unresolved):
    """The server reported that something could not be stored. Trying again proves nothing, somebody should look first."""


BROKEN = (errno.EIO, errno.ENOSPC, errno.EDQUOT, errno.EROFS, errno.ETIMEDOUT, errno.ENODEV, errno.ENXIO)   # trouble with the storage itself, not with this one file


def _step(name):
    if os.environ.get("AV1_REENCODE_CRASH_AT") == name:
        os._exit(77)


def fresh(path):
    """Status straight from the server, None if there is nothing. NFS may answer a plain stat from memory for up to a minute. Opening the folder and then the file makes it ask."""
    d = os.open(os.path.dirname(path) or ".", os.O_RDONLY | os.O_DIRECTORY)
    try:
        n = os.path.basename(path)
        try:
            fd = os.open(n, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=d)
        except FileNotFoundError:
            return None
        except OSError as e:
            if e.errno in (errno.ELOOP, errno.EACCES, errno.EPERM, errno.ENXIO):
                return os.stat(n, dir_fd=d, follow_symlinks=False)
            raise
        try:
            return os.fstat(fd)
        finally:
            os.close(fd)
    finally:
        os.close(d)


def fresh_folder(d):
    fd = os.open(d, os.O_RDONLY | os.O_DIRECTORY)
    try:
        return os.fstat(fd)
    finally:
        os.close(fd)


def identity(path):
    s = fresh(path)
    if s is None:
        raise FileNotFoundError(errno.ENOENT, "gone", path)
    return dict(ino=s.st_ino, size=s.st_size, mtime_ns=s.st_mtime_ns, ctime_ns=s.st_ctime_ns)


def sha256(path, drop_cache=False):
    """drop_cache reads from the disk or the server again, not from this machine's memory."""
    h, fd = hashlib.sha256(), None
    if drop_cache:
        with contextlib.suppress(OSError):   # some filesystems have no direct reads
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECT)
    if fd is None:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        if drop_cache:
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
    try:
        with mmap.mmap(-1, BUF) as b, memoryview(b) as v:   # direct reads need memory that starts at a page
            while n := os.readv(fd, [v]):
                h.update(v[:n])
    finally:
        os.close(fd)
    return h.hexdigest()


def _sync_dir(d):
    _sync(d, os.O_DIRECTORY)


def _sync(path, flags=0):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _confirm(d):
    """The changes in this folder are safely stored, or nothing more happens. The system reports such an error only once, so trying again proves nothing."""
    try:
        _sync_dir(d)
    except OSError as e:
        raise Storage(f"the server could not confirm a change: {_why(e)}") from e


def _why(e):
    """Without the file name that Python adds."""
    return f"{type(e).__name__}: {e.strerror if isinstance(e, OSError) else e}"


class Journal:
    """One JSON file per job, written once. Its ending says what was decided: .json nothing yet, .removing the original is moved away, .removed it is deleted, no way back, .undoing the new file goes.
    Only a rename changes the ending, so two workers can never decide differently. Finished jobs move to done/. All workers on a library must share it."""

    FROM = {"removing": ["json"], "removed": ["removing"], "undoing": ["json", "removing"]}
    NEEDED = {"id", "original", "final", "expect", "new_sha", "new_size", "mode", "atime_ns", "dir_ino", "dir_atime_ns", "dir_mtime_ns", "names"}

    def __init__(self, directory):
        self.trouble = []   # storage errors that went away by themselves. The swap was brought to a clean end, but somebody should know
        self.dir, self.done, self.locks = directory, os.path.join(directory, "done"), os.path.join(directory, "locks")
        os.makedirs(self.done, exist_ok=True)
        os.makedirs(self.locks, exist_ok=True)

    def _path(self, job, end):
        return os.path.join(self.dir, f"{job['id']}.{end}")

    def write(self, job, state=None):
        d = self.done if state else self.dir
        p = os.path.join(d, job["id"] + ".json")
        t = f"{p}.{uuid.uuid4().hex}.tmp"
        with open(t, "w") as f:
            json.dump(dict(job, state=state or "open"), f, indent=1)
            f.flush()
            os.fsync(f.fileno())
        try:
            os.rename(t, p)
        except FileNotFoundError:   # a server that crashed after the rename is asked once more and does not find the old name
            if fresh(p) is None:
                raise
        _sync_dir(d)

    def close(self, job, state):
        if self.status(job) != state:
            self.write(job, state)
        for x in ("json", *self.FROM):
            with contextlib.suppress(FileNotFoundError):
                os.unlink(self._path(job, x))
        return state

    def status(self, job):
        """done, undone, undoing, removed, removing, open, or None if there is no entry"""
        for _ in range(2):   # it can be renamed while this looks
            p = os.path.join(self.done, job["id"] + ".json")
            if fresh(p) is not None:
                with open(p) as f:
                    return json.load(f)["state"]
            for x in ("undoing", "removed", "removing", "json"):
                if fresh(self._path(job, x)) is not None:
                    return "open" if x == "json" else x
        return None

    def claim(self, job, what):
        """Decide. True if the decision holds, no matter who made it."""
        for x in self.FROM[what]:
            with contextlib.suppress(FileNotFoundError):
                os.rename(self._path(job, x), self._path(job, what))
        _confirm(self.dir)
        return self.status(job) == what

    def _read(self, p):
        with open(p) as f:
            job = json.load(f)
        return job if isinstance(job, dict) and self.NEEDED <= job.keys() else None

    def open_jobs(self):
        out = {}
        fresh_folder(self.dir)
        for n in sorted(os.listdir(self.dir)):
            i, _, end = n.rpartition(".")
            if end in ("json", *self.FROM):
                try:
                    out[i] = self._read(os.path.join(self.dir, n)) or dict(id=i, broken=True)
                except FileNotFoundError:
                    pass
                except (OSError, ValueError):
                    out[i] = dict(id=i, broken=True)
        return list(out.values())

    def finished(self, i):
        try:
            return self._read(os.path.join(self.done, i + ".json"))
        except (OSError, ValueError):
            return None

    @contextlib.contextmanager
    def folder(self, d, wait=1800):
        """Exclusive use of a library folder. With wait=0 it yields False when another worker has it."""
        fd = os.open(os.path.join(self.locks, str(fresh_folder(d).st_ino)), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            got, end = False, time.monotonic() + wait
            while not got:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)   # a blocking lock on NFS can sleep 30 s after the other side is done
                    got = True
                except BlockingIOError:
                    if not wait:
                        break
                    if time.monotonic() > end:
                        raise SwapError("another worker has been busy in this folder for too long")
                    time.sleep(random.uniform(.05, .4))
            yield got
        finally:
            os.close(fd)


def _names(d, *ours):
    """Fingerprint of everything else in the folder, to notice when a person changes something meanwhile."""
    fresh_folder(d)
    skip = {os.path.basename(p) for p in ours}
    return hashlib.sha256("\0".join(sorted(n for n in os.listdir(d) if n not in skip and not n.startswith((PREFIX, ".nfs")))).encode("utf-8", "surrogateescape")).hexdigest()


def _at(job, d):
    """The same job, in case the folder was renamed since."""
    return dict(job, original=os.path.join(d, os.path.basename(job["original"])), final=os.path.join(d, os.path.basename(job["final"])))


def settle_folder(d, journal):
    """Call with the folder lock held. Raises SwapError when an earlier job there cannot be settled yet."""
    ino = fresh_folder(d).st_ino
    here = {n[len(PREFIX):].split(".")[0] for n in os.listdir(d) if n.startswith(PREFIX)}
    # a folder can be renamed or replaced meanwhile. The number alone is not enough, other filesystems use the same ones
    jobs = [_at(j, d) for j in journal.open_jobs() if j.get("dir_ino") == ino and (os.path.dirname(j["original"]) == d or j["id"] in here)]
    for i in here - {j["id"] for j in jobs}:   # left by a worker that came back after its job was closed
        j = journal.finished(i)
        if j is None:   # one of the hidden files may be the only copy, so nobody works here until a person has looked
            raise SwapError(f"hidden files of a job without a readable journal entry: {i}")
        if j["dir_ino"] == ino:
            jobs.append(_at(j, d))
    for job in jobs:
        try:
            if _settle(job, journal) == "pending":
                raise SwapError("a file in this folder is still open somewhere, try again later")
        except (Unresolved, OSError) as e:
            raise SwapError(f"an earlier job in this folder is unresolved: {_why(e)}") from e


def ready(path, journal):
    """Ask before spending hours on a file: can its folder be worked on?"""
    d = os.path.dirname(os.path.abspath(path))
    with journal.folder(d):
        settle_folder(d, journal)


def replace(original, new_local, final, expect, new_sha, journal):
    """expect = identity(original) taken before it was copied for encoding. new_sha = hash of the output that passed all checks."""
    original, final = os.path.abspath(original), os.path.abspath(final)
    d = os.path.dirname(original)
    if os.path.dirname(final) != d:
        raise SwapError("the new file must stay in the same folder")
    with journal.folder(d):
        settle_folder(d, journal)
        return _replace(d, original, new_local, final, expect, new_sha, journal)


def _replace(d, original, new_local, final, expect, new_sha, journal):
    s = fresh(original)
    if s is None or not stat.S_ISREG(s.st_mode):
        raise SwapError("not a regular file")
    if s.st_nlink != 1:
        raise SwapError("the original has other hard links")
    if s.st_uid != os.geteuid() and not os.access(original, os.R_OK | os.W_OK):   # Linux then refuses to give it a second name, and it could not come back
        raise SwapError("the original is write-protected and belongs to another user")
    if identity(original) != expect:
        raise SwapError("the original changed since it was read")
    if final != original and fresh(final) is not None:
        raise SwapError("a file with the new name already exists")
    size = os.lstat(new_local).st_size
    if size == 0:
        raise SwapError("the new file is empty")
    ds = fresh_folder(d)
    try:
        os.utime(d, ns=(ds.st_atime_ns, ds.st_mtime_ns))
    except PermissionError as e:
        raise SwapError("the date of the folder could not be restored afterwards") from e
    job = dict(id=uuid.uuid4().hex, original=original, final=final, expect=expect, new_sha=new_sha, new_size=size, mode=stat.S_IMODE(s.st_mode), atime_ns=s.st_atime_ns,
               dir_ino=ds.st_ino, dir_atime_ns=ds.st_atime_ns, dir_mtime_ns=ds.st_mtime_ns, names=_names(d, original, final))
    journal.write(job)
    _step("journaled")
    error = None
    try:
        _stage(job, new_local)
        known = dict(ino=os.lstat(_hidden(job)).st_ino, good=True)
        _step("ready")
    except Exception as e:
        s = fresh(_hidden(job))
        error, known = e, dict(good=False, ino=s and s.st_ino, private=True)   # never had a name that people can see
    end, note = _settle(job, journal, known), known.get("note")
    if end == "undone":
        raise SwapError(f"undone: {error or note or 'the original changed meanwhile'}") from error
    return dict(job, end=end, **{k: known[k] for k in ("note", "date") if k in known})


def _hidden(job, kind="partial"):
    return os.path.join(os.path.dirname(job["original"]), f"{PREFIX}{job['id']}.{kind}")


def _stage(job, new_local):
    p = _hidden(job)
    out = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, job["mode"] | 0o200)
    try:
        with open(new_local, "rb") as f:
            _step("copying")
            while b := f.read(BUF):
                v = memoryview(b)
                while v:
                    v = v[os.write(out, v):]
        if stat.S_IMODE(os.fstat(out).st_mode) != job["mode"]:
            os.fchmod(out, job["mode"])
        os.fsync(out)
    finally:
        os.close(out)
    _step("copied")
    if os.lstat(p).st_size != job["new_size"] or sha256(p, drop_cache=True) != job["new_sha"]:
        raise SwapError("the copy on the target differs from the verified file")
    os.utime(p, ns=(job["atime_ns"], job["expect"]["mtime_ns"]))
    t = _hidden(job, f"{uuid.uuid4().hex[:8]}.new")   # can it get a second name here? Better to know before the original moves
    with contextlib.suppress(FileExistsError):   # nobody else knows this name, so a server that crashed after it made the link was asked again
        os.link(p, t)
    _step("tried")
    _remove(t)
    _sync_dir(os.path.dirname(p))
    _step("staged")


def _same(s, want):
    """Is this the original? Its number alone proves nothing, a filesystem gives it to the next file as soon as it is free."""
    return s is not None and (s.st_ino, s.st_size, s.st_mtime_ns) == (want["ino"], want["size"], want["mtime_ns"])


def _remove(path):
    with contextlib.suppress(FileNotFoundError):
        os.unlink(path)


def _take(job, public, kind):
    """Move a file out of the way under a private name nobody else uses. The next look decides what it was."""
    if fresh_folder(os.path.dirname(public)).st_ino != job["dir_ino"]:
        raise Unresolved(job["id"] + ": somebody exchanged the folder")
    p = _hidden(job, f"{uuid.uuid4().hex[:8]}.{kind}")
    try:
        os.rename(public, p)
    except OSError as e:
        if e.errno in BROKEN or fresh(p) is None:
            raise


def _show(path, public):
    """Give a hidden file a public name, the wanted one or the next free one."""
    ino = identity(path)["ino"]
    d, name = os.path.dirname(public), os.path.basename(public)
    for n in range(1, 100):
        stem, ext = os.path.splitext(name)
        while n > 1 and len(f"{stem} ({n}){ext}".encode("utf-8", "surrogateescape")) > 255:
            stem = stem[:-1]
        p = public if n == 1 else os.path.join(d, f"{stem} ({n}){ext}")
        with contextlib.suppress(FileExistsError):
            os.link(path, p)
        s = fresh(p)
        if s is not None and s.st_ino == ino:
            return p
    raise Unresolved("no free name left")


def _know(job):
    """After a crash: which inode is the new file, and is its content right? The hidden name goes last, so without it only the end of the job is missing."""
    for p in (_hidden(job), job["final"]):
        s = fresh(p)
        if s is not None:
            try:
                _sync(p)   # the crash may have come before this
            except OSError as e:
                raise Storage(f"the server could not confirm a file: {_why(e)}") from e
            good = s.st_size == job["new_size"] and sha256(p, drop_cache=True) == job["new_sha"]
            return dict(ino=s.st_ino, good=good) if good or p != job["final"] else dict(good=False)
    return dict(good=False)


def _settle(job, journal, known=None):
    """Finish or undo a job. Returns done, undone or pending (done, but the folder date has to be set once more)."""
    d = os.path.dirname(job["original"])
    if not os.path.isdir(d) or fresh_folder(d).st_ino != job["dir_ino"]:
        raise Unresolved(job["id"] + ": the folder is missing, moved or not mounted")
    end = journal.status(job)
    if end in ("done", "undone") and not any(n.startswith(PREFIX + job["id"]) for n in os.listdir(d)):
        return journal.close(job, end)
    if known is None:
        known = _know(job)
        _confirm(d)
    error = None
    for _ in range(40):
        try:
            end = _round(job, journal, known)
            if end:
                return end
            error = None
        except OSError as e:   # something moved between looking and doing, or the server refuses
            if e.errno in BROKEN:
                journal.trouble.append(_why(e))
            if error is not None:
                raise
            error = e
            time.sleep(.2)
    raise Unresolved(job["id"] + ": the files keep changing")


def _round(job, journal, known):
    """Look at everything, make one step. Returns the outcome once nothing is left to do."""
    d, status = os.path.dirname(job["original"]), journal.status(job)
    if status is None:
        raise Unresolved(job["id"] + ": the journal entry disappeared")
    same, ino, want = job["original"] == job["final"], known.get("ino"), job["expect"]
    number = lambda s: s and s.st_ino
    old, new = fresh(job["original"]), fresh(job["final"])
    fresh_folder(d)
    held = [os.path.join(d, n) for n in os.listdir(d) if n.startswith(f"{PREFIX}{job['id']}.") and n.endswith((".old", ".new"))]
    part = fresh(_hidden(job))
    if (number(old), number(new)) != (number(fresh(job["original"])), number(fresh(job["final"]))):
        return None   # somebody is moving things right now
    mine = new is not None and new.st_ino == ino
    if known["good"] and part is not None and part.st_nlink > 1 and (part.st_size, part.st_mtime_ns) != (job["new_size"], want["mtime_ns"]):
        known.update(good=False, note="somebody changed the new file")

    # files under a private name
    taken = None
    for p in held:
        s = fresh(p)
        if s is None:
            continue
        if _same(s, want):
            taken = p
            continue
        if s.st_ino != ino or not known.get("private") and (not known["good"] or not _same(old, want)):   # somebody else's, or the original is not there any more
            _show(p, job["original"] if p.endswith(".old") else job["final"])
        _step("undo-taken")
        _remove(p)
        _step("undo-final")
        return None
    if taken:
        if mine and known["good"] and not known.get("refused"):
            if status == "removing":
                journal.claim(job, "removed")
                _step("sealed")
            elif status in ("removed", "done"):
                try:
                    _remove(taken)
                    _step("unlinked")
                except PermissionError:
                    known.update(refused=True, note="not allowed to delete the original")
            else:
                known["refused"] = True
        elif same and new is None and part is not None and known["good"] and not known.get("refused"):
            try:
                os.link(_hidden(job), job["final"])
            except PermissionError:
                known.update(refused=True, note="not allowed to give the new file its name")
                return None
            _confirm(d)
            _step("placed")
        else:
            _show(taken, job["original"])
            _remove(taken)
            known.setdefault("note", "somebody changed the files meanwhile")
        return None

    # the original is gone, by us or by somebody else, and the new file is there
    removed = status in ("removed", "done")
    if mine and (same or old is None or removed):
        return _finish(job, journal, known, status)
    if removed:
        if part is not None and part.st_nlink == 1:
            known["note"] = "somebody removed the new file, it was put back"
            _show(_hidden(job), job["final"])
        elif not mine:
            known["note"] = "somebody moved or removed the new file since"
        return _finish(job, journal, known, status)

    # forward
    untouched = _same(old, want) and old.st_ctime_ns == want["ctime_ns"]
    if status in ("open", "removing") and untouched and known["good"] and not known.get("refused") and (same or mine or new is None and part is not None):
        if part is not None and part.st_nlink == 1:   # a crash can come before these
            if stat.S_IMODE(part.st_mode) != job["mode"]:
                os.chmod(_hidden(job), job["mode"])
            if part.st_mtime_ns != want["mtime_ns"]:
                os.utime(_hidden(job), ns=(job["atime_ns"], want["mtime_ns"]))
        if not same and new is None:
            try:
                os.link(_hidden(job), job["final"])
            except FileExistsError:
                pass
            except PermissionError:
                known.update(refused=True, note="not allowed to give the new file its name")
                return None
            _confirm(d)
            _step("linked")
        elif status == "open":
            _step("before-claim")
            journal.claim(job, "removing")
            _step("claimed")
        else:
            try:
                _take(job, job["original"], "old")
                _step("taken")
            except PermissionError:
                known.update(refused=True, note="not allowed to delete the original")
        return None

    # back: the original, or whatever somebody made of it, stays
    if status not in ("undoing", "undone"):
        if not journal.claim(job, "undoing") and journal.status(job) != "undone":
            raise Unresolved(job["id"] + ": another worker is finishing this job")
        _step("undo-claimed")
        return None
    if mine and _same(old, want):   # only while the original is really there
        if known["good"] and new.st_mtime_ns == want["mtime_ns"]:
            _take(job, job["final"], "new")
            return None
        known.setdefault("note", "the new file is not the one that was checked, it stays next to the original")
    if part is not None:
        _remove(_hidden(job))
        _step("undo-staged")
        return None   # look once more, a link that was on its way may have arrived
    if status != "undone" and (old is None or old.st_ino == want["ino"]):
        _dates(job, known)
    return journal.close(dict(job, **known), "undone")


def _finish(job, journal, known, status):
    _remove(_hidden(job))
    _step("unstaged")
    d = os.path.dirname(job["final"])
    _confirm(d)
    if status != "done":
        _dates(job, known)
    _step("dated")
    for n in os.listdir(d):   # a player still has the original open, the folder changes again when it is closed
        if n.startswith(".nfs") and (h := fresh(os.path.join(d, n))) and h.st_ino == job["expect"]["ino"] and time.time() - h.st_ctime < 86400:
            return "pending"
    return journal.close(dict(job, **known), "done")


def _dates(job, known):
    """Put the date of the folder back and look whether it is there. Otherwise the job stays open, the journal knows the date."""
    d = os.path.dirname(job["original"])
    for _ in range(5):
        if _names(d, job["original"], job["final"]) != job["names"]:
            known["date"] = "left alone, somebody added or removed other files"
            return
        try:
            os.utime(d, ns=(job["dir_atime_ns"], job["dir_mtime_ns"]))
        except PermissionError as e:
            raise Storage("not allowed to put the date of the folder back") from e
        if fresh_folder(d).st_mtime_ns == job["dir_mtime_ns"]:
            return
    raise Storage("the folder does not keep its date")


def _give_back(job, journal):
    """Somebody exchanged the folder in the very moment a file was moved out of the way, and then came a crash. A file of the other folder gets its name back."""
    d = os.path.dirname(job["original"])
    with contextlib.suppress(FileNotFoundError, NotADirectoryError):
        if fresh_folder(d).st_ino == job["dir_ino"]:
            return
        with journal.folder(d, wait=0) as mine:
            for n in os.listdir(d) if mine else ():
                if n.startswith(f"{PREFIX}{job['id']}.") and n.endswith((".old", ".new")):
                    p = os.path.join(d, n)
                    _show(p, job["original"] if n.endswith(".old") else job["final"])
                    _confirm(d)
                    _remove(p)


def _where(job):
    """The folder of a job, also when somebody renamed it since."""
    d = os.path.dirname(job["original"])
    with contextlib.suppress(OSError):
        if fresh_folder(d).st_ino == job["dir_ino"]:
            return d
    up = os.path.dirname(d)
    dev = fresh_folder(up).st_dev
    for n in os.listdir(up):
        with contextlib.suppress(OSError):
            s = fresh_folder(os.path.join(up, n))
            if s.st_ino == job["dir_ino"] and s.st_dev == dev:
                return os.path.join(up, n)
    raise Unresolved("the folder is missing, moved or not mounted")


def _late(journal, days=3):
    """Finished jobs whose hidden files are back: a worker that was cut off for long came back, made one step and died."""
    fresh_folder(journal.done)
    jobs = {}
    for n in os.listdir(journal.done):
        with contextlib.suppress(OSError):
            if n.endswith(".json") and time.time() - os.stat(os.path.join(journal.done, n)).st_mtime_ns / 1e9 < days * 86400 and (j := journal.finished(n[:-5])):
                jobs.setdefault(os.path.dirname(j["original"]), {})[j["id"]] = j
    for d, here in jobs.items():
        with contextlib.suppress(OSError):
            fresh_folder(d)
            for i in {n[len(PREFIX):].split(".")[0] for n in os.listdir(d) if n.startswith(PREFIX)} & here.keys():
                yield here[i]


def recover(journal):
    """Settle interrupted jobs, but never one that another worker is busy with. Returns {job id: outcome}. One bad job never stops the others, it stays in the journal."""
    out = {}
    for seen in [*journal.open_jobs(), *_late(journal)]:
        try:
            if seen.get("broken"):
                raise Unresolved("unreadable journal entry")
            _give_back(seen, journal)
            d = _where(seen)
            with journal.folder(d, wait=0) as mine:
                out[seen["id"]] = _settle(_at(seen, d), journal) if mine and journal.status(seen) else "settled elsewhere" if mine else "busy"
        except Exception as e:
            out[seen["id"]] = "unresolved: " + _why(e)
    return out
