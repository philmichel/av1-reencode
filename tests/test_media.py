"""Made-up clips through the whole pipeline: good ones must come out right, odd ones must be skipped, sabotaged results must be refused. Usage: test_media.py WORKDIR [name filter]"""
import os, re, resource, subprocess, sys, traceback, json, shutil, time
from concurrent.futures import ThreadPoolExecutor
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__)))); os.environ.setdefault("AV1_REENCODE_PRESET", "8"); os.environ.setdefault("AV1_REENCODE_LP", "2")   # presets from 10 on really break frames at a flash
import job, media as M, swap
W = os.path.abspath(sys.argv[1]); ONLY = sys.argv[2] if len(sys.argv) > 2 else ""
os.makedirs(W, exist_ok=True); R = job.Rules(min_size=0, score=42, score_min=38)   # the made-up clips are hard to encode, the search has its own test
CLIPS = os.environ.get("AV1_REENCODE_CLIPS", M.FF)   # makes the clips, the tested one may lack old encoders
def ff(*a, by=CLIPS): r = subprocess.run([by + "ffmpeg", "-v", "error", "-y", *map(str, a)], capture_output=True, text=True); assert r.returncode == 0, r.stderr[-500:]
V = lambda size="640x360", rate="25", d=64: ["-f", "lavfi", "-i", f"testsrc2=s={size}:r={rate}:d={d},gblur=sigma=2.5,format=yuv420p,drawbox=c=white:t=fill:enable='between(t,10,10.19)+between(t,50,50.19)'", "-f", "lavfi", "-i", f"sine=f=1000:r=48000:d={d},volume='if(between(t,10,10.2)+between(t,50,50.2),1,0.01)':eval=frame,asetnsamples=48"]
H = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "8", "-c:a", "aac", "-b:a", "128k"]
def srt(p): open(p, "w").write("1\n00:00:05,000 --> 00:00:08,000\nHello\n\n2\n00:00:20,000 --> 00:00:22,000\nWorld\n"); return p
def meta(p): open(p, "w").write(";FFMETADATA1\ntitle=A title\n[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=30000\ntitle=one\n[CHAPTER]\nTIMEBASE=1/1000\nSTART=30000\nEND=64000\ntitle=two\n"); return p
def whole(p): open(p, "w").write(";FFMETADATA1\n[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=120000\ntitle=all of it\n"); return p
GOOD = {
 "long.mp4": lambda o, d: ff(*V("854x480", d=590), *H, o),   # for the memory check at the end
 "chapters-long.mp4": lambda o, d: ff(*V(rate="10", d=120), "-i", whole(d + "/m"), *H, "-ar", "44100", "-map", "0", "-map", "1", "-map_chapters", "2", o),   # with this frame rate and sound, ffmpeg's own clock for the MP4 is so fine that a chapter of 95 seconds is too long
 "plain.mp4": lambda o, d: ff(*V(rate="30000/1001"), *H, o),
 "shape.mp4": lambda o, d: ff(*V("720x480"), *H, "-vf", "setsar=355/476", o),
 "rotated.mp4": lambda o, d: (ff(*V(), *H, d + "/r.mp4"), ff("-display_rotation:v:0", "90", "-i", d + "/r.mp4", "-map", "0", "-c", "copy", o)),
 "fullrange.mp4": lambda o, d: ff(*V(), *H, "-vf", "scale=in_range=limited:out_range=full,format=yuvj420p,setparams=range=pc:colorspace=smpte170m:color_primaries=smpte170m:color_trc=smpte170m", o),
 "last-stays.mp4": lambda o, d: (ff(*V(), *H, "-bf", "0", d + "/v.mp4"), ff("-i", d + "/v.mp4", "-c", "copy", "-bsf:v", "setts=duration=if(eq(N\\,1599)\\,0.92/TB\\,DURATION)", o)),
 "tagged709.m4v": lambda o, d: ff(*V("1280x720", "50"), *H, "-vf", "setparams=colorspace=bt709:color_primaries=bt709:color_trc=bt709", "-f", "mp4", o),
 "old.wmv": lambda o, d: ff(*V(), "-c:v", "wmv2", "-b:v", "6M", "-c:a", "wmav2", "-b:a", "128k", o),
 "old.avi": lambda o, d: ff(*V(), "-c:v", "mpeg4", "-q:v", "2", "-c:a", "libmp3lame", "-b:a", "128k", o),
 "old.mpg": lambda o, d: ff(*V(), "-c:v", "mpeg2video", "-q:v", "2", "-c:a", "mp2", "-b:a", "192k", o),
 "subs.mkv": lambda o, d: ff(*V(), "-i", srt(d + "/a.srt"), *H, "-map", "0", "-map", "1", "-map", "2", "-c:s", "srt", "-metadata:s:a:0", "language=ger", o),
 "stays.mkv": lambda o, d: ff(*V(), *H, "-c:a", "flac", o),
 "late-audio.mp4": lambda o, d: (ff(*V(), *H, d + "/l.mp4"), ff("-i", d + "/l.mp4", "-itsoffset", "0.52", "-i", d + "/l.mp4", "-map", "0:v", "-map", "1:a", "-c", "copy", o)),
 "late-video.mp4": lambda o, d: (ff(*V(), *H, d + "/l.mp4"), ff("-i", d + "/l.mp4", "-itsoffset", "0.52", "-i", d + "/l.mp4", "-map", "1:v", "-map", "0:a", "-c", "copy", o)),
 "chapters-two-audio.mp4": lambda o, d: ff(*V(), "-i", meta(d + "/m"), *H, "-map", "0", "-map", "1", "-map", "1", "-map_metadata", "2", "-map_chapters", "2", "-metadata:s:a:0", "language=eng", "-metadata:s:a:1", "language=fra", "-metadata", "creation_time=2012-03-04T05:06:07Z", o),
 "uneven.mp4": lambda o, d: ff(*V(), *H, "-vf", "select='not(mod(n,7))+gt(mod(n,50),20)'", "-fps_mode", "vfr", o),
 "gaps.avi": lambda o, d: ff(*V(), "-vf", "select='not(eq(mod(n,60),7))*not(between(n,400,460))'", "-fps_mode", "vfr", "-c:v", "mpeg4", "-q:v", "2", "-c:a", "libmp3lame", "-b:a", "128k", o),
 "uneven.wmv": lambda o, d: ff(*V(), "-vf", "select='not(eq(mod(n,9),7))'", "-fps_mode", "vfr", "-c:v", "wmv2", "-b:v", "6M", "-c:a", "wmav2", "-b:a", "128k", o),
 "offset-22k.wmv": lambda o, d: (ff(*V(), "-c:v", "wmv2", "-b:v", "6M", "-c:a", "wmav2", "-ar", "22050", "-ac", "1", d + "/o.wmv"), ff("-i", d + "/o.wmv", "-itsoffset", "0.7", "-i", d + "/o.wmv", "-map", "0:v", "-map", "1:a", "-c", "copy", o)),
 "sound-gap.wmv": lambda o, d: (ff(*V(), "-c:v", "wmv2", "-b:v", "6M", "-c:a", "wmav2", d + "/o.wmv"), ff("-i", d + "/o.wmv", "-c", "copy", "-bsf:a", "noise=drop='between(pts*tb,20,23)'", o)),
 "silent.mp4": lambda o, d: ff(*V(), *H, "-map", "0:v", o),
 "nothing-to-hear.mp4": lambda o, d: ff(*V(), "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo:d=64", *H, "-map", "0:v", "-map", "2:a", o),
 "one-tone-only.mp4": lambda o, d: ff(*V(), "-f", "lavfi", "-i", "sine=f=500:r=48000:d=64", *H, "-map", "0:v", "-map", "2:a", o),
 "second-track-silent.mkv": lambda o, d: ff(*V(), "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo:d=64", *H, "-c:a:0", "flac", "-map", "0:v", "-map", "1:a", "-map", "2:a", o),
 "offset.mpg": lambda o, d: (ff(*V(), "-c:v", "mpeg2video", "-q:v", "2", "-c:a", "mp2", d + "/o.mpg"), ff("-i", d + "/o.mpg", "-itsoffset", "0.4", "-i", d + "/o.mpg", "-map", "1:v", "-map", "0:a", "-c", "copy", o)),
 "offset.wmv": lambda o, d: (ff(*V(), "-c:v", "wmv2", "-b:v", "6M", "-c:a", "wmav2", d + "/o.wmv"), ff("-i", d + "/o.wmv", "-itsoffset", "0.4", "-i", d + "/o.wmv", "-map", "0:v", "-map", "1:a", "-c", "copy", o)),
}
def damaged(o, d):
    ff(*V(), *H, o); b = bytearray(open(o, "rb").read()); k = len(b) // 2; b[k:k + 200000] = os.urandom(200000); open(o, "wb").write(b)
