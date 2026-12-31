# av1-reencode

Re-encodes a video library to AV1 and replaces the originals. Made for large libraries on a NAS where a lost or damaged file is worse than a file that was skipped.

This is one person's opinionated tool, written for one large library of ordinary, mostly older video files and shared as it is. The quality limits come from blind tests with one viewer and are fixed in the code, there are few options and no support. It deletes originals once their replacement has passed every check, so have snapshots or a backup, read the promises below, and try it on copies first.

```text
fleet.py scan    --library /library --staging /staging                          # fill the queue, repeat it every few hours
fleet.py work    --library /library --staging /staging --work /local/scratch    # any number of these, the library can be mounted read-only
fleet.py publish --library /library --staging /staging                          # say what could be swapped, change nothing
fleet.py publish --library /library --staging /staging --replace                # exactly one of these
fleet.py publish --library /library --staging /staging --replace --only ID-TOKEN...    # nothing but these results
fleet.py publish --library /library --staging /staging --replace --wait 2       # everything, two days after it was finished
fleet.py resume  --library /library --staging /staging [--discard ID-TOKEN]
fleet.py requeue STATE [REASON] [--old-rules]                                   # look at skipped, failed or error files again
fleet.py requeue ready --old-rules                                              # make finished videos again that do not meet the rules any more
fleet.py status

job.py FILE --work /local/scratch [--keep RESULT]                               # try a single file, never replaces anything
```

