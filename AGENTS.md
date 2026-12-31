# Notes for developers and agents

`README.md` says what the program does and what it promises. This file says why it is built this way, what must not break, and how to work on it. When something here turns out to be wrong or outdated, correct it in the same change.

Claude Code reads this file directly. Do not add a `CLAUDE.md`, it would be read instead of this one.

## Goals

1. No file may be lost or damaged. A skipped file is always better than a risky one.
2. The result has to be imperceptible when watching. It does not have to survive a comparison of frozen pictures.
3. Modification dates of files and folders stay exactly as they are.
4. The original goes as soon as the new file is verified. No holding folder, the undo is a snapshot of the storage.
5. One rule for all files, no special cases by folder or kind.
6. MP4 wherever it can hold everything, otherwise MKV. A new extension is fine. Sound is copied where possible.
7. Files with little to gain, or anything borderline, are left alone.
8. Nothing has to run on the NAS itself. Everything runs in containers.
9. Names of files are never in the database or in a log (`job.scrub()`, `fleet.clean()`), so both can be shared.

Agents: never write to a real library, never use `--replace` outside of tests and never deploy without an explicit go-ahead for exactly that step. Develop and test on copies.

## Map

| File | Job |
| --- | --- |
| `fleet.py` | `scan`, `work`, `publish`, `resume`, `requeue`, `status`. Queue in Postgres, staging folder, statistics |
| `job.py` | `process()`: the steps for one file, from the skip checks to the staged result. `verify()`: every check of the finished file. `Rules`: the limits. Never touches the library |
| `media.py` | commands for ffmpeg and ssimulacra2, `eligible()` and `scan()` decide which files are suitable |
| `web.py`, `overview.html`, `page.html` | the pages: the overview, and comparing finished videos with their originals. Also `/metrics`. Only reads files, writes only the tables `verdicts` and `paused` |
| `docs/` | the picture in the README. Invented data only, never a real library |
| `swap.py` | the only code that changes the library. Called by the publisher |
| `Dockerfile` | tools, test image, published image |
| `.github/` | build, tests, publishing, linting, Renovate |

Staging folder: `farm.json` (belongs to which library and database), `names.jsonl` (id to name), `files/<id>-<token>` with a note `.json` and a mark `.swap`, `journal/` (one file per swap), `published.jsonl`, `STOP`, lock files. An id is the start of the SHA-256 of the relative path, a token names one try.

## What must stay true

These rules carry the whole design. Most of them exist because an earlier version broke without them.

- **The library decides, never the database.** A lost, empty or old database must not cost a file.
- **The mark comes before the first touch.** `publish` writes `.swap` next to the staged video before it goes near the library. A marked video is only deleted once the library was seen to hold the original or the checked new file. If it holds neither: `STOP`, keep everything, wait for a person.
- **Deletion order is video, note, mark.** A marked video without a usable note therefore always means trouble.
- **The journal entry is written before the staged video is opened.** When a swap is taken back, the order is: rename the video, look for open journal entries, look at the original again. In any other order a publisher that was cut off can finish unseen.
- **Never overwrite, never delete under a visible name.** `swap.py` gives the file a hidden name that nobody else uses, looks at it again, and then deletes it or puts it back. What people do at the same moment wins.
- **After every step look at the server again.** NFS may answer a plain `stat` from memory for up to a minute. Use `swap.fresh()`, `swap.identity()` and `sha256(drop_cache=True)`.
- **A storage error ends in a stop, not in a guess.** A swap that has begun is finished or undone first, so that no file stays hidden.
- **Tell apart whose fault it is.** `Skip`: the file does not fit, or a person moved it. `Failed`: the result did not pass. Everything else is this machine or the storage: the worker exits and the file goes back into the queue.
- **A finished video waits for the storage.** Hours of work are in it. While the staging folder answers with errors, for example because a NAS has started but its datasets are still locked, `job.patient()` tries again for a day and the worker keeps the file.
- **`published` has one line per token.** A repeated step must not count a file twice.

Raise these numbers when they apply:

