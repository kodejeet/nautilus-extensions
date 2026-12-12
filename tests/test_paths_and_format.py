import os

import pytest


def test_normalize_path_accepts_absolute_paths(fs):
    assert fs.normalize_path("/tmp/example") == "/tmp/example"
    assert fs.normalize_path("/tmp/a/../b") == "/tmp/b"
    assert fs.normalize_path("/tmp//a/") == "/tmp/a"
    assert fs.normalize_path("//tmp/a/") == "/tmp/a"


@pytest.mark.parametrize(
    "value",
    [None, "", "relative/path", "tmp/example", "/tmp/bad\x00name", 42],
)
def test_normalize_path_rejects_invalid_values(fs, value):
    assert fs.normalize_path(value) is None


@pytest.mark.parametrize(
    ("size", "expected"),
    [
        (0, "0 bytes"),
        (1, "1 byte"),
        (999, "999 bytes"),
        (1000, "1000 bytes"),
        (1023, "1023 bytes"),
        (4_703_990_926, "4.4 GiB"),
        (27_400_000_000, "25.5 GiB"),
    ],
)
def test_format_bytes_uses_glib_units(fs, size, expected):
    assert fs.format_bytes(size) == expected


def test_format_bytes_returns_none_for_invalid_input(fs):
    assert fs.format_bytes(None) is None
    assert fs.format_bytes("not-a-number") is None


def test_gvfs_runtime_paths_are_treated_as_remote(fs, monkeypatch, tmp_path):
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    monkeypatch.setattr(fs.GLib, "get_user_runtime_dir", lambda: str(runtime))
    path = os.path.join(str(runtime), "gvfs", "smb-share", "folder")
    assert fs._is_remote_or_unsupported(path, {"/": "ext4"}) is True


def test_local_tmp_path_is_not_remote(fs, tmp_path):
    assert fs._is_remote_or_unsupported(str(tmp_path), fs._mounts()) is False
