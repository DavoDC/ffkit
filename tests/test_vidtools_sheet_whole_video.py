"""A contact sheet covers the whole video, not just the first cols*rows*every seconds.

`-frames:v 1` once kept only the first tile grid (60 s at the defaults), so a
171 s reel lost its last 110 s. Sheet 1 keeps the given name; later sheets are
`<stem>_p2<ext>`, `<stem>_p3<ext>`, never overwriting an existing file.
"""
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))
import vidtools as vt


class Result:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class MultiSheetFake:
    """Injected ffmpeg that writes `count` numbered files for a %d output pattern."""

    def __init__(self, count):
        self.count = count
        self.calls = []

    def __call__(self, args):
        self.calls.append(list(args))
        pattern = args[-1]
        if "%d" not in pattern:  # a single-file command writes one file, like real ffmpeg
            Path(pattern).write_bytes(b"s" * 101)
            return Result(0, "", "")
        for n in range(1, self.count + 1):
            Path(pattern % n).write_bytes(b"s" * (100 + n))
        return Result(0, "", "")


def run_sheet(argv, fake, capsys):
    code = vt.main(argv, run=fake, ffmpeg="FAKE-ffmpeg", ffprobe="FAKE-ffprobe")
    return code, capsys.readouterr().out


def test_sheet_command_has_no_single_frame_cap_and_numbered_pattern(tmp_path, capsys):
    fake = MultiSheetFake(1)
    code, _ = run_sheet(["sheet", "in.mp4", str(tmp_path / "sheet.jpg")], fake, capsys)
    assert code == 0
    argv = fake.calls[0]
    assert "-frames:v" not in argv
    assert "%d" in Path(argv[-1]).name


def test_three_sheets_written_and_every_path_printed(tmp_path, capsys):
    fake = MultiSheetFake(3)
    code, out = run_sheet(["sheet", "in.mp4", str(tmp_path / "sheet.jpg")], fake, capsys)
    assert code == 0
    expected = [tmp_path / "sheet.jpg", tmp_path / "sheet_p2.jpg", tmp_path / "sheet_p3.jpg"]
    for p in expected:
        assert p.exists(), p
    printed = [line.split(" ")[0] for line in out.splitlines()]
    assert printed == [str(p) for p in expected]
    assert (tmp_path / "sheet_p3.jpg").read_bytes() == b"s" * 103


def test_no_temp_files_left_beside_output(tmp_path, capsys):
    fake = MultiSheetFake(2)
    run_sheet(["sheet", "in.mp4", str(tmp_path / "sheet.jpg")], fake, capsys)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["sheet.jpg", "sheet_p2.jpg"]


def test_later_sheets_never_overwrite_existing_files(tmp_path, capsys):
    (tmp_path / "sheet.jpg").write_bytes(b"old1")
    (tmp_path / "sheet_p2.jpg").write_bytes(b"old2")
    fake = MultiSheetFake(2)
    code, _ = run_sheet(["sheet", "in.mp4", str(tmp_path / "sheet.jpg")], fake, capsys)
    assert code == 0
    assert (tmp_path / "sheet.jpg").read_bytes() == b"old1"
    assert (tmp_path / "sheet_p2.jpg").read_bytes() == b"old2"
    assert (tmp_path / "sheet_1.jpg").exists()
    assert (tmp_path / "sheet_p2_1.jpg").exists()


def test_real_ffmpeg_70s_video_gives_two_sheets(tmp_path, capsys):
    ffmpeg = vt.find_ffmpeg()
    if not ffmpeg:
        pytest.skip("no ffmpeg")
    video = tmp_path / "v.mp4"
    subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                    "-i", "testsrc=duration=70:size=320x240:rate=5", "-pix_fmt", "yuv420p", str(video)],
                   check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    out = tmp_path / "s.jpg"
    code = vt.main(["sheet", str(video), str(out)], run=vt.default_run, ffmpeg=ffmpeg, ffprobe=vt.find_ffprobe())
    assert code == 0
    assert sorted(p.name for p in tmp_path.glob("s*.jpg")) == ["s.jpg", "s_p2.jpg"]