| Number | When |
| --- | --- |
| `job.RULES` | a change of limits or skip rules that could decide differently about a file |
| `job.RULES_FROM` | finished work made by older rules must not be published any more |
| `fleet.LAYOUT` | any change of the tables, not a new entry in `facts`. It needs a step in `STEPS`, which has to work while programs with the old number are still running |

## Decisions

| Decision | Reason |
| --- | --- |
| An own program | The tools checked in December 2026 look at little before they delete, or lack SSIMULACRA2 for video or exact dates. The closest was Optimisarr |
| SVT-AV1, preset 4, tune 0, 10 bit | At equal quality preset 5 needs 3 % and preset 6 7 % more space |
| CPU, no GPU | NVENC needs 3 to 7 % more space and crashed on 2 of 36 clips, Intel Arc needs about 46 % more |
| SVT-AV1 4.3.1 | 15 % less CPU than 4.1.0 at the same size and score |
| Two sets of scenes, the second one is that of the final check | Before, 7 of 20 whole encodes of long videos were thrown away because the final check looked at scenes that nobody had tried. The rule is the same as then, both sets have to be good enough |
| The encoder inside ffmpeg | One command less that can fail than a pipe into `SvtAv1EncApp`, same pictures |
| No denoise, no synthetic grain | They change the picture |
| SSIMULACRA2 decides, VMAF and PSNR only look for broken parts | A version that viewers rejected had VMAF 96 and SSIMULACRA2 55 |
| At least 30 % smaller, over 100 MB | Otherwise not worth a second lossy generation |
| HEVC, VP9, AV1, HDR, interlaced and unusual files are skipped | Little to gain, or too much that can go wrong |
| Limits are constants, not options | They were measured for one kind of library, one encoder and one preset. Worker and publisher have to agree on them. Another kind of library needs its own viewing test and then a second named set in `Rules` |
| Postgres for the queue | Several machines share it |
| One publisher | Only one place writes to the library |
| `--only` with a list, no number of files as a limit for the publisher | A pod is started again after it ended, and would begin to count anew. A list of tokens means the same every time |
| `--wait` instead of asking a person about every video | Nobody looks at thousands of videos. The days are for a "not good" on the page, or for stopping everything |
| 24 hours without a write, by ctime | A download can set the visible date to anything |

### Where the limits come from

Blind tests with one viewer:

- Side by side, 98 rounds: at a score of 70 or more it was guessing. Below that the original was picked more often, but only by freezing pictures.
- "Would you keep this?", 86 rounds, CRF 32 to 55: every version with a score of 60 or more was accepted, every rejected one had 58 or less.
- The first limits were 65 on average, no scene below 60, CRF up to 36: what the second test accepted, plus a margin.
- Whole videos made with them, 11 of them looked at on a computer monitor with frozen pictures: 7 were too soft, skin and hair above all. All of those scored 65 to 68.5, the two above 69 were fine.
- So with `RULES` 3 it was 72 on average, no scene below 66, CRF up to 30. That is the point where the first test became guessing, plus a margin. The same 7 places were made again with it: 6 were fine, and the seventh video would save less than 30 % now and stays as it is. With 75 all 7 were fine, for files a quarter larger.
- Since `RULES` 4 it is 70 on average, still with no scene below 66. All 23 videos made with 72 that were looked at were fine, also at their weakest scenes of 66 to 69. All 7 rejected ones from before had a scene below 65, so none of them would pass now either. Nobody has looked at videos between 70 and 72 yet. Look at the first ones on `/compare` before anything is replaced, that cannot be undone, and go back if they are too soft.

SSIMULACRA2 is known to be too generous in dark scenes. Material with many of them needs a look of its own.

### Declined, do not propose again without new facts

- more than 4, 6 or 8 sampled scenes per file. A denser look found one scene at 58.6 in a file that had passed, a direct comparison showed no difference
- `ac-bias` (1, 2, 4), variance boost (strength 1, 2), `tf-strength=1`, `ac-bias` with `tf-strength`. At the places that were too soft none of them kept more fine detail at the same size, and all scored 0.04 to 0.6 points lower (SVT-AV1 4.3.1, 7 scenes)
- comparing the pitch of converted sound. Needs an encoder that makes other sound with the same loudness curve, and poor old recordings would cause false alarms
- `swap.py` with open folder handles everywhere. Needs a folder exchanged within the same instant, and nothing is deleted even then
- rejecting results of every older rule version. That could throw away up to 500 GB of finished work
- refusing files whose copied sound is damaged. It is copied bit for bit, the new file is no worse
- a holding folder for originals
- going on by itself when somebody moves exactly the file that is being swapped. It looks the same as a real loss, a person decides

