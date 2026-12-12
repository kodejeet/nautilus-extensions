import os
import shutil
import subprocess
from types import SimpleNamespace

import pytest


def reference(*paths):
    result = subprocess.check_output(["du", "-scx", "-B1", "--", *paths])
    return int(result.rstrip(b"\n").rsplit(b"\n", 1)[-1].split(b"\t")[0])


@pytest.mark.skipif(not shutil.which("du"), reason="requires coreutils du")
def test_disk_usage_matches_du_and_rechecks_nested_changes(fs, tmp_path):
    root = tmp_path / "series\nwith spaces"
    season = root / "Season 1"
    season.mkdir(parents=True)
    video = season / "sparse.mkv"
    with video.open("wb") as handle:
        handle.truncate(128 * 1024 * 1024)
    (root / "link").symlink_to(tmp_path, target_is_directory=True)
    before = fs._scan_size((str(root),))
    assert before == reference(root)
    assert before < video.stat().st_size
    old_mtime = root.stat().st_mtime_ns

    with video.open("r+b") as handle:
        handle.write(b"x" * 32_768)
        handle.flush()
        os.fsync(handle.fileno())
    assert root.stat().st_mtime_ns == old_mtime
    assert fs._scan_size((str(root),)) == reference(root) > before


@pytest.mark.skipif(not shutil.which("du"), reason="requires coreutils du")
def test_group_uses_one_hardlink_accounting_pass(fs, tmp_path):
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    (first / "episode").write_bytes(b"x" * 8192)
    os.link(first / "episode", second / "episode")
    group = fs._scan_size((str(first), str(second)))
    assert group == reference(first, second)
    assert group < reference(first) + reference(second)


@pytest.mark.parametrize(
    ("output", "returncode", "expected"),
    [
        (b"4096\t/tmp/folder\x004096\ttotal\0", 0, 4096),
        (b"0\t/tmp/folder\x000\ttotal\0", 0, 0),
        (b"4096\t/tmp/folder\x004096\ttotal\0", 1, None),
        (b"4096\t/tmp/folder\0", 0, None),
        (b"bad\ttotal\0", 0, None),
    ],
)
def test_scan_requires_a_complete_total(fs, monkeypatch, tmp_path, output, returncode, expected):
    monkeypatch.setattr(fs.shutil, "which", lambda _: "/usr/bin/du")
    monkeypatch.setattr(
        fs.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(stdout=output, returncode=returncode),
    )
    assert fs._scan_size((str(tmp_path),)) == expected


def test_scan_reports_timeout_as_unavailable(fs, monkeypatch, tmp_path):
    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(["du"], 1)

    monkeypatch.setattr(fs.shutil, "which", lambda _: "/usr/bin/du")
    monkeypatch.setattr(fs.subprocess, "run", timeout)
    assert fs._scan_size((str(tmp_path),)) is None


def test_scan_discards_result_when_root_replaced(fs, monkeypatch, tmp_path):
    root = tmp_path / "folder"
    root.mkdir()

    def replace(*args, **kwargs):
        root.rename(tmp_path / "old")
        root.mkdir()
        return SimpleNamespace(stdout=b"4096\ttotal\0", returncode=0)

    monkeypatch.setattr(fs.shutil, "which", lambda _: "/usr/bin/du")
    monkeypatch.setattr(fs.subprocess, "run", replace)
    assert fs._scan_size((str(root),)) is None


def test_scan_rejects_remote_paths_and_symlink_targets(fs, monkeypatch, tmp_path):
    symlink = tmp_path / "link"
    symlink.symlink_to(tmp_path, target_is_directory=True)
    remote = str(tmp_path / "remote")
    monkeypatch.setattr(fs, "_mounts", lambda: {"/": "ext4", remote: "nfs4"})

    def no_scan(*_args, **_kwargs):
        pytest.fail("unsupported path reached du")

    monkeypatch.setattr(fs.subprocess, "run", no_scan)
    assert fs._scan_size((str(symlink),)) is None
    assert fs._scan_size((remote,)) is None