def cut(o, d):
    ff(*V(d=130), *H, "-movflags", "+faststart", o); os.truncate(o, os.path.getsize(o) * 6 // 10)
SKIP = {
 "interlaced.mp4": (lambda o, d: ff(*V(rate="50"), *H, "-vf", "tinterlace=interleave_top,setfield=tff", "-flags", "+ildct+ilme", "-x264opts", "tff=1", o), "interlaced"),
 "interlaced-unflagged.mp4": (lambda o, d: ff(*V(rate="50"), *H, "-vf", "tinterlace=interleave_top,setfield=prog", o), "interlaced"),
 "hdr.mp4": (lambda o, d: ff(*V(), *H, "-vf", "setparams=color_trc=smpte2084:color_primaries=bt2020", o), "HDR"),
 "hevc.mp4": (lambda o, d: ff(*V(d=20), "-c:v", "libx265", "-preset", "ultrafast", "-x265-params", "log-level=none", o), "already"),
 "damaged.mp4": (damaged, "error|irregular"), "cut-short.mp4": (cut, "cut short"),
 "cover.mp4": (lambda o, d: (ff(*V(), *H, d + "/c.mp4"), ff("-f", "lavfi", "-i", "testsrc2=s=320x180:d=1", "-frames:v", "1", d + "/c.jpg"), ff("-i", d + "/c.mp4", "-i", d + "/c.jpg", "-map", "0", "-map", "1", "-c", "copy", "-disposition:v:1", "attached_pic", o)), "cover"),
 "clip_180_LR.mp4": (lambda o, d: ff(*V(d=20), *H, o), "VR"), "taken.wmv": (lambda o, d: (ff(*V(d=20), "-c:v", "wmv2", "-c:a", "wmav2", o), open(o[:-3] + "mp4", "w").write("x")), "already exists"),
 "lean.mp4": (lambda o, d: ff(*V(), "-c:v", "libx264", "-preset", "slow", "-crf", "38", "-c:a", "aac", o), "too little|lower CRF"),
}
A = lambda d=64, f=440: ["-f", "lavfi", "-i", f"sine=f={f}:r=48000:d={d},volume='0.2+0.8*gt(mod(t,1.7),0.8)':eval=frame"]
MPEG = ["-c:v", "mpeg2video", "-b:v", "9M", "-minrate", "9M", "-maxrate", "9M", "-bufsize", "2M"]
def cat(o, *parts): open(o, "wb").write(b"".join(open(p, "rb").read() for p in parts))
def late_track(o, d): ff(*V()[:4], "-itsoffset", "20", *A(40, 900), "-map", "0:v", "-map", "1:a", *MPEG, "-c:a", "mp2", o)
def second_late(o, d): ff(*V(), "-itsoffset", "20", *A(40, 900), "-map", "0:v", "-map", "1:a", "-map", "2:a", *MPEG, "-c:a", "mp2", o)
def captions(o, d):
    ff(*V()[:4], "-c:v", "libx264", "-preset", "veryfast", "-crf", "8", "-bf", "0", "-x264-params", "aud=1", "-f", "h264", d + "/v.h264"); text = [0x94, 0x20] * 2 + [0x94, 0x70] * 2 + [ord(c) for c in "HELLO THERE "] + [0x94, 0x2f] * 2; out = bytearray()
    par = lambda x: x | 0x80 if bin(x & 0x7f).count("1") % 2 == 0 else x & 0x7f
    for k, x in enumerate(y for y in re.split(b"(?=\0\0\0\1\x09)", open(d + "/v.h264", "rb").read()) if y):
        j = k * 2 % len(text); p = b"\xb5\x00\x31GA94\x03\x41\xff\xfc" + bytes([par(text[j]), par(text[j + 1])]) + b"\xff"; out += x[:6] + b"\0\0\0\1" + bytes([6, 4, len(p)]) + p + b"\x80" + x[6:]
    open(d + "/c.h264", "wb").write(out); ff("-fflags", "+genpts", "-r", "25", "-i", d + "/c.h264", "-c", "copy", o)
def aspect(o, d):
    for i, x in enumerate(("16/9", "4/3")): ff(*V("720x480", d=33)[:4], "-vf", f"setdar={x}", "-c:v", "mpeg2video", "-bf", "0", "-q:v", "3", f"{d}/{i}.m2v")
    cat(d + "/j.m2v", d + "/0.m2v", d + "/1.m2v"); ff("-fflags", "+genpts", "-r", "25", "-i", d + "/j.m2v", *A(66), "-c:v", "copy", "-c:a", "mp2", o)
def left_out(track, until=20, then=None, video=()):
    """the file tells players to stop this track after some of its 64 seconds, and then maybe to show nothing or the start again, so that the length stays the same"""
    def make(o, d):
        ff(*V(), *H, *video, d + "/o.mp4"); b = bytearray(open(d + "/o.mp4", "rb").read()); k = -1; num = lambda i, x=None: int.from_bytes(b[i:i + 4], "big") if x is None else b.__setitem__(slice(i, i + 4), x.to_bytes(4, "big"))
        for _ in range(track + 1): k = b.index(b"elst", k + 1)
        assert b[k + 4:k + 12] == bytes(7) + b"\1" and b.index(b"mdat") < k; whole = num(k + 12); part = whole * until // 64; num(k + 12, part)
        if then:
            num(k + 8, 2); b[k + 24:k + 24] = (whole - part).to_bytes(4, "big") + (b"\xff" * 4 if then == "nothing" else b[k + 16:k + 20]) + b"\0\1\0\0"
            for box in (b"elst", b"edts", b"trak", b"moov"): q = b.rindex(box, 0, k + 4) - 4; num(q, num(q) + 12)
        open(o, "wb").write(b)
    return make
def longer(o, d, last=None):
    """the file tells players to show the picture twice, or its last picture has minutes that it tells players to leave out. The length it gives stays the same"""
    ff(*V(), *H, "-bf", "0", d + "/v.mp4"); ff("-i", d + "/v.mp4", "-c", "copy", *(["-bsf:v", f"setts=duration=if(eq(N\\,1599)\\,{last}/TB\\,DURATION)"] if last else []), d + "/o.mp4")
    b = bytearray(open(d + "/o.mp4", "rb").read()); k = b.index(b"elst"); num = lambda i, x=None: int.from_bytes(b[i:i + 4], "big") if x is None else b.__setitem__(slice(i, i + 4), x.to_bytes(4, "big")); assert num(k + 8) == 1 and b.index(b"mdat") < k
    if last: num(k + 12, round(num(k + 12) * 64 / (63.96 + last)))
    else:
        num(k + 8, 2); b[k + 24:k + 24] = b[k + 12:k + 24]
        for box in (b"elst", b"edts", b"trak", b"moov"): q = b.rindex(box, 0, k + 4) - 4; num(q, num(q) + 12)
    open(o, "wb").write(b)
def by_play_time(o, d):
    """no edit lists, and the sound is played two pictures after its decode time, like the first picture. ffmpeg reads such files but does not write them"""
    ff(*V(), *H, "-ar", "44100", "-use_editlist", "0", d + "/o.mp4"); b = bytearray(open(d + "/o.mp4", "rb").read()); k = b.rindex(b"stts") - 4; z = b.index(b"stsz", k); assert b.index(b"mdat") < b.index(b"moov") < k
    b[k:k] = (24).to_bytes(4, "big") + b"ctts" + bytes(7) + b"\1" + b[z + 12:z + 16] + (3528).to_bytes(4, "big")
    for box in (b"stbl", b"minf", b"mdia", b"trak", b"moov"): q = b.rindex(box, 0, k) - 4; b[q:q + 4] = (int.from_bytes(b[q:q + 4], "big") + 24).to_bytes(4, "big")
    open(o, "wb").write(b)
def size(o, d):
    for i, x in enumerate(("640x360", "480x360")): ff(*V(x, d=33)[:4], "-c:v", "libx264", "-preset", "veryfast", "-crf", "8", "-bf", "0", f"{d}/{i}.h264")
    cat(d + "/j.h264", d + "/0.h264", d + "/1.h264"); ff("-fflags", "+genpts", "-r", "25", "-i", d + "/j.h264", *A(66), "-c:v", "copy", "-c:a", "aac", o)
def colours(o, d):
    for i, x in enumerate(("bt709", "smpte170m")): ff(*V(d=33)[:4], "-vf", f"setparams=colorspace={x}:color_primaries={x}:color_trc={x}", "-c:v", "libx264", "-preset", "veryfast", "-crf", "8", "-bf", "0", f"{d}/{i}.h264")
    cat(d + "/j.h264", d + "/0.h264", d + "/1.h264"); ff("-fflags", "+genpts", "-r", "25", "-i", d + "/j.h264", *A(66), "-c:v", "copy", "-c:a", "aac", o)
def jump(o, d):
    e = o[-3:].strip(".")
    for i in (0, 1): ff(*V(d=40), "-c:v", "mpeg2video", "-q:v", "3", "-c:a", "mp2", "-muxdelay", "0", "-output_ts_offset", i * 100, f"{d}/{i}.{e}")
    cat(o, f"{d}/0.{e}", f"{d}/1.{e}")
def partly(o, d):
    x = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "12", "-bf", "0"]
    ff(*V(d=92)[:4], *x, "-x264-params", "fake-interlaced=1", d + "/0.h264"); ff(*V(rate="50", d=38)[:4], "-vf", "tinterlace=interleave_top,setfield=tff", *x, "-flags", "+ildct+ilme", "-x264-params", "tff=1", d + "/1.h264"); ff(*V(d=70)[:4], *x, "-x264-params", "fake-interlaced=1", d + "/2.h264")
    cat(d + "/j.h264", *(f"{d}/{i}.h264" for i in (0, 1, 2))); ff("-fflags", "+genpts", "-r", "25", "-i", d + "/j.h264", *A(181), "-c:v", "copy", "-c:a", "aac", o)
