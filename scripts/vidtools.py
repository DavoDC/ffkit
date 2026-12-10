#!/usr/bin/env python3
"""Generic video helper CLI around ffmpeg and ffprobe.

Stdlib only, Python 3.9+. Subcommands print plain text and exit 1 on failure:

  black       list black-frame segments (blackdetect)
  scenes      list scene-change timestamps (showinfo)
  sheet       write a tiled contact sheet (JPG)
  trim-black  cut leading and trailing black, re-encode, verify the duration
  edit        trim (--start/--end), volume (--volume 2.5x|+6dB|50%|half), loudness target
              (--target-lufs), fade in/out of video and audio; verifies the duration
  loudness    print integrated loudness (LUFS) and sample peak (dBFS)

ffmpeg is looked up at dependencies/ffmpeg/ffmpeg.exe beside the repo root,
then on PATH. The `run` callable is injected so tests never start a process.
"""
import argparse
import math
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
EDGE_TOL = 0.1          # seconds: a black segment this close to 0 or the end counts as leading/trailing
DURATION_TOL = 0.2      # seconds: allowed gap between expected and verified output length
DEFAULT_MIN_BLACK = 0.1
DEFAULT_PIX_TH = 0.1
DEFAULT_SCORE = 0.5

BLACK_RE = re.compile(
    r"black_start:([0-9.]+)(?:\s+black_end:([0-9.]+))?(?:\s+black_duration:([0-9.]+))?"
)
LUFS_RE = re.compile(r"^\s*I:\s*(-?[0-9.]+|-inf)\s+LUFS", re.M)
PEAK_RE = re.compile(r"^\s*Peak:\s*(-?[0-9.]+|-inf)\s+dBFS", re.M)
PEAK_CEILING_DB = -1.0  # dBFS: boosts never push the sample peak past this
LIMIT = 0.89            # linear (-1 dBFS) limiter ceiling used after a boost
SCENE_RE = re.compile(r"pts_time:([0-9]+(?:\.[0-9]+)?)")


class ToolError(RuntimeError):
    """A failed ffmpeg/ffprobe step; main() prints it and exits 1."""


def default_run(args):
    """Run a process and capture output. `run` returns an object with returncode/stdout/stderr."""
    # CREATE_NO_WINDOW keeps the child from flashing a console when launched under pythonw.
    return subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace",
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


# ---- binary lookup ---------------------------------------------------------

def find_ffmpeg(repo_root=REPO_ROOT, which=shutil.which):
    local = Path(repo_root) / "dependencies" / "ffmpeg" / "ffmpeg.exe"
    if local.exists():
        return str(local)
    return which("ffmpeg")


def freshen(ffmpeg_path, repo_root=REPO_ROOT, resolver=None):
    """Trigger ffkit's freshness check for the kit's own binary. Never blocks, never raises.

    resolve(defer_to_exit=True) only reads the state file now; a stale binary gets a detached
    updater at interpreter exit, after the task. A PATH ffmpeg is not ours to update.
    """
    try:
        if not ffmpeg_path:
            return
        kit_dir = Path(repo_root) / "dependencies" / "ffmpeg"
        if Path(ffmpeg_path).parent != kit_dir:
            return
        if resolver is None:
            import ffkit_update
            resolver = ffkit_update.resolve
        resolver(kit_dir, defer_to_exit=True)
    except Exception:
        pass


def find_ffprobe(repo_root=REPO_ROOT, which=shutil.which):
    local = Path(repo_root) / "dependencies" / "ffmpeg" / "ffprobe.exe"
    if local.exists():
        return str(local)
    return which("ffprobe")


# ---- pure parsers and helpers ----------------------------------------------

def parse_blackdetect(stderr):
    """Return [(start, end)] from blackdetect log lines. A tail line with only black_duration gets end = start + duration."""
    segments = []
    for m in BLACK_RE.finditer(stderr):
        start = float(m.group(1))
        if m.group(2) is not None:
            end = float(m.group(2))
        elif m.group(3) is not None:
            end = round(start + float(m.group(3)), 6)
        else:
            continue
        segments.append((start, end))
    return segments


