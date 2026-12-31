"""A missing, broken or crashing tool: never the video's fault, nothing left in the work folder, the original untouched. Usage: test_tools.py DIR"""
import os, shutil, subprocess, sys
from concurrent.futures import ThreadPoolExecutor
W = os.path.abspath(sys.argv[1]); ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__))); sys.path.insert(0, ROOT)
import media as M, swap

RUN = """import os, sys; sys.path.insert(0, sys.argv[1]); import job, media as M; exec(os.environ.get("EVIL", ""))
try: job.process(sys.argv[2], sys.argv[3], job.Rules(min_size=0), lambda x: None); print("done")
except Exception as e: print(type(e).__name__, e)"""


def script(name, text):
    p = f"{W}/{name}"; open(p, "w").write("#!/bin/sh\n" + text); os.chmod(p, 0o755); return p


def one(case):
    name, env, want = case; d = f"{W}/{name.replace(' ', '-')}"; os.makedirs(d + "/w"); shutil.copyfile(f"{W}/video.mp4", d + "/video.mp4"); before = swap.sha256(d + "/video.mp4")
    r = subprocess.run([sys.executable, "-c", RUN, ROOT, d + "/video.mp4", d + "/w"], env={**os.environ, "AV1_REENCODE_PRESET": "8", **env}, capture_output=True, text=True, timeout=900)
    out = r.stdout.strip(); left = os.listdir(d + "/w"); ok = out.startswith(want) and not left and all(swap.sha256(f"{d}/{x}") == before for x in os.listdir(d) if x != "w") and (len(os.listdir(d)) == 2 or "deleted" in name)
    return ok, f"{'ok ' if ok else 'BAD'} {name:28} {out[:110]} {left or ''} {r.stderr[-200:] if not ok else ''}"