def ordered(o, d):
    ff(*V(), "-i", meta(d + "/m"), *H, "-map", "0", "-map", "1", "-map_chapters", "2", o); b = open(o, "rb").read(); k = b.index(b"\x45\xb9"); open(o, "ab").write(b"\xec\x84\x45\xdd\x81\x01")   # the mark inside an unused block at the end
def ticker(o, d):   # a still picture with a moving line of text, interlaced: only the mark on the frames tells
    ff("-f", "lavfi", "-i", "testsrc2=s=640x360:r=50:d=62,gblur=sigma=2.5,select='eq(n,0)',loop=-1:1,setpts=N/50/TB,trim=end=62[b];testsrc2=s=640x30:r=50:d=62,scroll=h=0.02[t];[b][t]overlay=0:320,format=yuv420p,tinterlace=interleave_top,setfield=tff", *A(62), "-c:v", "mpeg4", "-q:v", "3", "-flags", "+ildct+ilme", "-c:a", "libmp3lame", o)
def short_parts(o, d):
    x = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "12", "-bf", "0"]; p = []
    for i in range(7):
        n = f"{d}/{i}.h264"; p.append(n)
        if i % 2: ff(*V(rate="50", d=4)[:4], "-vf", "tinterlace=interleave_top,setfield=tff", *x, "-flags", "+ildct+ilme", "-x264-params", "tff=1", n)
        else: ff(*V(d=40)[:4], *x, "-x264-params", "fake-interlaced=1", n)
    cat(d + "/j.h264", *p); ff("-fflags", "+genpts", "-r", "25", "-i", d + "/j.h264", *A(166), "-c:v", "copy", "-c:a", "aac", o)