def parse_scene_times(stderr):
    """Return the pts_time values reported by showinfo, in log order."""
    return [float(t) for t in SCENE_RE.findall(stderr)]


def parse_duration(text):
    """Parse one ffprobe duration value. Returns None when it is not a finite number."""
    try:
        value = float(text.strip())
    except ValueError:
        return None
    if not math.isfinite(value) or value < 0:
        return None
    return value


def keep_range(segments, duration, start=None, end=None):
    """Return (start, end) to keep. Explicit start/end win; otherwise a black segment at 0 is cut from the front
    and one ending at the duration is cut from the back. Mid-clip black is kept."""
    lead = [e for s, e in segments if s <= EDGE_TOL]
    tail = [s for s, e in segments if e >= duration - EDGE_TOL]
    a = start if start is not None else (max(lead) if lead else 0.0)
    b = end if end is not None else (min(tail) if tail else duration)
    if not (0 <= a < b <= duration):
        raise ValueError(f"invalid keep range {a:.3f}-{b:.3f} for duration {duration:.3f}")
    return a, b


def parse_time(text):
    """'90', '2:34', '8:25.5' or '1:02:03' to seconds."""
    parts = text.strip().split(":")
    if not 1 <= len(parts) <= 3:
        raise ValueError(f"bad time: {text!r}")
    try:
        nums = [float(p) for p in parts]
    except ValueError:
        raise ValueError(f"bad time: {text!r}") from None
    seconds = 0.0
    for n in nums:
        seconds = seconds * 60 + n
    return seconds


def parse_volume_db(text):
    """'2.5x' (multiplier), '+6dB'/'-10dB', '50%' or 'half'/'double' to a gain in dB."""
    t = text.strip().lower()
    try:
        if t == "half":
            return 20 * math.log10(0.5)
        if t == "double":
            return 20 * math.log10(2)
        if t.endswith("db"):
            return float(t[:-2])
        if t.endswith("x"):
            factor = float(t[:-1])
        elif t.endswith("%"):
            factor = float(t[:-1]) / 100
        else:
            raise ValueError
    except ValueError:
        raise ValueError(f"bad volume {text!r}: use 2.5x, +6dB, -10dB, 50%, half or double") from None
    if factor <= 0:
        raise ValueError(f"bad volume {text!r}: must be above zero")
    return 20 * math.log10(factor)


def parse_loudness(stderr):
    """Return (integrated LUFS, sample peak dBFS) from the last ebur128 summary, or None."""
    lufs, peak = LUFS_RE.findall(stderr), PEAK_RE.findall(stderr)
    if not lufs or not peak:
        return None
    return float(lufs[-1]), float(peak[-1])


def gain_for_target(lufs, peak, target, ceiling=PEAK_CEILING_DB):
    """dB of gain to reach `target` LUFS without the sample peak passing `ceiling` dBFS."""
    return min(target - lufs, ceiling - peak)


def audio_filter(gain_db=None, fade_in=None, fade_out=None, out_duration=None):
    """Build the -af chain, or None when there is nothing to do. A boost adds a peak limiter."""
    parts = []
    if gain_db is not None and abs(gain_db) > 1e-9:
        parts.append(f"volume={gain_db:.2f}dB")
        if gain_db > 0:
            parts.append(f"alimiter=limit={LIMIT}:level=disabled")
    if fade_in:
        parts.append(f"afade=t=in:st=0:d={fade_in:g}")
    if fade_out:
        parts.append(f"afade=t=out:st={out_duration - fade_out:.3f}:d={fade_out:g}")
    return ",".join(parts) or None