if __name__ == "__main__":
    shutil.rmtree(W, ignore_errors=True); os.makedirs(W + "/half")
    subprocess.run([os.environ.get("AV1_REENCODE_CLIPS", M.FF) + "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=640x360:r=25:d=64,gblur=sigma=2.5", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "3", "-pix_fmt", "yuv420p", W + "/video.mp4"], check=True)
    for n, text in (("half", None), ("noexec", None), ("kill", "kill -9 $$"), ("fail", "echo Error while encoding >&2; exit 1")):
        os.makedirs(f"{W}/{n}", exist_ok=True); os.symlink(M.FF + "ffprobe", f"{W}/{n}/ffprobe")
        if text:
            script(n + "/ffmpeg", f'case "$*" in *libsvtav1*) {text};; esac\nexec {M.FF}ffmpeg "$@"\n')
    open(W + "/noexec/ffmpeg", "w").write("no program")
    for n, text in (("late", "[in#0/mpeg @ 0x1] [warning] New audio stream with index 2 at pos:1 and DTS:20.5s"), ("error", "[h264 @ 0x1] [error] something is broken")):   # ffmpeg has several threads, one can speak in the middle of a line of another
        os.makedirs(f"{W}/{n}"); os.symlink(M.FF + "ffprobe", f"{W}/{n}/ffprobe"); script(n + "/ffmpeg", f"case \"$*\" in *showinfo*) {M.FF}ffmpeg \"$@\" 2>&1 | sed 's|^\\(.* n: *700 .* type:.\\)|\\1 {text}|' >&2; exit;; esac\nexec {M.FF}ffmpeg \"$@\"\n")
    guess = "[mpeg4 @ 0x1] low_delay flag set incorrectly, clearing it"
    for n, when, text in (("guess", "*-ss*libsvtav1*", guess + "\\n" + guess), ("guess-whole", "*framecrc*libsvtav1*|*libsvtav1*framecrc*", guess), ("guess-more", "*-ss*libsvtav1*", guess + "\\n[mpeg4 @ 0x1] something is broken"), ("guess-fails", "*-ss*libsvtav1*", guess)):
        os.makedirs(f"{W}/{n}"); os.symlink(M.FF + "ffprobe", f"{W}/{n}/ffprobe"); script(n + "/ffmpeg", f"case \"$*\" in {when}) printf '{text}\\n' >&2; touch {W}/{n}/used; {'exit 1' if n == 'guess-fails' else ':'};; esac\nexec {M.FF}ffmpeg \"$@\"\n")
    count = 'n=$(mktemp -u %s/calls.XXXXXX); touch "$n"; c=$(ls %s | grep -c calls)\n' % (W, W)
    # two calls at the same moment can both see 4, so the first one from the third on fails, and only that one
    C = [("no scoring tool", {"AV1_REENCODE_S2": W + "/none"}, "RuntimeError"), ("no ffmpeg at all", {"AV1_REENCODE_FFMPEG": W + "/none/"}, "RuntimeError"),
         ("ffprobe but no ffmpeg", {"AV1_REENCODE_FFMPEG": W + "/half/"}, "RuntimeError"), ("ffmpeg not executable", {"AV1_REENCODE_FFMPEG": W + "/noexec/"}, "RuntimeError"), ("encoder killed", {"AV1_REENCODE_FFMPEG": W + "/kill/"}, "RuntimeError"), ("encoder fails", {"AV1_REENCODE_FFMPEG": W + "/fail/"}, "Failed"),
         ("scoring fails at once", {"AV1_REENCODE_S2": script("s1", "exit 1\n")}, "Failed"), ("one of many scores fails", {"AV1_REENCODE_S2": script("s2", count + f'[ "$c" -ge 3 ] && mkdir {W}/failed 2> /dev/null && exit 1\nexec {M.S2} "$@"\n')}, "Failed"),
         ("scoring killed", {"AV1_REENCODE_S2": script("s3", "kill -9 $$\n")}, "RuntimeError"),
         ("harmless message in a sample", {"AV1_REENCODE_FFMPEG": W + "/guess/"}, "done"), ("same message in the whole video", {"AV1_REENCODE_FFMPEG": W + "/guess-whole/"}, "Failed encoding: [mpeg4"), ("more than the harmless message", {"AV1_REENCODE_FFMPEG": W + "/guess-more/"}, "Failed encoding: [mpeg4 @ 0x1] something"), ("harmless message, but it fails", {"AV1_REENCODE_FFMPEG": W + "/guess-fails/"}, "Failed encoding: [mpeg4"),
         ("late track in another line", {"AV1_REENCODE_FFMPEG": W + "/late/"}, "Skip a track that starts late"), ("error in another line", {"AV1_REENCODE_FFMPEG": W + "/error/"}, "Skip the original has playback errors")]
    after = "real = {f}\ndef f(p, *q):\n x = real(p, *q); {do}; return x\n{f} = f"   # what a person or the server does while the original is read
    for n, do, want in (("moved", "os.rename(p, os.path.dirname(p) + '/other.mp4')", "Skip the file is gone"), ("deleted", "os.unlink(p)", "Skip the file is gone"), ("stale", "raise OSError(116, 'Stale file handle')", "Skip changed while it was being read")):
        C += [(f"{n} while it is copied", {"EVIL": after.format(f="job.copy_hashed", do=do)}, want), (f"{n} while it is probed", {"EVIL": after.format(f="M.facts", do=do)}, want)]
    with ThreadPoolExecutor(5) as ex:
        R = list(ex.map(one, C))
    subprocess.run([M.FF + "ffmpeg", "-v", "error", "-stream_loop", "1", "-i", W + "/video.mp4", "-c", "copy", W + "/twice.mp4"], check=True)
    subprocess.run([M.FF + "ffmpeg", "-v", "error", "-i", W + "/video.mp4", "-c", "copy", "-movflags", "frag_keyframe", W + "/fragments.mp4"], check=True)
    def length(a, b):
        try: M.same_length(a, b); return "fine"
        except M.Failed as e: return str(e)
    b = bytearray(open(W + "/video.mp4", "rb").read()); k = b.index(b"mvhd") + 4; assert b[k] == 0; b[k + 16:k + 20] = (100 * int.from_bytes(b[k + 12:k + 16], "big")).to_bytes(4, "big"); open(W + "/says100.mp4", "wb").write(b)   # ffprobe still says 64
    R += [(length(W + "/video.mp4", W + "/video.mp4") == "fine", "a file is as long as itself")] + [(length(f"{W}/{a}.mp4", f"{W}/{b}.mp4").endswith(want), f"length: {want}") for a, b, want in (("video", "twice", "128 s instead of 64 s"), ("twice", "video", "64 s instead of 128 s"), ("says100", "video", "64 s instead of 100 s"))] + [(length(W + "/fragments.mp4", W + "/video.mp4") == "fine", "in fragments")]
    R += [(M.written_length(W + "/video.mp4") == 64 and M.written_length(W + "/guess/ffmpeg") is None and M.written_length(W + "/fragments.mp4") is None, "the length in the header")]
    R += [(os.path.exists(f"{W}/{n}/used"), f"the message of {n} was really said") for n in ("guess", "guess-whole", "guess-more", "guess-fails")]
    print("\n".join(m for _, m in R)); shutil.rmtree(W); sys.exit(not all(ok for ok, _ in R))