SKIP |= {
 "ticker.avi": (ticker, "interlaced"), "short-interlaced-parts.mp4": (short_parts, "interlaced"),
 "held-last-picture.mp4": (lambda o, d: (ff(*V(d=62)[:4], "-c:v", "libx264", "-preset", "veryfast", "-crf", "8", "-bf", "0", d + "/v.mp4"), ff("-i", d + "/v.mp4", "-c", "copy", "-bsf:v", "setts=duration=if(eq(N\\,1549)\\,2.4/TB\\,DURATION)", o)), "last picture"),
 "held-last-picture.mkv": (lambda o, d: (ff(*V(d=62)[:4], "-c:v", "libx264", "-preset", "veryfast", "-crf", "8", "-bf", "0", d + "/v.mp4"), ff("-i", d + "/v.mp4", "-c", "copy", "-bsf:v", "setts=duration=if(eq(N\\,1549)\\,20/TB\\,DURATION)", o)), "last picture"),
 "late-track.mpg": (late_track, "starts late|cut short|no sound"), "second-track-late.mpg": (second_late, "starts late"), "captions.mp4": (captions, "(?i)caption"), "shape-changes.mpg": (aspect, "shape or size"), "size-changes.mkv": (size, "shape or size"), "size-changes.mp4": (size, "shape or size"),
 "clock-jump.ts": (jump, "hole|irregular|cut short"), "clock-jump.mpg": (jump, "hole|irregular|cut short"), "partly-interlaced.mp4": (partly, "interlaced"), "ordered.mkv": (ordered, "ordered"),
 "picture-left-out.mp4": (left_out(0), "part of the picture is .* not played"), "sound-left-out.mp4": (left_out(1), "part of the sound is .* not played"),
 "left-out-then-nothing.mp4": (left_out(1, 20, "nothing"), "part of the sound is .* not played"), "left-out-then-again.mp4": (left_out(1, 32, "again"), "part of the sound is .* not played"),
 "left-out-two-long-ones.mp4": (left_out(0, 60, video=("-vf", "select=lt(t\\,60)+not(mod(n\\,50))", "-fps_mode", "vfr")), "part of the picture is .* not played"), "left-out-other-name.avi": (left_out(0), "part of the picture is .* not played"),
 "played-twice.mp4": (longer, "longer than it says: 64 s announced, 128 s found"), "last-picture-too-long.mp4": (lambda o, d: longer(o, d, 300), "longer than it says: 64 s announced, 364 s found"),
 "last-picture-just-too-long.mp4": (lambda o, d: longer(o, d, 2.8), "longer than it says: 64 s announced, 67 s found"),
 "colours-change.mp4": (colours, "colours change"), "place.mp4": (lambda o, d: ff(*V(), *H, "-metadata", "location=+48.1000+011.5000/", o), "camera"),
 "p3.mp4": (lambda o, d: ff(*V(), *H, "-vf", "setparams=colorspace=bt709:color_primaries=smpte432:color_trc=bt709", o), "unusual colours"),
 "phone.mov": (lambda o, d: ff(*V(), *H, "-metadata", "com.apple.quicktime.make=Maker", "-metadata", "com.apple.quicktime.model=Phone", "-movflags", "use_metadata_tags", o), "camera"),
}
CUES = [(1, 3, "first"), (5, 12, "long sign on the wall"), (6, 8, "dialogue while the sign is up"), (20, 23, "top line"), (20, 23, "bottom line, same time"), (30, 32, "<i>italic</i> text"), (40, 43, "{\\an8}at the top"), (45, 46, "No"), (47, 48, "?"), (63, 66, "runs past the end")]
def two_subs(o, d):
    for n, c in (("a", CUES), ("b", CUES[:2])): open(f"{d}/{n}.srt", "w").write("\n".join(f"{i + 1}\n00:{x // 60:02}:{x % 60:02},000 --> 00:{y // 60:02}:{y % 60:02},000\n{z}\n" for i, (x, y, z) in enumerate(c)))
    ff(*V(), "-i", d + "/a.srt", "-i", d + "/b.srt", "-map", "0", "-map", "1", "-map", "2", "-map", "3", *H, "-c:s", "srt", "-metadata:s:s:0", "language=eng", "-metadata:s:s:1", "language=ger", "-disposition:s:1", "default+forced", o)