def video_filter(fade_in=None, fade_out=None, out_duration=None):
    parts = []
    if fade_in:
        parts.append(f"fade=t=in:st=0:d={fade_in:g}")
    if fade_out:
        parts.append(f"fade=t=out:st={out_duration - fade_out:.3f}:d={fade_out:g}")
    return ",".join(parts) or None


def unique_path(path):
    """Return path, or name_1.ext, name_2.ext, ... so an existing file is never overwritten."""
    p = Path(path)
    if not p.exists():
        return p
    n = 1
    while True:
        candidate = p.with_name(f"{p.stem}_{n}{p.suffix}")
        if not candidate.exists():
            return candidate
        n += 1


# ---- ffmpeg/ffprobe command builders ---------------------------------------

def black_argv(ffmpeg, video, min_duration, threshold):
    return [ffmpeg, "-hide_banner", "-i", video,
            "-vf", f"blackdetect=d={min_duration:g}:pix_th={threshold:g}",
            "-an", "-f", "null", "-"]


def detect_black(run, ffmpeg, video, min_duration=DEFAULT_MIN_BLACK, threshold=DEFAULT_PIX_TH):
    res = run(black_argv(ffmpeg, video, min_duration, threshold))
    if res.returncode != 0:
        raise ToolError(f"blackdetect failed: {res.stderr.strip()[-300:]}")
    return parse_blackdetect(res.stderr)


def probe_duration(run, ffprobe, path):
    argv = [ffprobe, "-v", "error", "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1", str(path)]
    res = run(argv)
    if res.returncode != 0:
        raise ToolError(f"ffprobe failed for {path}")
    value = parse_duration(res.stdout)
    if value is None:
        raise ToolError(f"could not read duration of {path}")
    return value


# ---- subcommands ------------------------------------------------------------

def cmd_black(args, run, ffmpeg, ffprobe):
    for start, end in detect_black(run, ffmpeg, args.video, args.min_duration, args.threshold):
        print(f"{start:.3f} {end:.3f}")
    return 0


def cmd_scenes(args, run, ffmpeg, ffprobe):
    res = run([ffmpeg, "-hide_banner", "-i", args.video,
               "-vf", f"select='gt(scene,{args.score:g})',showinfo", "-an", "-f", "null", "-"])
    if res.returncode != 0:
        raise ToolError(f"scene detection failed: {res.stderr.strip()[-300:]}")
    for t in parse_scene_times(res.stderr):
        if args.after is None or t > args.after:
            print(f"{t:.3f}")
    return 0


def _sheet_number(path):
    digits = re.sub(r"\D", "", path.stem)
    return int(digits) if digits else 0


def cmd_sheet(args, run, ffmpeg, ffprobe):
    """One sheet per cols*rows tiles, so the whole video is covered.

    Sheet 1 takes the given name, later ones `<stem>_p2<ext>`, `<stem>_p3<ext>`;
    ffmpeg writes into a temp folder beside the output and each file is moved
    to a unique path, so nothing existing is ever overwritten.
    """
    requested = Path(args.out)
    requested.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=".sheet-", dir=requested.parent))
    try:
        res = run([ffmpeg, "-hide_banner", "-i", args.video,
                   "-vf", f"fps=1/{args.every:g},scale=240:-1,tile={args.cols}x{args.rows}",
                   "-q:v", "8", str(tmp / f"p%d{requested.suffix}")])
        if res.returncode != 0:
            raise ToolError(f"sheet failed: {res.stderr.strip()[-300:]}")
        parts = sorted((p for p in tmp.iterdir() if p.is_file() and p.stat().st_size > 0), key=_sheet_number)
        if not parts:
            raise ToolError(f"sheet was not written: {requested}")
        for i, part in enumerate(parts, start=1):
            name = requested if i == 1 else requested.with_name(f"{requested.stem}_p{i}{requested.suffix}")
            dest = unique_path(name)
            part.replace(dest)
            print(f"{dest} {dest.stat().st_size} bytes")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return 0


