"""The ffmpeg updater and the PS1 first-run download verify the official SHA-256 and fail closed.

The updater runs on every kit call, so a tampered or truncated archive must never reach the
live folder. gyan.dev publishes `<archive>.sha256` (bare 64-char hex) beside each build. When
that checksum cannot be fetched, or does not match, the current binary is kept.
"""
import hashlib
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))
import ffkit_update as up
from test_ffkit_update import Base

PS1 = ROOT / "scripts" / "FFMPEG-Kit.ps1"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
ZIP_BYTES = b"partial-zip"  # what the test Fake's download writes
GOOD = hashlib.sha256(ZIP_BYTES).hexdigest()


# ---- updater: pure checksum helpers -----------------------------------------

def test_checksum_url_is_the_download_url_plus_sha256():
    assert up.CHECKSUM_URL == up.DOWNLOAD_URL + ".sha256"


@pytest.mark.parametrize("text,want", [
    (GOOD, GOOD),
    (GOOD.upper() + "\n", GOOD),
    ("  " + GOOD + "  ffmpeg-release-essentials.zip\r\n", GOOD),
    ("", None),
    (None, None),
    (GOOD[:-1], None),
    (GOOD + "0", None),
    ("g" * 64, None),
    ("<html>404 not found</html>", None),
])
def test_parse_sha256(text, want):
    assert up.parse_sha256(text) == want


def test_file_sha256_hashes_the_whole_file():
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / "a.zip"
        p.write_bytes(ZIP_BYTES * 300000)
        assert up.file_sha256(p) == hashlib.sha256(ZIP_BYTES * 300000).hexdigest()


def test_real_deps_wire_the_checksum_fetch():
    assert up.real_deps().checksum is up.fetch_checksum


# ---- updater: run_update fails closed ----------------------------------------

class TestIntegrity(Base):
    def test_matching_checksum_updates(self):
        self.fake.checksum = GOOD
        self.assertEqual(up.run_update(self.paths, self.fake.deps()), "updated")
        self.assertEqual((self.live_dir / "ffmpeg.exe").read_bytes(), b"NEW-ffmpeg")

    def test_checksum_is_asked_for_the_download_url(self):
        self.fake.checksum = GOOD
        up.run_update(self.paths, self.fake.deps())
        self.assertEqual(self.fake.checksum_urls, [up.DOWNLOAD_URL])

    def test_mismatch_keeps_the_current_binary(self):
        self.fake.checksum = "0" * 64
        self.assertEqual(up.run_update(self.paths, self.fake.deps()), "checksum_mismatch")
        self.assert_live_is_old()
        self.assertNotIn("extract", self.fake.calls)
        self.assertNotIn("replace", self.fake.calls)
        self.assertFalse(self.paths.zip.exists(), "rejected archive must be removed")
        self.assertFalse(self.paths.new.exists())
        self.assertIn("checksum_mismatch", self.read_state()["last_result"])
        log = self.paths.log.read_text(encoding="utf-8")
        self.assertIn("EVENT=update_rejected", log)
        self.assertIn("checksum", log)

    def test_unavailable_checksum_fails_closed_before_downloading(self):
        self.fake.checksum = None
        self.assertEqual(up.run_update(self.paths, self.fake.deps()), "checksum_unavailable")
        self.assert_live_is_old()
        self.assertNotIn("download", self.fake.calls)
        self.assertNotIn("replace", self.fake.calls)
        self.assertFalse(self.paths.new.exists())
        self.assertIn("EVENT=update_rejected", self.paths.log.read_text(encoding="utf-8"))

    def test_checksum_fetch_that_raises_fails_closed(self):
        self.fake.checksum = OSError("dns failure")
        self.assertEqual(up.run_update(self.paths, self.fake.deps()), "checksum_unavailable")
        self.assert_live_is_old()
        self.assertNotIn("download", self.fake.calls)


# ---- FFMPEG-Kit.ps1 first-run download ----------------------------------------

def _install_block():
    text = PS1.read_text(encoding="utf-8-sig")
    start = text.index("FFmpeg not found - downloading")
    end = text.index('$ffprobeExe = Find-InDir $FfmpegDir "ffprobe.exe"', start)
    return text, text[start:end]


def test_ps1_uses_one_download_source():
    text, block = _install_block()
    assert "api.github.com" not in text
    assert "codexffmpeg" not in text
    assert "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials." in block


def test_ps1_verifies_sha256_before_extracting():
    _, block = _install_block()
    assert "function Confirm-ArchiveHash" in PS1.read_text(encoding="utf-8-sig")
    assert ".sha256" in block
    check = block.index("Confirm-ArchiveHash")
    first_extract = min(block.index("& $7zExe x"), block.index("Expand-Archive"))
    assert check < first_extract, "hash must be checked before any extraction"


def test_ps1_checks_both_extract_paths():
    _, block = _install_block()
    seven = block.index("& $7zExe x")
    assert "$extractExit = $LASTEXITCODE" in block[seven:seven + 200]
    expand = block[block.index("Expand-Archive"):]
    assert "-ErrorAction Stop" in expand.splitlines()[0], "Expand-Archive must throw on a bad archive"
    assert "catch" in block[block.index("Expand-Archive") - 200:block.index("Expand-Archive") + 300]


def _run_confirm(archive, sha_text):
    ps = shutil.which("powershell")
    if not ps:
        pytest.skip("no powershell")
    text = PS1.read_text(encoding="utf-8-sig")
    m = re.search(r"function Confirm-ArchiveHash\b.*?\n\s*\}\s*\n", text, re.S)
    assert m, "Confirm-ArchiveHash function missing"
    with tempfile.TemporaryDirectory() as tmp:
        fn = Path(tmp) / "fn.ps1"
        fn.write_text(m.group(0), encoding="utf-8")
        sha = Path(tmp) / "sha.txt"
        sha.write_text(sha_text, encoding="utf-8")
        cmd = (". '%s'; Confirm-ArchiveHash -Path '%s' -ShaText (Get-Content -Raw '%s')"
               % (fn, archive, sha))
        out = subprocess.run([ps, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", cmd],
                             capture_output=True, text=True, timeout=60, creationflags=NO_WINDOW)
    return out.stdout.strip().splitlines()[-1] if out.stdout.strip() else out.stderr


@pytest.mark.parametrize("sha_text,want", [
    (GOOD, "True"),
    (GOOD.upper() + "  ffmpeg-release-essentials.zip\r\n", "True"),
    ("0" * 64, "False"),
    ("<html>not found</html>", "False"),
    (" ", "False"),
])
def test_ps1_confirm_archive_hash(sha_text, want):
    with tempfile.TemporaryDirectory() as tmp:
        archive = Path(tmp) / "ffmpeg-dl.zip"
        archive.write_bytes(ZIP_BYTES)
        assert _run_confirm(archive, sha_text) == want