The image `ghcr.io/philmichel/av1-reencode` contains everything, its command is `fleet.py`. Every [release](https://github.com/philmichel/av1-reencode/releases) has its version as a tag. For `job.py` use `--entrypoint python3 IMAGE job.py ...`.

The queue is in Postgres (`PG*` variables). `--work` needs three times the size of the file on a local disk. One worker needs up to 12 GB of memory.

- A worker takes one file at a time and shows every 10 seconds that it is alive and how far it is. After 15 minutes of silence somebody else gets the file, and a late result of the first worker is not used. After three tries the file is left alone.
- A checked result goes to the staging folder and is read back there. While that storage does not answer, the worker waits. While it answers with errors, the worker keeps the result on its local disk and tries again for up to a day. Workers stop taking new files while more than 500 GB wait for the publisher.
- The publisher reads the original and the result once more and compares both, content and size, with what the worker saw. It checks that the note next to the result belongs to it and that the result meets the rules: scores, saving, encoder preset, and rules not older than `RULES_FROM` in `job.py`. The new file has to be as long as the original says it is.
- What a person rated "not good" on the page is not replaced, also not with `--only`. Its result stays in the staging folder. The last rating counts.
- Right before it goes near the library it puts a mark next to the staged copy. A marked copy is only deleted once the library was seen to hold the original or the checked new file, read back from its final place without anybody touching it meanwhile. This rule never asks the database, so an old or empty database cannot make it throw away the last good copy.
- When a swap was interrupted and the original is still in place, the staged copy first gets a new name. A publisher that was cut off right before its swap cannot start with it any more. Then the publisher looks at the original once more, because the other one may have finished just before that.
- The publisher stops when the library holds neither of the two, when the note next to a marked copy is missing or damaged, when the date of a folder cannot be put back, or when the storage reports an error. It keeps the staged copy, writes the reason to `STOP` in the staging folder and does nothing more until somebody ran `resume`. An error that went away at the next try counts too, but the swap is brought to a clean end first, so that no file stays hidden. `resume --discard ID-TOKEN` says that the library is fine as it is now and deletes the staged copy. It refuses that while the library has no such file, because the staged copy may be the last one then: put a copy of it back first.
- A video may be moved, deleted or exchanged at any time, also while a worker or the publisher reads it. That ends as "the file is gone" or as a changed file and stops nobody. Only when it happens while exactly this video is being swapped, the publisher finds neither of the two and stops as described above.
- The staging folder belongs to one library and one database. With any other it refuses to work, and it never follows a link out of the library.
- The database holds ids, sizes, scores and reasons, but no file names. Those are only in the staging folder.

## The first replacements

`--only` takes the results that may be used, by the names of their videos in the staging folder (`ID-TOKEN`, without the `.1` that an interrupted swap adds). The publisher finishes or takes back what was interrupted, starts with nothing else, and then waits. A result is used once at most and a new try of the same video has another token, so the list means the same after every restart. Without `--replace` it says whether they could be swapped now. That reads every original and result completely, and ends with 3 if one of them cannot be swapped.

## Afterwards

Without `--only` the publisher replaces everything that was finished, the oldest first. `--wait DAYS` holds each result back for that long, so that somebody can still look at it. Choose it so that the results of these days fit into `--max-staged`, otherwise the workers pause. Keep snapshots for longer than you need to notice a mistake: a replaced original is only in there.

## Running all the time

`scan` compares the library with the queue. Workers and publisher wait for work when there is none.

- Nothing happens to a file until nobody touched it for 24 hours (`--settle`). That is the time the server notes on every write (ctime), not the visible date, which a download can set to anything. The scan, the worker right before it starts and the publisher right before the swap all look at the file itself.
- A renamed or moved file keeps its result. It is recognised by its number on the server (inode), size and date to the nanosecond, and only if exactly one file with them disappeared and exactly one appeared. In doubt it is a new file, which costs some work and nothing else.
- Nobody works on a file that the last scan did not find. When it comes back, everything known about it is still there.
- A file that was skipped only because it was moved or changed at that moment is looked at again by itself.
- Every decision is stored with the number of the rules that made it (`RULES` in `job.py`). After a change of the rules, `requeue skipped --old-rules` looks at those files again. `requeue ready --old-rules` does that with finished videos that the publisher would not take any more (`RULES_FROM`). It deletes nothing, the publisher tidies up later. Stop the workers and the publisher of the old version first, that publisher would still use these videos. And run it before the publisher of the new version starts, or that one marks them as failed: then it is `requeue failed 'the result does not meet the rules'`.

## Statistics

| Table | One line for |
| --- | --- |
| `runs` | every try of a worker: node, start, end, outcome, current step with its progress, facts about the original, every compression that was tried with its scores and size, time per step, where the weak places are (all compared pictures, the worst second and the worst frame, in seconds from the first picture on), CPU time, versions of the program and the tools, settings for parallel work. Also of a worker that was killed: the last step it reported |
| `published` | every replaced file: when, old and new size, the same facts |
| `scans` | every scan: files and bytes, new, changed, renamed, gone, waiting |
| `history` | every change of state |
| `verdicts` | every verdict of a person about a finished video: good or not, where it was noticed, a note |
| `paused` | workers that take no new video, by host name. `*` is all of them |
| `programs` | every worker and publisher: version, last sign of life, what it is doing, free space |

Only `published` counts as saved space. Its key is the token of the try, so a repeated step, a crash or a rescan cannot count a file twice. The same lines are in `published.jsonl` in the staging folder, and the publisher fills the table from there after the database was lost. It is the sum of everything that was ever done: a file that somebody brought back and that was replaced again is in there twice. What is saved right now follows from the files in state `done`.

The tables carry the number of their layout. A newer program brings older tables up to date by itself, an older program refuses to work with newer tables.

## Overview and comparing by eye

```text
python3 web.py --library DIR --staging DIR --cache DIR [--listen 127.0.0.1] [--port 8080] [--max-staged 500]
```

In the image: `--entrypoint python3 IMAGE /app/web.py ...`

The start page shows how far it is, what the workers are doing, how much space it saves, why files stay as they are, what failed, and the latest results. Every square is a video, in the order of the queue. A click on it shows everything that is known about the video. The page updates itself.

"Pause all", or pausing a single worker, lets it finish its video and then take no other one, until somebody resumes it. A restart or an update does not change that, as long as the worker keeps its host name, like in a StatefulSet. Workers older than this page do not know about it and have to be restarted first.

![The start page, with invented data](docs/overview.png)

`/compare` shows finished videos next to their originals. The list starts with a dozen that are worth a look, each with the reason (lowest average, weakest sample, worst second, shrunk the most, lowest average in 4K or in an old format), then come the others, the weakest first. Both are shown with a line to wipe between them, or switching from one to the other in place. It starts at the places with the lowest scores. They are numbered on the timeline and listed below it with what was measured there. The timeline can be pulled, a time can be typed in, the whole video can be played from its beginning, and `/compare#VIDEO@12:34` is a link to one moment ("Copy link"). Paused, it shows the exact frame of both files in full size and without compressing it again, and goes on frame by frame. Looking at them is optional: the answers "looks good" and "not good" go into the table `verdicts`. While the last answer is "not good", the publisher leaves the original alone. A video that was already replaced stays replaced.

`/metrics` has numbers for Prometheus, without any names of videos. `av1_reencode_files` and `av1_reencode_file_bytes` show how far it is. Worth an alert:

| Number | When |
| --- | --- |
| `av1_reencode_stopped` | 1: the publisher needs somebody to look, the reason is in `STOP` |
| `av1_reencode_publishers` | 0 for longer than a big file takes: the publisher does not run or hangs |
| `av1_reencode_workers` | fewer than there should be: workers that gave a sign of life in the last 5 minutes |
| `av1_reencode_waiting_bytes` | close to `--max-staged` (500 GB by default): the workers are about to pause until the publisher has caught up |
| `av1_reencode_staging_free_bytes` | too little space for the next videos |
| `av1_reencode_step_share`, `av1_reencode_step_started_timestamp_seconds` | both unchanged for hours: the worker may hang, although it still gives a sign of life. It may also be waiting for the storage. One line for every process that works on a video |
| `av1_reencode_files{state=~"failed\|error\|attention"}` | grows: videos that did not work out |
| `av1_reencode_last_scan_timestamp_seconds` | too long ago |

Both versions are always on the same frame, because the page gets them as one video, one above the other, made on demand for the eight seconds around the place. It only reads the library and the staging folder. **It has no login**, so it needs something in front of it that asks for one.

## States

queued, working, ready, publishing, then done, skipped (not suitable, or it would save too little), failed (a check did not pass), error (three technical problems) or attention (somebody has to look).

## Where to run it

Run the publisher so that a second one is never started while the first may still be alive, in Kubernetes as a StatefulSet with one replica. A lock in the staging folder and one in the database guard against mistakes, but a program that already lost its lock can still finish a step. The mark makes sure that even then no good copy is lost.

Run it as the owner of the library's files. Linux does not let anybody else give a write-protected file a second name, and such files are skipped otherwise.

## Promises

1. At every moment, a crash or power cut included, the folder holds the untouched original or the complete verified new file.
2. Nothing is ever overwritten, and nothing is deleted under a name that people can see. A file that has to go is first renamed to a hidden name nobody else uses, looked at again, and only then deleted.
3. A new file only replaces the original after every check below. Any doubt means the original stays.
4. The modification dates of the file and of its folder stay the same to the nanosecond.
5. A swap that was interrupted is finished or undone when the publisher starts again.

When the new file has another name than the original (`.wmv` to `.mp4`), one of the two is visible all the time. When the name stays the same, it is missing for about a millisecond during the swap. A power cut in exactly that moment leaves both versions under hidden names (`.av1-reencode-*`) until the publisher starts again and puts the right one back.

The first promise needs a server that keeps its word about finished writes. On ZFS the dataset must not have `sync=disabled`, and an NFS export must not be `async`.

Hidden files whose journal entry is missing or unreadable block their folder until somebody has looked at them, because one of them may be the only copy.

What people do in a folder at the same moment always wins. If somebody edits, replaces or deletes the original while its new version is being swapped in, their change stays. If somebody puts another file under a name that is needed, theirs keeps it and ours becomes `name (2)`. If somebody adds other files, the folder keeps the date of that change.

## Which files

Ordinary 8 or 10 bit video in H.264 or an older codec, larger than 100 MB. Everything else is left alone:

- already HEVC, VP9 or AV1
- HDR, unusual colours, VR and 3D
- interlaced, also when only a part is
- closed captions inside the picture data, cover pictures, unknown extra tracks, linked chapters, tags from a phone or camera or a place that would get lost
- more than a second of picture or sound that is in the file, but that the file tells players to leave out
- a picture that changes size, shape or colours, a hole or a jump in the clock, a track that starts late, a last picture that stays on screen without sound
- any playback error
- hard links, or a new name that is already taken

MP4 keeps its name. Older containers become `.mp4`. MKV becomes `.mp4` when everything in it fits. With subtitles it stays `.mkv`, because converting them loses positions and overlapping lines.

## Quality

SVT-AV1 4.3.1 inside ffmpeg 9.1, preset 4, tune 0, 10 bit. The highest CRF up to 30 whose test scenes reach SSIMULACRA2 70 on average, with no scene below 66. The new file has to be at least 30 % smaller. Sound is copied when the container can hold it, otherwise converted to AAC.

## Checks on the finished file

- same number of frames, every frame at its original time, the last one for as long as before
- same size, shape, rotation, colours, chapters
- all sound and subtitle tracks, same start and end, copied tracks identical bit for bit, converted sound in step with the original
- plays from start to end without an error
- a comparison of the whole video against the original finds no broken section (VMAF) and no single broken frame, neither in brightness nor in colour (PSNR)
- the quality rule holds in the finished file, in other scenes than those that the search starts with
- damaged sound that can be copied is copied as it is, bit for bit. The new file is then no worse than the original, and nothing gets lost
- the file that gets copied is the one that was checked, and it is read back from the library before the original goes

## Tests

`tests/run.sh` runs them in the image. Which tests belong to which change is in `AGENTS.md`, together with the reasons behind the design.

```text
tests/test_search.py                 # quality search on simulated curves
tests/test_tools.py DIR              # missing, failing and killed tools
tests/test_swap.py DIR               # crash at every step, refuse every bad case
tests/test_parallel.py DIR           # many workers in the same folders, crashing at random
tests/sim/run.sh [SECONDS]           # swap.py on a simulated file system: workers stopped or killed at any call, people acting in between
tests/nfs/run.sh                     # the same on NFS, with the server killed while it works
tests/test_fleet.py DIR [SECONDS]    # queue, workers and publisher with a real Postgres, everything killed at random. ONLY=REGEX runs a part
tests/test_watch.py DIR              # progress and step times of one real encode
tests/test_media.py DIR              # good, odd and sabotaged clips through the whole program
tests/test_compare.py DIR            # the comparison in several pieces: the same numbers as in one, also when a piece goes wrong
tests/test_web.py DIR                # the page for comparing: the right frame everywhere, and what its server answers
tests/browser.mjs CHROMIUM URL DIR   # the same page in a real browser
```

## Licence

MIT. The image also contains ffmpeg (GPL 2 or later, because it is built with x264 from Debian), x264, SVT-AV1, dav1d, libvmaf and ssimulacra2. They are built from unchanged sources, the exact commits are in the `Dockerfile`, their licences in `/usr/local/share/licenses`.

AV1 and its logo are trademarks of the Alliance for Open Media. This project is not affiliated with it.