## Traps

- The ending of a file does not say how it is written: `.m4v` is an MP4, and there is `.MP4`. The `target` in a note is the container, `mp4` or `mkv`. Up to 0.8.0 it was the ending, `Folder.note()` still reads that.
- **SVT-AV1 can write 10-bit files that no decoder accepts** (upstream issue 3585, after 4.1.0). Seen with 4.3.1 at preset 6, not at preset 4. `verify()` decodes every finished file completely, that step must stay.
- **A browser cannot keep two videos on the same frame.** The page for comparing gets both versions as one video, one above the other, and copies each picture before it draws from it. The number of the frame is in the picture itself, because the clock of a video element can be one frame off. Clips need a constant frame rate, otherwise the last frame has no length and players leave it out. Old formats (AVI, MPEG, WMV) do not jump to the exact frame, so there it starts 10 seconds earlier and picks the frame by its time.
- **How good a picture gets depends on its place in the encoder's group of pictures**, by up to 8 points of SSIMULACRA2. A short encode only says the same as the whole one if it starts with a key frame of the whole one (every 5 seconds, `media.group()`) and goes on for 96 pictures after the last one that is compared (64 were not always enough). Then both are the same, bit for bit. That was measured once with SVT-AV1 4.3.1, by the hashes of the decoded pictures. `test_watch.py` checks that the scores agree for an H.264 video, and for an AVI by the hashes of the decoded pictures that every scene starts with the right one. Both sides count the pictures that are shown, not the packets: some MP4 files say that their last picture is not to be shown. For videos under 80 seconds and files with missing time stamps there is no second set, as nobody knows in advance which pictures it would be. The first set of scenes starts anywhere and is only a guess. AVI and VC-1 only store when a picture is decoded, one picture too early with B-frames, so the search takes the times of the shown pictures from `media.scan()`. MPEG program streams cannot be entered exactly everywhere (up to 6 pictures off), there the search can be a point or two away from the final check, which decides.
- SVT-AV1 breaks single frames after a white flash at presets from 10 on. The media tests use preset 8 for speed, not a faster one.
- 4K test encodes need 6 to 8 GB of memory each, so only one runs at a time. Comparing a 4K video in four pieces needs 10.4 GB (measured), so a worker needs up to 12 GB.
- ffmpeg with two `-i` inputs into `libvmaf` reads one video thousands of frames ahead and used 28 GB. `movie=` sources inside the filter graph fetch frames on demand and give the same scores. The thread pool of `libvmaf` crashed, do not turn it on. Instead `job.compare()` runs four pieces of a video at once, which gives the same numbers, bit for bit, in about 40 % of the time. VMAF looks at the frame before, so a piece starts six frames early.
- Jumping into the middle of a file is not exact in every format, and the last frame of an AVI may have no time. So every frame of a piece has to have the checksum from the time when the file was decoded from its start. Otherwise the piece is read from the start of the file, and if that does not help either, the video is compared in one piece. `facts.pieces` in `runs` says which it was.
- Messages of ffmpeg's threads can end up in the middle of each other's lines, about once in 250 runs. Search every line for every message.
- ffmpeg cuts log lines at 1024 characters, which can leave half a file name. Take names out first, shorten afterwards.
- File names are bytes and not always UTF-8. Use `os.fsencode()`, and never list files from a text export.
- Length hints of old formats lie, especially WMA. Compare decoded sound. Everything has to stay on the clock of the original, otherwise sound in MPG ends up 10 ms off.
- ffmpeg copies sound by its decode time. Some MP4 files play a whole sound track a picture or two later than that, to match the delay of the first picture, and the copy came out early. `job.sound_lag()` measures it and `mux()` puts it back. If the difference is not the same for every packet, nothing is moved and `verify()` decides.
- The edit list of an MP4 can name the same part twice, or leave out minutes that the last picture is given. ffmpeg follows both, other players show the video once and stop. The new file was twice as long, with sound in the first half only, and every check agreed because all of them read the original through ffmpeg. Since `RULES` 5 a video that is longer than it says is left alone. `media.all_played()` looks, for the worker and once more for the publisher. `media.same_length()` is the check that does not depend on how ffmpeg reads the original: it compares the lengths written in the headers. ffprobe is no help there, it works out its own number from the edit lists. For about one of 1000 real MP4s that is another one.
- Many old files have pixels that are not square, or a rotation flag. Both have to survive.
- Linux refuses a second name for a write-protected file of another user. Hence the publisher runs as the owner of the files.
- When an NFS server crashes right after a link, rename or unlink, the client asks again and gets "exists" or "not found" for something that worked. Look at the result, never trust that answer. `unanswered()` in `test_swap.py` loses the answer of every call in turn.
- On NFS a read of a file that another client deleted can end in ESTALE or simply go on. Ganesha, which the tests use, goes on. The kernel server was not tested. `fleet.again()` handles both.
- With Linux 6.19 to 7.0 as the client, every open of a folder on Ganesha fails with "Remote I/O error". It asks for a directory delegation, gets an error and passes it on (fixed in 7.1). For the tests write `N` to `/sys/module/nfsv4/parameters/directory_delegations`, the workflow does it. A kernel like that is a bad choice for workers and publisher too, unless the server is known to work with it.

