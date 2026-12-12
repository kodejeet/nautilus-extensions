from types import SimpleNamespace

from gi.repository import Gtk, Nautilus
from helpers import FakeWidget


def test_column_provider_metadata(fs):
    provider = object.__new__(fs.FolderSizeColumnProvider)
    columns = provider.get_columns()
    assert len(columns) == 1
    column = columns[0]
    assert column.name == "NautilusPython::folder_size_column"
    assert column.attribute == "folder_size"
    assert column.label == "Folder Size"
    assert column.description


def provider_with_core(fs, visible=True):
    provider = object.__new__(fs.FolderSizeInfoProvider)
    core = object.__new__(fs.Core)
    core.column_waiters = {}
    core.column_is_visible = lambda _path: visible
    requests = []
    core.engine = SimpleNamespace(
        request=lambda paths, callback, **kwargs: requests.append(
            (paths, callback, kwargs["wanted"])
        )
    )
    provider.core = core
    return provider, requests


def test_column_shows_only_newly_scanned_size(fs):
    provider, requests = provider_with_core(fs)
    info = Nautilus.FileInfo(path="/tmp/folder")
    info.add_string_attribute("folder_size", "stale")
    provider.update_file_info(info)
    assert info.attributes == {"folder_size": ""}
    assert requests[0][0] == ("/tmp/folder",)
    assert requests[0][2]()
    requests[0][1](4096)
    assert info.attributes == {"folder_size": "4.0 KiB"}

    provider.update_file_info(info)
    assert info.attributes == {"folder_size": ""}
    requests[1][1](8192)
    assert info.attributes == {"folder_size": "8.0 KiB"}


def test_column_leaves_unavailable_result_blank(fs):
    provider, requests = provider_with_core(fs)
    info = Nautilus.FileInfo(path="/tmp/folder")
    info.add_string_attribute("folder_size", "stale")
    provider.update_file_info(info)
    requests[0][1](None)
    assert info.attributes == {"folder_size": ""}


def test_column_skips_files_and_hidden_column(fs):
    provider, requests = provider_with_core(fs)
    provider.update_file_info(Nautilus.FileInfo(is_directory=False))
    hidden, hidden_requests = provider_with_core(fs, visible=False)
    hidden.update_file_info(Nautilus.FileInfo())
    assert requests == hidden_requests == []


def test_column_coalesces_waiters_and_ignores_moved_row(fs):
    provider, requests = provider_with_core(fs)
    first = Nautilus.FileInfo(path="/tmp/folder")
    moved = Nautilus.FileInfo(path="/tmp/folder")
    second = Nautilus.FileInfo(path="/tmp/folder")
    for info in (first, moved, second, first):
        provider.update_file_info(info)
    moved._path = "/tmp/renamed"
    assert len(requests) == 1
    requests[0][1](1024)
    assert first.attributes == second.attributes == {"folder_size": "1.0 KiB"}
    assert moved.attributes == {}


class ColumnList:
    def __init__(self, titles):
        self.columns = [
            SimpleNamespace(
                get_title=lambda title=title: title,
                get_visible=lambda: True,
                connect=lambda *args: None,
            )
            for title in titles
        ]

    def get_n_items(self):
        return len(self.columns)

    def get_item(self, index):
        return self.columns[index]


class FakeColumnView(FakeWidget, Gtk.ColumnView):
    def __init__(self, titles):
        super().__init__()
        self.columns = ColumnList(titles)

    def get_columns(self):
        return self.columns


class Toplevels:
    def __init__(self, windows):
        self.windows = list(windows)

    def get_n_items(self):
        return len(self.windows)

    def get_item(self, index):
        return self.windows[index]


def test_column_visibility_detection(fs, monkeypatch):
    view = FakeWidget(gtype="NautilusFilesView")
    view.get_property = lambda _name: SimpleNamespace(get_path=lambda: "/tmp")
    column_view = FakeColumnView(["Name", "Folder Size"])
    view.add(column_view)
    window = FakeWidget(children=[view])
    fake_model = Toplevels([window])
    monkeypatch.setattr(fs.Gtk.Window, "_toplevels", fake_model)

    core = object.__new__(fs.Core)
    core.column_checked_at = 0.0
    core.column_locations = ()
    assert core.column_is_visible("/tmp/folder") is True
    assert core.column_is_visible("/elsewhere/folder") is False

    column_view.columns = ColumnList(["Name", "Size"])
    core.column_checked_at = 0.0
    assert core.column_is_visible("/tmp/folder") is False


def test_column_visibility_skips_scans_on_error(fs, monkeypatch):
    def broken():
        raise RuntimeError("future Nautilus")

    monkeypatch.setattr(fs.Gtk.Window, "get_toplevels", broken)
    core = object.__new__(fs.Core)
    core.column_checked_at = 0.0
    core.column_locations = ()
    assert core.column_is_visible("/tmp/folder") is False


def test_ensure_started_is_a_singleton(fs, monkeypatch):
    monkeypatch.setattr(fs, "_core", None)
    monkeypatch.setattr(fs, "Core", lambda: SimpleNamespace(watcher=None))
    first = fs.ensure_started()
    second = fs.ensure_started()
    assert first is second


def test_existing_rows_are_scanned_in_idle_batches_when_column_is_shown(fs):
    core = object.__new__(fs.Core)
    scanned = []
    core.queue_column = scanned.append
    model = SimpleNamespace(
        get_n_items=lambda: 33,
        get_item=lambda index: SimpleNamespace(get_property=lambda _name: index),
    )
    model.weak_ref = lambda: lambda: model
    widget = SimpleNamespace(get_mapped=lambda: True, get_model=lambda: model)
    column = SimpleNamespace(get_visible=lambda: True, get_column_view=lambda: widget)
    column.weak_ref = lambda: lambda: column
    core._column_visibility_changed(column, None)
    assert scanned == []
    fs.GLib.run_idle()
    assert scanned == list(range(32))
    fs.GLib.run_idle()
    assert scanned == list(range(33))