def shifted(make):
    return lambda o, d: (make(d + "/z.mkv", d), ff("-i", d + "/z.mkv", "-map", "0", "-c", "copy", "-output_ts_offset", "5", "-avoid_negative_ts", "disabled", o))
GOOD |= {"two-subs.mkv": two_subs, "all-late.mkv": shifted(two_subs), "chapters-late.mkv": shifted(lambda o, d: ff(*V(), "-i", meta(d + "/m"), *H, "-map", "0", "-map", "1", "-map_chapters", "2", o)),
 "last-picture-hardly-too-long.mp4": lambda o, d: longer(o, d, 2.5), "sound-by-play-time.mp4": by_play_time,
 "pcm.mov": lambda o, d: ff(*V(), *H[:-4], "-c:a", "pcm_s16le", o),
 "subs.mp4": lambda o, d: ff(*V(), "-i", srt(d + "/a.srt"), *H, "-map", "0", "-map", "1", "-map", "2", "-c:s", "mov_text", o)}
def extras(p):
    """subtitle lines and chapters, with times from the first picture on"""
    r = json.loads(subprocess.run([M.FF + "ffprobe", "-v", "error", "-show_streams", "-show_chapters", "-of", "json", p], capture_output=True, text=True).stdout); z = float(r["streams"][0]["start_time"]); out = [(c["tags"]["title"], *(round(max(0, float(c[k]) - z), 1) for k in ("start_time", "end_time"))) for c in r["chapters"]]
    for i in range(sum(s["codec_type"] == "subtitle" for s in r["streams"])):
        x = subprocess.run([M.FF + "ffmpeg", "-v", "error", "-copyts", "-i", p, "-map", f"0:s:{i}", "-f", "srt", "-"], capture_output=True, text=True).stdout; sec = lambda h, m, s: int(h) * 3600 + int(m) * 60 + float(s.replace(",", ".")) - z
        out += [(i, round(sec(*m[:3]), 1), round(sec(*m[3:6]), 1), m[6]) for m in re.findall(r"(\d+):(\d+):([\d,]+) --> (\d+):(\d+):([\d,]+)\n(.*?)\n\n", x, re.S)]
    return out
