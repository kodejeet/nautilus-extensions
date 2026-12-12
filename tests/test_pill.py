from gi.repository import Gtk
from helpers import FakeEngine, FakeLabel, FakeWatcher, FakeWidget


def make_state(fs, engine=None):
    watcher = FakeWatcher(engine or FakeEngine())
    bar = FakeWidget(css=["floating-bar"], gtype="NautilusFloatingBar")
    state = fs.BarState(watcher, None)
    return watcher, bar, state


def make_labels(state, detail="(containing 8 items)", primary="“Photos” selected"):
    primary_label = FakeLabel(primary)
    detail_label = FakeLabel(detail)
    state.attach_labels([primary_label, detail_label])
    return primary_label, detail_label


def test_iter_widgets_visits_the_whole_tree(fs):
    leaf = FakeWidget()
    bar = FakeWidget(children=[FakeLabel(), FakeLabel()])
    root = FakeWidget(children=[bar, leaf])
    widgets = list(fs._iter_widgets(root))
    assert len(widgets) == 5
    assert set(map(id, widgets)) == {
        id(root),
        id(bar),
        id(bar._children[0]),
        id(bar._children[1]),
        id(leaf),
    }


def test_find_bars_uses_css_class_and_gtype(fs):
    bar = FakeWidget(css=["floating-bar", "horizontal"])
    typed = FakeWidget(gtype="NautilusFloatingBar")
    other = FakeWidget(css=["toolbar"])
    root = FakeWidget(children=[other, bar, typed])
    assert set(map(id, fs._find_bars(root))) == {id(bar), id(typed)}


def test_apply_and_restore_size(fs):
    _watcher, _bar, state = make_state(fs)
    label = FakeLabel("(containing 8 items)")
    state._apply(label, "(containing 8 items)", 4_703_990_926)
    assert label.get_text() == "(containing 8 items, 4.4 GiB)"
    state._restore()
    assert label.get_text() == "(containing 8 items)"


def test_restore_preserves_nautilus_rewrite(fs):
    _watcher, _bar, state = make_state(fs)
    label = FakeLabel("(containing 8 items)")
    state._apply(label, "(containing 8 items)", 1024)
    label.set_text("(2 folders, 1.0 KiB)")
    state._restore()
    assert label.get_text() == "(2 folders, 1.0 KiB)"


def test_selection_change_reads_paths_from_model(fs, monkeypatch):
    _watcher, _bar, state = make_state(fs)
    _primary, detail = make_labels(state)
    state.files_view = FakeWidget(gtype="NautilusFilesView")
    monkeypatch.setattr(fs, "read_selection", lambda _model: ("/tmp/A", "/tmp/B"))
    state._process()
    assert _watcher.engine.requests[0][0] == ("/tmp/A", "/tmp/B")
    assert state.token == 1
    assert detail.get_text() == "(containing 8 items)"


def test_mixed_selection_restores_label(fs, monkeypatch):
    _watcher, _bar, state = make_state(fs)
    _primary, detail = make_labels(state)
    detail.set_text("(containing 8 items, 4.7 GB)")
    state.files_view = FakeWidget(gtype="NautilusFilesView")
    monkeypatch.setattr(fs, "read_selection", lambda _model: ())
    state._process()
    assert detail.get_text() == "(containing 8 items, 4.7 GB)"
    assert _watcher.engine.requests == []


def test_too_many_selection_restores_label(fs, monkeypatch):
    _watcher, _bar, state = make_state(fs)
    _primary, detail = make_labels(state, detail="(containing 2001 items)")
    state._apply(detail, "(containing 2001 items)", 4096)
    state.files_view = FakeWidget(gtype="NautilusFilesView")
    monkeypatch.setattr(fs, "read_selection", lambda _model: ())
    state._process()
    assert detail.get_text() == "(containing 2001 items)"


def test_unreadable_selection_leaves_nautilus_label_alone(fs):
    watcher, _bar, state = make_state(fs)
    _primary, detail = make_labels(state)
    state._process()
    assert watcher.engine.requests == []
    assert detail.get_text() == "(containing 8 items)"


def test_switching_same_count_folders_cannot_flash_old_result(fs, monkeypatch):
    watcher, _bar, state = make_state(fs)
    _primary, detail = make_labels(state)
    selection = ("/a",)
    monkeypatch.setattr(fs, "read_selection", lambda _model: selection)
    state._process()
    first = watcher.engine.requests[-1]
    assert detail.get_text() == "(containing 8 items)"

    selection = ("/b",)
    state._on_selection_changed(None, 0, 1)
    first[1](4096)
    state._process()
    assert detail.get_text() == "(containing 8 items)"
    assert watcher.engine.cancelled == [first]
    watcher.engine.requests[-1][1](8192)
    state._process()
    assert detail.get_text() == "(containing 8 items, 8.0 KiB)"
    assert watcher.monitored == ["/b"]

    selection = ("/a",)
    state._on_selection_changed(None, 0, 1)
    fs.GLib.run_idle()
    assert detail.get_text() == "(containing 8 items)"
    assert watcher.engine.requests[-1][0] == ("/a",)


def test_selection_model_attachment_listens_for_same_text_changes(fs):
    _watcher, _bar, state = make_state(fs)

    class Model:
        def __init__(self):
            self.connected = []

        def connect(self, signal, callback):
            self.connected.append(signal)
            return 7

        def disconnect(self, _handler):
            pass

    class Selection(FakeWidget, Gtk.GridView):
        def __init__(self):
            super().__init__()
            self.model = Model()

        def get_model(self):
            return self.model

    view = FakeWidget(gtype="NautilusFilesView")
    view.add(Selection())
    state.files_view = view
    state.attach_selection_model()
    assert state.selection_model is not None
    assert state.selection_model.connected == ["selection-changed"]
    assert state.selection_handler == 7
    state.detach_selection_model()
    assert state.selection_model is None


def test_closed_bar_releases_model_and_ignores_pending_result(fs, monkeypatch):
    watcher, _bar, state = make_state(fs)
    _primary, detail = make_labels(state)
    monkeypatch.setattr(fs, "read_selection", lambda _model: ("/a",))
    state._process()
    request = watcher.engine.requests[-1]
    state.close()
    request[1](4096)
    assert watcher.engine.cancelled == [request]
    assert state.labels == {}
    assert detail.get_text() == "(containing 8 items)"