## Tools and image

The `Dockerfile` is the only place that says which tools are used. It builds ffmpeg with SVT-AV1, dav1d and libvmaf, and ssimulacra2, from source at fixed commits. The last stage, `runtime`, is the published image. The stage `test` has the same tools and code plus Postgres, an NFS server and Debian's ffmpeg, which makes the clips because it has encoders for old formats.

- The limits come from viewing tests with SVT-AV1 4.3.1, ffmpeg 9.1 and ssimulacra2 2.1. The image gave the same file, byte for byte, as the builds used back then.
- **An update of a tool built from source is never merged by itself.** Encode the same clips with the old and the new image. If scores or sizes moved, the limits need a new look, and `RULES` has to go up.
- Everything else (base image, psycopg, GitHub Actions) Renovate merges once all tests have passed. Nothing gets published by that, it is part of the next release.
- The image is amd64 only and runs as any user. It writes only to `--work` and to the staging folder.

GitHub Actions (`build.yaml`) builds the `test` stage, runs the groups of tests side by side. It remembers which files have passed, as an artifact named after the hash of the files and of the layers of the finished tools: one for the pages, one for the whole videos (`media`) and one for everything else, and tests only what has not passed yet. So a change of the pages runs only `web`, a change of the queue no videos, a change of the encoding all of them (about 10 minutes), and `main` and a release usually run nothing. After 90 days it forgets. A release takes about two minutes, unless a tool has changed: then wait for the build of `main` first, or both compile everything. Only a GitHub release publishes `runtime` as `ghcr.io/philmichel/av1-reencode`, tagged with the version, and with `latest` unless it is a pre-release such as `0.2.0-rc.1`. Deployments pin version and digest.

A release gets a tag without a `v`, for example `gh release create 0.2.0 --generate-notes`. A new image restarts the workers and costs the encodes that are running, so collect changes that are not urgent. A maintainer decides about every release.

| Part | Goes up when |
| --- | --- |
| patch | something is fixed or faster, videos are encoded and judged as before |
| minor | there is a new feature, or `RULES` went up, or a tool that changes the results |
| major | first when `--replace` has proven itself on a real library, later when an update needs steps by hand |