def sab(name):
    """returns a mux replacement that damages the result in one way"""
    real = job.mux
    def m(src, p, v, a, sub, tb, pts, hold, ivf, out, target):
        c = real(src, p, v, a, sub, tb, pts, hold, ivf, out, target); x = out + ".x." + target; e = ["-map", "0", "-c", "copy"]
        if name == "video stops early": ff("-t", "50", "-i", out, "-i", out, "-map", "0:v", "-map", "1:a", "-c", "copy", x)
        if name == "audio missing": ff("-i", out, "-map", "0:v", "-c", "copy", x)
        if name == "audio shifted": ff("-i", out, "-itsoffset", "0.2", "-i", out, "-map", "0:v", "-map", "1:a", "-c", "copy", x)
        if name == "audio cut": ff("-i", out, "-t", "40", "-i", out, "-map", "0:v", "-map", "1:a", "-c", "copy", x)
        if name == "sound drifts": ff("-i", out, "-map", "0:v", "-map", "0:a", "-c:v", "copy", "-af", "atempo=1.0009,apad=pad_dur=0.0576", "-c:a", "aac", x)
        if name == "sound late but labelled right": ff("-i", out, "-map", "0:v", "-map", "0:a", "-c:v", "copy", "-af", "adelay=60:all=1,atrim=end=64", "-c:a", "aac", x)
        if name == "first sound packet swapped":
            q = subprocess.run([M.FF + "ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", "packet=pos,size", "-of", "csv=p=0", out], capture_output=True, text=True).stdout.split(); n, k = map(int, q[0].split(",")[:2]); b = bytearray(open(out, "rb").read()); b[k + 20:k + 24] = bytes(z ^ 1 for z in b[k + 20:k + 24]); open(x, "wb").write(b)
        if name == "other sound in opposite channels": ff("-i", out, "-map", "0:v", "-map", "0:a", "-c:v", "copy", "-af", "areverse", "-c:a", "aac", "-b:a", "192k", x)
        if name == "another tone just as loud": ff("-i", out, "-f", "lavfi", "-i", "sine=f=2000:d=64", "-map", "0:v", "-map", "1:a", "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", x)
        if name == "one channel missing": ff("-i", out, "-map", "0:v", "-map", "0:a", "-c:v", "copy", "-af", "pan=mono|c0=c0", "-c:a", "aac", x)
        if name == "short subtitle lost": ff("-i", out, *e, "-bsf:s:0", "noise=drop=eq(size\\,2)", x)
        if name == "subtitle language changed": ff("-i", out, *e, "-metadata:s:s:1", "language=fra", x)
        if name == "last picture stays longer": ff("-i", out, *e, "-bsf:v", "setts=duration=if(eq(N\\,1599)\\,20/TB\\,DURATION)", x)
        if name == "subtitle flag changed": ff("-i", out, *e, "-disposition:s:1", "default", x)
        if name == "shape lost": ff("-i", out, *e, "-aspect", "4:3", x)
        if name == "rotation added": ff("-display_rotation:v:0", "90", "-i", out, *e, x)
        if name in ("green second", "colours turned", "wrong brightness", "five green frames", "one brighter frame", "frames repeated", "one frame late"):
            f = {"green second": "drawbox=c=green:t=fill:enable='between(t,30,31)'", "colours turned": "hue=h=180:enable='between(t,30.2,33.2)'", "wrong brightness": "eq=brightness=-0.12:enable='between(n,751,757)'", "one brighter frame": "eq=brightness=0.06:enable='eq(n,751)'", "five green frames": "drawbox=c=green:t=fill:enable='between(n,751,755)'", "frames repeated": "select='1',loop=25:25:750,trim=end_frame=1600,setpts=STARTPTS+N/25/TB", "one frame late": "loop=1:1:0,trim=end_frame=1600,setpts=STARTPTS+N/25/TB"}[name]
            ff("-i", out, "-map", "0:v", "-map", "0:a", "-vf", f, "-c:v", "libsvtav1", "-preset", "8", "-crf", "18", "-pix_fmt", "yuv420p10le", "-c:a", "copy", x, by=M.FF if "setpts" in f else CLIPS)   # the older one loses the frame rate there
        if name == "bytes flipped":
            b = bytearray(open(out, "rb").read()); k = len(b) // 2; b[k:k + 3000] = os.urandom(3000); open(x, "wb").write(b)
        if name == "chapters moved": ff("-i", out, "-i", meta(out + ".m").replace("\n", ""), *e, "-map_chapters", "1", x); os.unlink(out + ".m")
        if name == "damaged after the checks":
            rv = job.verify
            def v2(*k): y = rv(*k); b = bytearray(open(out, "rb").read()); b[len(b) // 2] ^= 1; open(out, "wb").write(b); return y
            job.verify = v2; return c
        os.replace(x, out); return c
    return m
PLAIN = lambda o, d: ff(*V(), "-c:v", "wmv2", "-b:v", "6M", "-c:a", "wmav2", "-b:a", "128k", "-f", "asf", o)
TONE = lambda o, d: ff(*V(), "-f", "lavfi", "-i", "sine=f=1000:d=64", "-map", "0:v", "-map", "2:a", "-c:v", "wmv2", "-b:v", "6M", "-c:a", "wmav2", "-b:a", "192k", o)
STEREO = lambda o, d: ff(*V(), "-af", "pan=stereo|c0=c0|c1=-1*c0", "-c:v", "wmv2", "-b:v", "6M", "-c:a", "wmav2", "-b:a", "192k", o)
SAB = ["another tone just as loud", "last picture stays longer", "other sound in opposite channels", "one channel missing", "short subtitle lost", "subtitle language changed", "subtitle flag changed", "one brighter frame", "damaged after the checks", "chapters moved", "colours turned", "wrong brightness", "five green frames", "first sound packet swapped", "sound drifts", "sound late but labelled right", "video stops early", "audio missing", "audio shifted", "audio cut", "shape lost", "rotation added", "green second", "frames repeated", "one frame late", "bytes flipped"]
def clock(p):
    """independent of the script: when each frame and the sound appear, measured from the start of the file"""
    q = lambda s, e: subprocess.run([M.FF + "ffprobe", "-v", "error", "-select_streams", s, "-show_entries", e, "-of", "csv=p=0", p], capture_output=True, text=True).stdout.split()
    b = float(q("v:0", "format=start_time")[0]); g = lambda s: [float(x.split(",")[0]) - b for x in q(s, "frame=best_effort_timestamp_time") if x[0] != "N"]; f, a = g("v:0"), g("a:0")
    return f, a
def clock_start(p):
    """seconds from the start of the file to the first picture"""
    r = json.loads(subprocess.run([M.FF + "ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", p], capture_output=True, text=True).stdout); return min(float(s["start_time"]) for s in r["streams"] if s["codec_type"] == "video") - float(r["format"]["start_time"])
def marks(p):
    """what a viewer sees and hears: when the two white flashes and the two beeps start"""
    e = subprocess.run([M.FF + "ffmpeg", "-hide_banner", "-nostats", "-copyts", "-i", p, "-map", "0:V", "-vf", "format=yuv420p,signalstats,metadata=print:key=lavfi.signalstats.YAVG:file=-", "-f", "null", "-", "-map", "0:a:0?", "-af", "silencedetect=n=-30dB:d=0.5", "-f", "null", "-"], capture_output=True, text=True)
    v, on = [], False
    for m in re.finditer(r"pts_time:([\d.]+)\s+lavfi.signalstats.YAVG=([\d.]+)", e.stdout):
        w = float(m[2]) > 225
        if w and not on: v.append(float(m[1]))
        on = w
    return v, [float(x) for x in re.findall(r"silence_end: ([\d.]+)", e.stderr)][:2]
def one(kind, name):
    d = os.path.join(W, re.sub(r"\W", "_", kind + name)); shutil.rmtree(d, ignore_errors=True); os.makedirs(d + "/tmp"); os.makedirs(d + "/w"); t = time.time(); log = []
    try:
        o = f"{d}/{name if kind != 'sab' else 'x.mp4' if 'packet' in name else 'x.mkv' if 'subtitle' in name else 'x.wmv'}"
        (GOOD[name] if kind == "good" else SKIP[name][0] if kind == "skip" else GOOD["plain.mp4"] if "packet" in name else two_subs if "subtitle" in name else TONE if "tone" in name else STEREO if "channel" in name else PLAIN)(o, d + "/tmp")
        os.utime(o, ns=(1262304000_123456789,) * 2); before = swap.sha256(o); x0 = extras(o); c0, m0, c2 = (clock(o), marks(o), clock_start(o)) if kind == "good" else (None, None, None)
        try: r = job.process(o, d + "/w", rules=R, log=log.append, keep=d + "/new"); res = "done"; kind == "good" and swap.replace(o, d + "/new", r["final"], swap.identity(o), r["sha_new"], swap.Journal(d + "/j"))
        except (M.Skip, M.Failed, swap.SwapError) as e: res, r = type(e).__name__, str(e)
        except RuntimeError as e: res, r = "Failed" if "changed by itself" in str(e) else "error", str(e)
        if kind == "good":
            ok = res == "done" and os.stat(r["final"]).st_mtime_ns == 1262304000_123456789 and swap.sha256(r["final"]) == r["sha_new"] and (r["final"] == o or not os.path.exists(o))
            whole = any("in one piece" in x for x in log); ok = ok and not (whole and name in ("plain.mp4", "rotated.mp4"))
            if ok:
                c1, m1 = clock(r["final"]), marks(r["final"]); quiet = name in ("silent.mp4", "nothing-to-hear.mp4", "one-tone-only.mp4")
                dv = max(abs((x - c0[0][0]) - (y - c1[0][0])) for x, y in zip(c0[0], c1[0])); fl = [y - x for x, y in zip(m0[0], m1[0])]; be = [y - x for x, y in zip(m0[1], m1[1])]
                drift = max((abs(x - y) for x, y in zip(fl, be)), default=9); ok = len(c0[0]) == len(c1[0]) and dv < .003 and len(fl) == 2 and (quiet or len(be) == 2 and drift < .003) and abs(c2 - clock_start(r["final"])) < .003 and extras(r["final"]) == x0
                name += f" ({len(c0[0])}/{len(c1[0])} frames, off by {dv * 1000:.1f} ms, " + ("no sound)" if quiet else f"beep moved {drift * 1000:.1f} ms against flash)") + ", compared in one piece" * whole
        else: ok = res == ("Skip" if kind == "skip" else "Failed") and swap.sha256(o) == before and (kind == "sab" or bool(re.search(SKIP[name][1], r)))
        ok = ok and not os.listdir(d + "/w")
        return ok, f"{'ok  ' if ok else 'FAIL'} {kind:5} {name:88} {time.time() - t:4.0f}s {res} {r if isinstance(r, str) else {k: r[k] for k in ('crf', 'score', 'score_low', 'vmaf', 'vmaf_worst_second', 'saved')}}" + ("" if ok else "\n      " + " | ".join(log))
    except Exception: return False, f"FAIL {kind} {name}: " + traceback.format_exc()[-600:]
    finally: shutil.rmtree(d, ignore_errors=True)
if __name__ == "__main__":
    if len(sys.argv) > 4 and sys.argv[3] == "--sab":
        job.mux = sab(sys.argv[4]); ok, m = one("sab", sys.argv[4]); print(m); sys.exit(not ok)
    J = [("good", n) for n in GOOD] + [("skip", n) for n in SKIP] + [("sab", n) for n in SAB]; J = [x for x in J if re.search(ONLY, " ".join(x))]; k, n = map(int, os.environ.get("PART", "0/1").split("/")); assert 0 <= k < n; J = J[k::n]
    def go(x):
        if x[0] == "sab": q = subprocess.run([sys.executable, __file__, W, "", "--sab", x[1]], capture_output=True, text=True); return q.returncode == 0, (q.stdout + q.stderr[-400:]).strip()
        return one(*x)
    bad = 0
    with ThreadPoolExecutor(int(os.environ.get("PARALLEL", "9"))) as ex:
        for ok, m in ex.map(go, J): print(m, flush=True); bad += not ok
    peak = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss / 1e6; print(f"largest tool used {peak:.1f} GB"); bad += peak > 2
    print(len(J), "cases, failed", bad); sys.exit(bool(bad))