def cmd_trim_black(args, run, ffmpeg, ffprobe):
    if not ffprobe:
        raise ToolError("ffprobe not found (dependencies/ffmpeg/ffprobe.exe or PATH)")
    duration = probe_duration(run, ffprobe, args.video)
    segments = []
    if args.start is None or args.end is None:
        segments = detect_black(run, ffmpeg, args.video)
    start, end = keep_range(segments, duration, args.start, args.end)
    out = unique_path(args.out)
    res = run([ffmpeg, "-hide_banner", "-i", args.video,
               "-ss", f"{start:.3f}", "-to", f"{end:.3f}",
               "-c:v", "libx264", "-c:a", "aac", str(out)])
    if res.returncode != 0:
        raise ToolError(f"encode failed: {res.stderr.strip()[-300:]}")
    if not out.exists():
        raise ToolError(f"output was not written: {out}")
    expected = end - start
    got = probe_duration(run, ffprobe, out)
    if abs(got - expected) > DURATION_TOL:
        raise ToolError(f"duration mismatch: expected {expected:.3f}s, got {got:.3f}s")
    print(f"{out} {got:.3f}s")
    return 0


def measure_loudness(run, ffmpeg, video, start=None, end=None):
    argv = [ffmpeg, "-hide_banner"]
    if start is not None:
        argv += ["-ss", f"{start:.3f}"]
    if end is not None:
        argv += ["-to", f"{end:.3f}"]
    argv += ["-i", video, "-vn", "-af", "ebur128=peak=sample", "-f", "null", "-"]
    res = run(argv)
    if res.returncode != 0:
        raise ToolError(f"loudness measure failed: {res.stderr.strip()[-300:]}")
    found = parse_loudness(res.stderr)
    if found is None:
        raise ToolError("could not read loudness (no audio track?)")
    return found


def cmd_loudness(args, run, ffmpeg, ffprobe):
    lufs, peak = measure_loudness(run, ffmpeg, args.video)
    print(f"{lufs:.1f} LUFS  {peak:.1f} dBFS peak")
    return 0


def cmd_edit(args, run, ffmpeg, ffprobe):
    if not ffprobe:
        raise ToolError("ffprobe not found (dependencies/ffmpeg/ffprobe.exe or PATH)")
    start = parse_time(args.start) if args.start else None
    end = parse_time(args.end) if args.end else None
    gain = parse_volume_db(args.volume) if args.volume else None
    if gain is not None and args.target_lufs is not None:
        raise ToolError("use --volume or --target-lufs, not both")
    if not any([start is not None, end is not None, gain is not None, args.target_lufs is not None,
                args.fade_in, args.fade_out]):
        raise ToolError("nothing to do: give --start/--end, --volume, --target-lufs or --fade-in/--fade-out")
    total = probe_duration(run, ffprobe, args.video)
    a = start or 0.0
    b = end if end is not None else total
    if not (0 <= a < b <= total + DURATION_TOL):
        raise ToolError(f"invalid range {a:.3f}-{b:.3f} for duration {total:.3f}")
    trimmed = start is not None or end is not None
    out_dur = b - a
    for name, fade in (("--fade-in", args.fade_in), ("--fade-out", args.fade_out)):
        if fade is not None and not (0 <= fade <= out_dur):
            raise ToolError(f"{name} {fade:g}s must be between 0 and the output duration {out_dur:.3f}s")
    if args.target_lufs is not None:
        lufs, peak = measure_loudness(run, ffmpeg, args.video, start, end)
        gain = gain_for_target(lufs, peak, args.target_lufs)
        print(f"measured {lufs:.1f} LUFS, {peak:.1f} dBFS peak; applying {gain:+.1f} dB")
    af = audio_filter(gain, args.fade_in, args.fade_out, out_dur)
    vf = video_filter(args.fade_in, args.fade_out, out_dur)
    out = unique_path(args.out)
    argv = [ffmpeg, "-hide_banner", "-y"]
    if trimmed:
        argv += ["-ss", f"{a:.3f}", "-to", f"{b:.3f}"]
    argv += ["-i", args.video]
    if vf or trimmed:
        argv += ["-c:v", "libx264", "-crf", "18", "-preset", "medium"]
    else:
        argv += ["-c:v", "copy"]
    if vf:
        argv += ["-vf", vf]
    if af:
        argv += ["-af", af, "-c:a", "aac", "-b:a", "192k"]
    else:
        argv += ["-c:a", "aac", "-b:a", "192k"] if trimmed else ["-c:a", "copy"]
    argv.append(str(out))
    res = run(argv)
    if res.returncode != 0:
        raise ToolError(f"edit failed: {res.stderr.strip()[-300:]}")
    if not out.exists():
        raise ToolError(f"output was not written: {out}")
    got = probe_duration(run, ffprobe, out)
    if abs(got - out_dur) > DURATION_TOL:
        raise ToolError(f"duration mismatch: expected {out_dur:.3f}s, got {got:.3f}s")
    print(f"{out} {got:.3f}s")
    return 0