| Variable | Meaning |
| --- | --- |
| `AV1_REENCODE_FFMPEG`, `AV1_REENCODE_S2` | folder of ffmpeg and ffprobe with a slash at the end, path of ssimulacra2. Without them it takes what is installed |
| `AV1_REENCODE_LP`, `AV1_REENCODE_PARALLEL` | level of parallelism of one encoder (not a number of threads), small steps at the same time. Both 4. For the page the second one is the number of clips and pictures it makes at once, 3: a clip needs 1 GB of memory, for 4K 2.2 GB |
| `AV1_REENCODE_LEASE` | seconds without a sign of life until a file goes to somebody else, 900 |
| `AV1_REENCODE_CACHE` | GB of clips and pictures the page for comparing keeps, 20 |
| `AV1_REENCODE_VERSION` | set in the published image, `dev` everywhere else |
| `AV1_REENCODE_PRESET`, `AV1_REENCODE_CRASH_AT`, `AV1_REENCODE_PG`, `AV1_REENCODE_PGDATA`, `AV1_REENCODE_OTHER`, `AV1_REENCODE_CLIPS` | only for tests |
| `NODE_NAME`, `PG*` | name of the machine for the statistics, the database |

## Tests

`README.md` lists them. They run in the image:

```bash
docker build --target test -t av1-reencode:test .
T="docker run --rm -v $PWD:/app:ro av1-reencode:test"                      # with the mount no new build after an edit
$T tests/run.sh swap                                                       # also queue, tools, media or web, without a name all of them
$T sh -c 'ONLY=crash python3 tests/test_fleet.py /tmp/q 0'                 # a single one
```

On NFS, with a server of its own in the container that gets killed a few times:

```bash
N="docker run --rm --privileged -u 0 -v /srv/x"
$N -e RESTART=5 av1-reencode:test tests/nfs/run.sh                         # swap.py
$N -e QUEUE=1 -e CHAOS=25 -e RESTART=8 av1-reencode:test tests/nfs/run.sh  # the queue
```

| Changed | Run |
| --- | --- |
| `swap.py` | `swap`, and all of it on NFS |
| `fleet.py` | `queue`, and on NFS with server kills |
| `job.py`, `media.py`, tools | `tools` and `media` |
| `web.py`, `overview.html`, `page.html` | `web`, and for the pages also `tests/browser.mjs` with a Chromium on the own computer |

- A new safeguard gets a test that fails without it. Write the test first and see it fail. Afterwards take the safeguard out once more and see that a test notices.
- `EVIL` in `test_fleet.py` is code that runs inside the tested process, to stop it at an exact point or to make a call fail.
- Names of test farms have to be unique. A clash only shows when all cases run in one folder.
- The `media` group takes about ten minutes on 32 cores. Run it without the mount when you want to go on editing. GitHub runs everything, passed or not, with `gh workflow run build.yaml`.
- Outside of the image, a killed `test_fleet.py` leaves its Postgres running, and scratch files belong in a folder that is not backed up.
- The media tests use a lower score limit, because made-up clips are hard to encode. They say nothing about quality.

## Known limits

- The NFS tests use Ganesha and ext4, not the kernel server and not ZFS.
- Quality is measured on samples. Between them only the coarse VMAF and PSNR limits look.
- Only permission bits and dates are carried over, no owner, ACLs, extended attributes or creation dates.
- An edit within milliseconds of the swap that keeps size and date can be lost, the video itself cannot.
- Some time limits are fixed, for example two hours to decode the finished file.
- `published` adds up all work ever done. A file that was restored and replaced again is in there twice.
- After an interrupted swap the old size in the note cannot be checked any more, the original is gone by then.

## Next steps

Workers and pages are in use. The publisher has replaced its first originals.

1. **The publisher** without `--only`, with `--wait`. The first 569 originals went in three batches, each compared with its folders from outside afterwards.

For a deployment:

- Workers: library mounted read-only, staging folder writable, scratch space of three times the largest file on a local disk, 12 GB of memory (16 GB as the limit). Any number of them.
- Publisher: a StatefulSet with one replica that runs as the owner of the files.
- The staging folder can be a file system of its own, the publisher copies out of it. It has to support `flock` and stay out of the scanned library.
- Before the first `--replace`: check that a ZFS dataset does not have `sync=disabled` and that an NFS export is not `async`. Start with a few results in `--only` and look at them.
- A media index that watches the library needs a rescan after replacements, and must not clean up missing files in between.

## Style

- Python without a framework, `psycopg` is the only dependency. Few long lines instead of many short ones, comments only where the reason is not obvious. Readable names and messages in plain English.
- Commits: `type: what is different now`, a body only when it helps. No attribution to tools or agents.
