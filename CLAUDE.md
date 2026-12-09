# ffkit

General-purpose FFmpeg scripts and utilities.

## How to use (Claude instructions)

**Edit, trim, merge or convert a video (Windows PowerShell, non-interactive):**
```powershell
powershell -ExecutionPolicy Bypass -NoProfile -File scripts\FFMPEG-Kit.ps1 -InputFiles "video.mp4" -Action trim -ClipArgs "20:55-"
```
`-Action` is one of `compress`, `landscape`, `cropfix`, `trim`, `merge`, `mp3` (or `1` to `6`). `-TargetMB` applies to `compress`. `-ClipArgs` takes ranges such as `"0:10-0:25"`, and a blank end means end of file. `-TrimMode fast` (default) stream-copies and cuts on the nearest keyframe; `-TrimMode precise` re-encodes for a frame-exact cut and is slow. With several `-InputFiles`, `-Action merge` merges them into one file; any other `-Action` applies to each file.

**FFmpeg binary:** the script uses `dependencies/ffmpeg/ffmpeg.exe` and downloads it there on first run if it is missing.

**Output:** files go to `$OutputDir` at the top of `scripts/FFMPEG-Kit.ps1` (default `%USERPROFILE%\Downloads`); an empty value writes next to the input. Run logs go to `data/logs/`.

**FFmpeg updater (Python):**
```
python scripts/ffkit_update.py --status
python scripts/ffkit_update.py --check
python scripts/ffkit_update.py --run --force
python scripts/ffkit_update.py --resolve
```
`--status` has no side effects. `--check` starts the background updater if the last check is over 24 hours old. `--run` updates in the foreground, and `--force` ignores the 24 hour rule. `--resolve` prints the `ffmpeg.exe` path and triggers an update if stale. `--dir DIR` manages a different FFmpeg folder. `FFMPEG-Kit.ps1` (`Start-FreshnessCheck`) and `vidtools.py` (`freshen`) trigger the check on every run that uses the kit's own binary; it never blocks or fails a task.

**Generic video helper (vidtools.py, Python 3.9+, stdlib only):**
```
python scripts/vidtools.py black input.mp4
python scripts/vidtools.py scenes input.mp4 --after 30
python scripts/vidtools.py sheet input.mp4 sheet.jpg --every 3
python scripts/vidtools.py trim-black input.mp4 trimmed.mp4
python scripts/vidtools.py edit in.mp4 out.mp4 --start 2:34 --end 8:25 --volume 2.5x --fade-out 2
python scripts/vidtools.py edit in.mp4 out.mp4 --volume -10dB
python scripts/vidtools.py edit in.mp4 out.mp4 --target-lufs -16
python scripts/vidtools.py loudness in.mp4
```
For any trim, volume change, loudness fix or fade request use `edit`, not hand-built ffmpeg. `--volume` takes `2.5x`, `+6dB`, `-10dB`, `50%`, `half`; "half as loud" to the ear is `-10dB`, half the amplitude is `-6dB`. Run `loudness` first when asked to go louder or quieter: it shows the headroom. Boosts add a limiter and `--target-lufs` caps gain at -1 dBFS peak, so neither clips. A volume-only edit copies the video; anything else re-encodes (x264 CRF 18).
`black` prints `start end` lines, `scenes` prints times in seconds, `sheet` prints one line per sheet (the given name, then `<stem>_p2`, `_p3`, ... so the whole video is covered, one sheet per 60 s at the defaults), and `trim-black` prints the written path. Every command exits 1 on failure and never overwrites an existing file (it writes `name_1.ext`).

**Tests:** run `python -m pytest -q` from the repo root. Tests are in `tests/` and inject every network and process boundary, so they make no real downloads.

## Structure

- `scripts/` - end-user tools (drag-and-drop launchers + PowerShell/Python)
- `dependencies/ffmpeg/` - FFmpeg binary (gitignored, auto-downloaded on first run)
- `scripts/ffkit_update.py` - non-blocking background updater (stale-while-revalidate); `python scripts/ffkit_update.py --status|--check|--run|--resolve`; tests in `tests/` (`python -m pytest -q`), every network/process boundary injected
- `scripts/vidtools.py` - generic ffmpeg/ffprobe helper (`black`, `scenes`, `sheet`, `trim-black`, `edit`, `loudness`); `run` injected, tests in `tests/test_vidtools.py`
- `data/state/` - updater state and lock (gitignored)
- `data/logs/` - runtime logs from script runs
- Project planning is kept privately by the maintainer, not in this repo (use GitHub issues for requests)