COMMANDS = {
    "edit": cmd_edit,
    "loudness": cmd_loudness,
    "black": cmd_black,
    "scenes": cmd_scenes,
    "sheet": cmd_sheet,
    "trim-black": cmd_trim_black,
}


def build_parser():
    parser = argparse.ArgumentParser(description="ffmpeg helper: black detection, scenes, contact sheets, black trim.")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("black", help="list black segments as 'start end' lines")
    p.add_argument("video")
    p.add_argument("--min-duration", type=float, default=DEFAULT_MIN_BLACK)
    p.add_argument("--threshold", type=float, default=DEFAULT_PIX_TH)

    p = sub.add_parser("scenes", help="list scene-change times in seconds")
    p.add_argument("video")
    p.add_argument("--after", type=float, default=None)
    p.add_argument("--score", type=float, default=DEFAULT_SCORE)

    p = sub.add_parser("sheet", help="write a tiled contact sheet JPG")
    p.add_argument("video")
    p.add_argument("out")
    p.add_argument("--every", type=float, default=3)
    p.add_argument("--cols", type=int, default=5)
    p.add_argument("--rows", type=int, default=4)

    p = sub.add_parser("trim-black", help="cut leading/trailing black and re-encode")
    p.add_argument("video")
    p.add_argument("out")
    p.add_argument("--start", type=float, default=None)
    p.add_argument("--end", type=float, default=None)

    p = sub.add_parser("edit", help="trim, change volume or loudness, fade in/out (video and audio)")
    p.add_argument("video")
    p.add_argument("out")
    p.add_argument("--start", help="start time: seconds or m:ss or h:mm:ss")
    p.add_argument("--end", help="end time, same formats")
    p.add_argument("--volume", help="2.5x, +6dB, -10dB, 50%%, half or double (boosts get a peak limiter)")
    p.add_argument("--target-lufs", type=float, help="measure, then gain to this loudness without clipping (e.g. -16)")
    p.add_argument("--fade-in", type=float, help="seconds, from black and silence")
    p.add_argument("--fade-out", type=float, help="seconds, to black and silence")

    p = sub.add_parser("loudness", help="print integrated loudness (LUFS) and sample peak (dBFS)")
    p.add_argument("video")
    return parser


def main(argv=None, run=None, ffmpeg=None, ffprobe=None):
    args = build_parser().parse_args(argv)
    run = run or default_run
    if ffmpeg is None:
        ffmpeg = find_ffmpeg()
        freshen(ffmpeg)
    ffprobe = ffprobe or find_ffprobe()
    if not ffmpeg:
        print("ERROR: ffmpeg not found (dependencies/ffmpeg/ffmpeg.exe or PATH)", file=sys.stderr)
        return 1
    try:
        return COMMANDS[args.command](args, run, ffmpeg, ffprobe)
    except (OSError, ValueError, ToolError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
