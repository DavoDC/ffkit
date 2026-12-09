"""ffkit's own entrypoints trigger the ffmpeg freshness check, and it never blocks a task.

Before this only a consumer repo ever called ffkit_update.resolve, so the kit's
binary went 267 h without a check while vidtools and FFMPEG-Kit.ps1 kept using it.
"""
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import vidtools as vt

PS1 = ROOT / "scripts" / "FFMPEG-Kit.ps1"


class Resolver:
    def __init__(self, exc=None):
        self.calls = []
        self.exc = exc

    def __call__(self, live=None, **kw):
        self.calls.append((Path(live), kw))
        if self.exc:
            raise self.exc
        return Path(live) / "ffmpeg.exe"


def test_freshen_resolves_the_kit_binary_at_exit(tmp_path):
    local = tmp_path / "dependencies" / "ffmpeg" / "ffmpeg.exe"
    r = Resolver()
    vt.freshen(str(local), repo_root=tmp_path, resolver=r)
    assert r.calls == [(local.parent, {"defer_to_exit": True})]


def test_freshen_ignores_a_path_ffmpeg(tmp_path):
    r = Resolver()
    vt.freshen(r"C:\tools\ffmpeg\bin\ffmpeg.exe", repo_root=tmp_path, resolver=r)
    vt.freshen(None, repo_root=tmp_path, resolver=r)
    assert r.calls == []


def test_freshen_never_raises(tmp_path):
    local = tmp_path / "dependencies" / "ffmpeg" / "ffmpeg.exe"
    vt.freshen(str(local), repo_root=tmp_path, resolver=Resolver(exc=OSError("lock busy")))


def test_freshen_default_resolver_is_the_updater(tmp_path, monkeypatch):
    import ffkit_update
    r = Resolver()
    monkeypatch.setattr(ffkit_update, "resolve", r)
    local = tmp_path / "dependencies" / "ffmpeg" / "ffmpeg.exe"
    vt.freshen(str(local), repo_root=tmp_path)
    assert r.calls == [(local.parent, {"defer_to_exit": True})]


def _run_main_unpinned(monkeypatch, capsys, ffmpeg_arg):
    seen = []
    monkeypatch.setattr(vt, "freshen", lambda path, **kw: seen.append(path))
    monkeypatch.setattr(vt, "find_ffmpeg", lambda *a, **k: "KIT-ffmpeg")
    monkeypatch.setattr(vt, "find_ffprobe", lambda *a, **k: "KIT-ffprobe")

    class R:
        returncode, stdout, stderr = 0, "", ""

    vt.main(["black", "in.mp4"], run=lambda args: R(), ffmpeg=ffmpeg_arg, ffprobe=ffmpeg_arg and "P")
    capsys.readouterr()
    return seen


def test_main_freshens_the_binary_it_found(monkeypatch, capsys):
    assert _run_main_unpinned(monkeypatch, capsys, None) == ["KIT-ffmpeg"]


def test_main_skips_freshen_for_an_injected_binary(monkeypatch, capsys):
    assert _run_main_unpinned(monkeypatch, capsys, "INJECTED") == []


# ---- FFMPEG-Kit.ps1 --------------------------------------------------------

def _ps1():
    return PS1.read_text(encoding="utf-8-sig")


def test_ps1_starts_the_check_detached_and_guarded():
    text = _ps1()
    m = re.search(r"function Start-FreshnessCheck\b.*?\n\}", text, re.S)
    assert m, "Start-FreshnessCheck function missing"
    body = m.group(0)
    assert "ffkit_update.py" in body and "--check" in body
    assert "Start-Process" in body and "-Wait" not in body
    assert "try" in body and "catch" in body


def test_ps1_calls_the_check_only_for_the_kit_folder_binary():
    text = _ps1()
    locate = text.index("$ffmpegExe  = Find-InDir $FfmpegDir \"ffmpeg.exe\"")
    call = text.index("Start-FreshnessCheck", text.index("function Start-FreshnessCheck") + 30)
    system_fallback = text.index("$sysFF = Get-Command \"ffmpeg\"")
    assert locate < call < system_fallback


def test_ps1_still_parses():
    ps = shutil.which("powershell")
    if not ps:
        pytest.skip("no powershell")
    cmd = ("$e=$null;[void][System.Management.Automation.Language.Parser]::ParseFile('%s',[ref]$null,[ref]$e);"
           "$e.Count" % str(PS1).replace("'", "''"))
    out = subprocess.run([ps, "-NoProfile", "-Command", cmd], capture_output=True, text=True, timeout=60,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert out.stdout.strip() == "0", out.stdout + out.stderr