## FFmpeg location

Tools download FFmpeg to `dependencies/ffmpeg/` automatically if not on PATH. The `dependencies/` folder is gitignored and the binary is not in this repo.
This is the shared location - sibling repos check here first before downloading their own copy.

## Output defaults

FFMPEG-Kit's `$OutputDir` defaults to `%USERPROFILE%\Downloads` for all output (trims, merges, compresses, etc). Drop one file to get the full menu (compress/landscape/cropfix/trim/mp3). Drop multiple files and you're asked once: merge them into one file, or run separate per-file actions - separate shows the same per-file menu (minus merge) for each file, queues the jobs, runs them one at a time, then prints one consolidated results block. `-Action merge` (or any other `-Action` value) skips that question non-interactively and applies to every dropped file.

## Sibling repos that use ffkit's FFmpeg

- **ytkit** (the sibling `ytkit` repo) - yt-dlp audio/video downloader. Points its `config/config.json` `ffmpeg_dir` at ffkit's `dependencies/ffmpeg/`. Default output: MP3 highest quality. See ytkit's `CLAUDE.md` for the full download command.
- **FLAC_Flow**, **RivalsVidMaker**, **CoverVidMaker** - find ffkit's FFmpeg by sibling path (`src/deps.py`, `src/config.py`, `src/Main.cpp` respectively).
- Some private repos also use the hub; they are deliberately not named here (this repo is public).

## Documentation rule for the hub

ffkit is a personal setup - external users of sibling repos won't have it. **Never mention ffkit in any public-facing README** of repos that use it (unless that repo explicitly cross-references ffkit as a sibling tool). Only this internal surface may mention it by default: `CLAUDE.md`. The hub behavior is transparent (silent fallback) - external users need no awareness of it.

The reverse is allowed: this repo's README lists consuming repos, but ONLY ones confirmed PUBLIC (`gh repo view DavoDC/<repo> --json visibility`) and confirmed to use the hub in code. Never list or name a private repo, here or in the README. Re-verify the README list whenever the sibling list above changes.

## Trim efficiency: fast (stream copy) vs precise (re-encode)

`-Action trim` defaults to `-TrimMode fast`: input-seek (`-ss` before `-i`) + `-c copy`, no re-encode.
For a simple cut (e.g. "give me everything from 20:55 onward" on a large file) this takes seconds,
not minutes, because no frames are decoded/encoded - the container is just re-muxed. Cut lands on
the nearest keyframe at/before the requested time (usually within ~1-2s), not frame-exact.

Use `-TrimMode precise` only when the cut point must be frame-exact (e.g. trimming mid-scene for a
highlight reel) - it re-encodes with libx265, which is much slower on large files since ffmpeg has
to decode from the start of the file to seek accurately.

Blank end in `-ClipArgs` (e.g. `"20:55-"`) trims to end of file - no need to know/pass the duration.

Example: `.\FFMPEG-Kit.ps1 -InputFiles "video.mp4" -Action trim -ClipArgs "20:55-"`

## Key paths

| Path | Purpose |
|------|---------|
| `scripts/FFMPEG-Kit.bat` | Single drag-and-drop launcher for all tools (accepts 1+ files) |
| `scripts/FFMPEG-Kit.ps1` | Unified tool: compress / landscape blur-fill / remove black bars / trim clip(s) / merge files |
| `dependencies/ffmpeg/` | FFmpeg binary (gitignored) |
| `scripts/vidtools.py` | Generic ffmpeg/ffprobe helper: black detection, scene times, contact sheet, black trim |
| `scripts/ffkit_update.py` | Background updater: 24h check, official SHA-256 from gyan.dev's `.sha256` (none or mismatch = fail closed, binary kept), download to `ffmpeg.new/`, `-version` smoke test, old kept in `ffmpeg.previous/`, per-file `os.replace` |
| `data/logs/` | Timestamped logs from each run |
