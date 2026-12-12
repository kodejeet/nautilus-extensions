# SPDX-FileCopyrightText: 2026 Nautilus Folder Size contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Nautilus Folder Size — show selected folder sizes in Nautilus.

The extension shows allocated disk space in the selection bar and list column.

All size work is done in background daemon threads.  Results are applied on
the GTK main loop with GLib.idle_add().  Every callback is guarded: an
exception in this file is logged and can never propagate into Nautilus.

Kill switch (pill only):
    NAUTILUS_FOLDERSIZE_NO_PILL=1
or  ~/.config/nautilus-foldersize/config.json:  {"pill": false}
The "Folder Size" column keeps working when the pill is disabled.

Logs:
    journalctl --user -t nautilus-foldersize -f
"""

import functools
import json
import os
import queue
import re
import shutil
import stat as statmod
import subprocess
import sys
import syslog
import threading
import time
import traceback
from collections import OrderedDict

# ---------------------------------------------------------------------------
# Logging (initialize before anything that may fail)
# ---------------------------------------------------------------------------

APP = "nautilus-foldersize"
__version__ = "0.2.1"


def _env_truthy(name, environ=None):
    environ = os.environ if environ is None else environ
    value = environ.get(name)
    if value is None:
        return False
    return value.strip().lower() not in ("", "0", "false", "no", "off")


def _init_syslog():
    try:
        syslog.openlog(APP, syslog.LOG_PID | syslog.LOG_NDELAY, syslog.LOG_USER)
    except Exception:
        pass


_init_syslog()
_DEBUG = _env_truthy("NAUTILUS_FOLDERSIZE_DEBUG")
_last_exception_log = {}
_last_exception_lock = threading.Lock()


def log(message, level=syslog.LOG_INFO):
    try:
        if level == syslog.LOG_DEBUG and not _DEBUG:
            return
        syslog.syslog(level, str(message))
        if _DEBUG:
            print("[%s] %s" % (APP, message), file=sys.stderr, flush=True)
    except Exception:
        pass


def log_exception(context):
    """Log an exception, rate-limited so a hot callback cannot flood the journal."""
    try:
        tb = traceback.format_exc()
        key = context + "|" + (tb.splitlines()[-1] if tb else "")
        now = time.monotonic()
        with _last_exception_lock:
            if now - _last_exception_log.get(key, 0.0) < 60.0:
                return
            _last_exception_log[key] = now
        log("%s: %s" % (context, tb), syslog.LOG_WARNING)
    except Exception:
        pass


def safe(context):
    """Decorator: every callback is wrapped in try/except."""

    def decorate(function):
        @functools.wraps(function)
        def wrapper(*args, **kwargs):
            try:
                return function(*args, **kwargs)
            except Exception:
                log_exception(context)
                return None

        return wrapper

    return decorate


# ---------------------------------------------------------------------------
# Imports and constants
# ---------------------------------------------------------------------------

try:
    import gi

    gi.require_version("Gtk", "4.0")
    from gi.repository import Gio, GLib, GObject, Gtk

    NAUTILUS_API = None
    Nautilus = None
    for _candidate in ("4.1", "4.0"):
        try:
            gi.require_version("Nautilus", _candidate)
            from gi.repository import Nautilus

            NAUTILUS_API = _candidate
            break
        except (ValueError, ImportError):
            continue
    if Nautilus is None:
        raise ImportError(
            "Nautilus 4.x typelib not found (install python3-nautilus / nautilus-python)"
        )
except Exception as _import_error:
    try:
        print(
            "[%s] cannot load Nautilus 4.x API: %r" % (APP, _import_error),
            file=sys.stderr,
            flush=True,
        )
    except Exception:
        pass
    raise


def _float_env(name, default, minimum, maximum):
    try:
        value = float(os.environ.get(name, default))
    except Exception:
        value = default
    return max(minimum, min(maximum, value))


DU_TIMEOUT = _float_env("NAUTILUS_FOLDERSIZE_DU_TIMEOUT", 120.0, 1.0, 900.0)
MAX_WORKERS = int(_float_env("NAUTILUS_FOLDERSIZE_WORKERS", 2, 1, 4))
MAX_SELECTION = 2000
MAX_MONITORS = 16
CONFIG_PATH = os.path.join(GLib.get_user_config_dir(), APP, "config.json")

_REMOTE_FS_TYPES = {
    "nfs",
    "nfs4",
    "cifs",
    "smb3",
    "smbfs",
    "afs",
    "9p",
    "ceph",
    "sshfs",
    "fuse.sshfs",
    "davfs",
    "webdav",
    "gvfs",
    "fuse.gvfsd-fuse",
    "fuse.gvfs-fuse-daemon",
}
_UNSUPPORTED_FS_TYPES = {
    "proc",
    "sysfs",
    "devtmpfs",
    "devpts",
    "debugfs",
    "tracefs",
    "securityfs",
    "cgroup",
    "cgroup2",
    "autofs",
}

# ---------------------------------------------------------------------------
# Configuration / kill switch
# ---------------------------------------------------------------------------


def _load_config(path=None):
    path = path or CONFIG_PATH
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        if isinstance(data, dict):
            return data
        log("config is not a JSON object; ignoring", syslog.LOG_WARNING)
    except FileNotFoundError:
        pass
    except Exception:
        log_exception("reading config %s" % path)
    return {}


_CONFIG = _load_config()


def pill_enabled(config=None, environ=None):
    """Pill kill switch: environment first, then config.json."""
    try:
        environ = os.environ if environ is None else environ
        config = _CONFIG if config is None else config
        for name in (
            "NAUTILUS_FOLDERSIZE_NO_PILL",
            "NAUTILUS_FOLDERSIZE_DISABLE_PILL",
        ):
            if name in environ:
                return not _env_truthy(name, environ)
        for key in ("pill", "enable_pill", "pill_enabled"):
            if key in config:
                return bool(config[key])
    except Exception:
        log_exception("pill_enabled")
    return True


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def normalize_path(path):
    try:
        if not isinstance(path, str) or not path or "\x00" in path:
            return None
        if not os.path.isabs(path):
            return None
        return os.path.normpath("/" + path.lstrip("/"))
    except Exception:
        return None


def format_bytes(size):
    try:
        return GLib.format_size_full(size, GLib.FormatSizeFlags.IEC_UNITS)
    except Exception:
        log_exception("formatting folder size")
        return None


_MOUNT_ESCAPE = re.compile(rb"\\([0-7]{3})")


def _mounts():
    """Read Linux mount metadata without probing any of the mounted paths."""
    mounts = {}
    with open("/proc/self/mountinfo", "rb") as entries:
        for entry in entries:
            fields, _, filesystem = entry.partition(b" - ")
            mount = _MOUNT_ESCAPE.sub(lambda m: bytes([int(m[1], 8)]), fields.split()[4])
            mounts[os.fsdecode(mount)] = os.fsdecode(filesystem.split()[0])
    return mounts


def _is_remote_or_unsupported(path, mounts):
    runtime = GLib.get_user_runtime_dir()
    if runtime:
        gvfs = os.path.join(runtime, "gvfs")
        if path == gvfs or path.startswith(gvfs + "/"):
            return True
    while path not in mounts:
        parent = os.path.dirname(path)
        if parent == path:
            break
        path = parent
    fs_type = mounts.get(path, "")
    return (
        fs_type in _REMOTE_FS_TYPES
        or fs_type in _UNSUPPORTED_FS_TYPES
        or fs_type.startswith(("fuse.sshfs", "fuse.gvfs"))
    )


def _scan_size(paths):
    """Measure allocated bytes with the system du, or return None on failure."""
    executable = shutil.which("du")
    if executable is None:
        return None

    identities = []
    try:
        mounts = _mounts()
        for path in paths:
            if _is_remote_or_unsupported(path, mounts):
                return None
            before = os.lstat(path)
            if not statmod.S_ISDIR(before.st_mode):
                return None
            if _is_remote_or_unsupported(os.path.realpath(path), mounts):
                return None
            identities.append(_identity(before))

        # One invocation shares inode accounting across selected folders. NUL
        # input/output also handles newlines and selections larger than ARG_MAX.
        process = subprocess.run(
            [executable, "-sx", "-B1", "--total", "--null", "--files0-from=-"],
            input=b"".join(os.fsencode(path) + b"\0" for path in paths),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=DU_TIMEOUT,
            env={**os.environ, "LC_ALL": "C"},
        )
        if process.returncode != 0:
            return None
        records = process.stdout.rstrip(b"\0").rsplit(b"\0", 1)
        value, separator, label = records[-1].partition(b"\t")
        if not separator or label != b"total" or not value.isdigit():
            return None
        # Reject a result for a root edited or replaced during the scan. This
        # is a best-effort change check, just like reading a live tree with du.
        if any(
            _identity(os.lstat(path)) != identity
            for path, identity in zip(paths, identities, strict=True)
        ):
            return None
        return int(value)
    except (OSError, subprocess.TimeoutExpired):
        return None


def _identity(st):
    return st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns


# ---------------------------------------------------------------------------
# Background size service
# ---------------------------------------------------------------------------


class SizeService:
    """Share in-flight scans only. All scheduling state belongs to the GTK thread."""

    def __init__(self):
        self._queue = queue.Queue()
        self._jobs = {}
        self._pending = OrderedDict()
        self._running = 0
        self._dispatch_id = 0
        for index in range(MAX_WORKERS):
            threading.Thread(
                target=self._worker,
                name="foldersize-%d" % index,
                daemon=True,
            ).start()

    def request(self, paths, callback, *, interactive=False, wanted=None):
        paths = tuple(dict.fromkeys(paths))
        if paths not in self._jobs:
            self._jobs[paths] = {}
            self._pending[paths] = None
        clients = self._jobs[paths]
        clients[callback] = wanted
        if interactive and paths in self._pending:
            self._pending.move_to_end(paths, last=False)
        self._schedule()
        return paths, clients, callback

    def cancel(self, request):
        paths, clients, callback = request
        clients.pop(callback, None)
        if not clients and self._jobs.get(paths) is clients:
            # A running worker may still deliver this job. Its client mapping
            # is separate from that of any replacement request for these paths.
            del self._jobs[paths]
            self._pending.pop(paths, None)

    def _schedule(self):
        if self._pending and not self._dispatch_id and self._running < MAX_WORKERS:
            self._dispatch_id = GLib.idle_add(self._dispatch)

    @safe("dispatching folder size jobs")
    def _dispatch(self):
        self._dispatch_id = 0
        # Bound the work per idle when navigation makes many requests obsolete.
        for _ in range(32):
            if not self._pending or self._running >= MAX_WORKERS:
                break
            paths, _ = self._pending.popitem(last=False)
            clients = self._jobs[paths]
            for callback, wanted in tuple(clients.items()):
                if wanted is not None and not wanted():
                    clients.pop(callback)
                    self._deliver(callback, None)
            if not clients:
                del self._jobs[paths]
                continue
            self._running += 1
            self._queue.put_nowait((paths, clients))
        self._schedule()
        return False

    def _worker(self):
        while True:
            paths, clients = self._queue.get()
            try:
                size = _scan_size(paths)
            except Exception:
                log_exception("scanning folder size")
                size = None
            try:
                GLib.idle_add(self._finished, paths, clients, size)
            except Exception:
                log_exception("scheduling folder size result")

    @safe("finishing folder size job")
    def _finished(self, paths, clients, size):
        self._running -= 1
        if self._jobs.get(paths) is clients:
            del self._jobs[paths]
        for callback in tuple(clients):
            if callback in clients:
                self._deliver(callback, size)
        self._schedule()
        return False

    @staticmethod
    @safe("delivering folder size")
    def _deliver(callback, size):
        callback(size)


# The floating bar and the list column share widget discovery.

_SELECTION_WIDGETS = (Gtk.GridView, Gtk.ListView, Gtk.ColumnView)


def _items(model):
    return (model.get_item(index) for index in range(model.get_n_items()))


def _iter_widgets(root, max_depth=200):
    stack = [(root, 0)]
    while stack:
        widget, depth = stack.pop()
        yield widget
        if depth == max_depth or isinstance(widget, _SELECTION_WIDGETS):
            continue
        child = widget.get_first_child()
        while child is not None:
            stack.append((child, depth + 1))
            child = child.get_next_sibling()


def _find_bars(root):
    return [
        widget
        for widget in _iter_widgets(root)
        if "floating-bar" in widget.get_css_classes() or "FloatingBar" in widget.__gtype__.name
    ]


def _find_files_views_in_window(window):
    widgets = list(_iter_widgets(window))
    views = [widget for widget in widgets if widget.__gtype__.name == "NautilusFilesView"]
    if not views:
        # Allow for a renamed view, without inspecting properties on supported versions.
        views = [
            widget
            for widget in widgets
            if {"location", "selection"} <= {prop.name for prop in widget.list_properties()}
        ]
    return views


def _find_selection_widgets(view):
    return (widget for widget in _iter_widgets(view) if isinstance(widget, _SELECTION_WIDGETS))


def _pick_selection_widget(view):
    if view is not None:
        return next(
            (widget for widget in _find_selection_widgets(view) if widget.get_mapped()), None
        )
    return None


def _row_file(row):
    item = row.get_item() if hasattr(row, "get_item") else row
    return item.get_property("file")


def _local_path(location):
    return normalize_path(location.get_path()) if location is not None else None


@safe("reading selection")
def read_selection(model):
    """Return unique local folder paths, or an empty tuple for other selections."""
    if model is None:
        return ()
    bitset = model.get_selection()
    count = bitset.get_size()
    if count > MAX_SELECTION:
        return ()

    paths = []
    for index in range(count):
        file_info = _row_file(model.get_item(bitset.get_nth(index)))
        if not file_info.is_directory():
            return ()
        path = _local_path(file_info.get_location())
        if path is None:
            return ()
        paths.append(path)
    return tuple(dict.fromkeys(paths))


class BarState:
    def __init__(self, watcher, files_view):
        self.watcher = watcher
        self.files_view = files_view
        self.labels = {}
        self.widget = None
        self.selection_model = None
        self.selection_handler = 0
        self.idle_id = 0
        self.applying = False
        self.token = 0
        self.dead = False
        self.rendered = None
        self.request = None
        self.active_paths = ()
        self.size = None

    @safe("attaching selection model")
    def attach_selection_model(self):
        if self.widget is None or not self.widget.get_mapped():
            self.widget = _pick_selection_widget(self.files_view)
        model = self.widget.get_model() if self.widget is not None else None
        if model == self.selection_model:
            return
        self.detach_selection_model()
        self.reset_request()
        self.selection_model = model
        if model is not None:
            self.selection_handler = model.connect("selection-changed", self._on_selection_changed)
        self.schedule()

    @safe("detaching selection model")
    def detach_selection_model(self):
        model, handler = self.selection_model, self.selection_handler
        self.selection_model = None
        self.selection_handler = 0
        if handler:
            model.disconnect(handler)

    @safe("selection changed")
    def _on_selection_changed(self, _model, _position, _n_items):
        # Reject the old request now, then update after Nautilus updates the labels.
        self.reset_request()
        self.schedule()

    @safe("attaching floating-bar labels")
    def attach_labels(self, labels):
        labels = tuple(labels)
        for label in self.labels.keys() - set(labels):
            handler = self.labels.pop(label)
            if handler:
                label.disconnect(handler)
            if self.rendered and label is self.rendered[0]:
                self._restore()
        for label in labels:
            if label not in self.labels:
                self.labels[label] = label.connect("notify::label", self._on_label_notify)
                self.schedule()

    @safe("floating-bar label changed")
    def _on_label_notify(self, _label, _pspec):
        if not self.applying:
            self.schedule()

    @safe("scheduling floating-bar update")
    def schedule(self):
        if not self.dead and not self.idle_id:
            self.idle_id = GLib.idle_add(self._process_idle)

    @safe("updating floating bar")
    def _process_idle(self):
        self.idle_id = 0
        if not self.dead:
            self._process()
        return False

    def _set_label(self, label, text):
        if label.get_text() != text:
            self.applying = True
            try:
                label.set_text(text)
            finally:
                self.applying = False

    def _restore(self):
        if self.rendered is not None:
            label, base, written = self.rendered
            self.rendered = None
            if label.get_text() == written:
                self._set_label(label, base)

    def _apply(self, label, base, size):
        size_text = format_bytes(size)
        if size_text is not None:
            written = base[:-1] + ", " + size_text + ")"
            self._set_label(label, written)
            self.rendered = label, base, written

    def reset_request(self):
        self.token += 1
        self.active_paths = ()
        self.size = None
        if self.request is not None:
            self.watcher.engine.cancel(self.request)
            self.request = None

    @safe("floating-bar size result")
    def _on_size_result(self, token, size):
        if self.dead or token != self.token:
            return
        self.request = None
        self.size = size
        if size is not None:
            for path in self.active_paths[-MAX_MONITORS:]:
                self.watcher.monitor_path(path)
        self.schedule()

    def _process(self):
        self.attach_selection_model()
        for label in reversed(self.labels):
            base = label.get_text()
            if self.rendered and label is self.rendered[0] and base == self.rendered[2]:
                base = self.rendered[1]
            if base.startswith("(") and base.endswith(")"):
                break
        else:
            self.reset_request()
            self._restore()
            return

        paths = read_selection(self.selection_model)
        if not paths or paths != self.active_paths:
            self.reset_request()
            self._restore()
            if paths:
                self.active_paths = paths
                self.request = self.watcher.engine.request(
                    paths, functools.partial(self._on_size_result, self.token), interactive=True
                )
        elif self.size is not None:
            self._apply(label, base, self.size)

    @safe("removing floating-bar state")
    def close(self):
        self.dead = True
        self.reset_request()
        self.detach_selection_model()
        if self.idle_id:
            GLib.source_remove(self.idle_id)
        self._restore()
        for label, handler in self.labels.items():
            if handler:
                label.disconnect(handler)
        self.labels.clear()


class PillWatcher:
    def __init__(self, engine):
        self.engine = engine
        self.states = {}
        self.monitors = OrderedDict()
        self.refreshes = {}
        self.missing_since = None
        self.idle_id = 0
        self.disabled = False
        self.toplevels = Gtk.Window.get_toplevels()
        self.toplevels.connect("items-changed", self._schedule)
        self._schedule()
        GLib.timeout_add_seconds(5, self._reconcile)

    @safe("scheduling floating-bar discovery")
    def _schedule(self, *_args):
        if not self.disabled and not self.idle_id:
            self.idle_id = GLib.idle_add(self._scan_idle)

    @safe("floating-bar discovery idle")
    def _scan_idle(self):
        self.idle_id = 0
        self._reconcile()
        return False

    @safe("reconciling floating bars")
    def _reconcile(self):
        if not self.disabled:
            self.scan()
        return not self.disabled

    @safe("discovering floating bars")
    def scan(self):
        active = set()
        has_view = False
        for window in _items(self.toplevels):
            if window is None:
                continue
            for view in _find_files_views_in_window(window):
                has_view = True
                for bar in _find_bars(view):
                    active.add(bar)
                    state = self.states.get(bar)
                    if state is None:
                        state = self.states[bar] = BarState(self, view)
                    state.attach_labels(
                        widget for widget in _iter_widgets(bar) if isinstance(widget, Gtk.Label)
                    )
                    state.attach_selection_model()

        for bar in self.states.keys() - active:
            self.states.pop(bar).close()

        if active or not has_view:
            self.missing_since = None
        elif self.missing_since is None:
            self.missing_since = time.monotonic()
        elif time.monotonic() - self.missing_since >= 15:
            self.disabled = True
            log("floating bar not found; Folder Size column remains available", syslog.LOG_WARNING)

    @safe("monitoring selected folder")
    def monitor_path(self, path):
        if path == "/":
            return
        if path in self.monitors:
            self.monitors.move_to_end(path)
            return
        monitor = Gio.File.new_for_path(path).monitor_directory(Gio.FileMonitorFlags.NONE, None)
        if monitor is None:
            return
        monitor.connect("changed", self._on_monitor_changed, path)
        self.monitors[path] = monitor
        if len(self.monitors) > MAX_MONITORS:
            old_path, old_monitor = self.monitors.popitem(last=False)
            self._cancel_refresh(old_path)
            old_monitor.cancel()

    def _cancel_refresh(self, path):
        source = self.refreshes.pop(path, 0)
        if source:
            GLib.source_remove(source)

    @safe("selected folder changed")
    def _on_monitor_changed(self, _monitor, _file, _other, _event, path):
        self._cancel_refresh(path)
        if any(path in state.active_paths for state in self.states.values()):
            self.refreshes[path] = GLib.timeout_add(1500, self._refresh, path)

    @safe("refreshing selected folder")
    def _refresh(self, path):
        self.refreshes.pop(path, None)
        for state in self.states.values():
            if path in state.active_paths:
                state.reset_request()
                state.schedule()
        return False


# ---------------------------------------------------------------------------
# Extension core and providers
# ---------------------------------------------------------------------------

_core = None
_core_lock = threading.RLock()


class Core(object):
    def __init__(self):
        self.engine = SizeService()
        # A failure in the experimental pill path must never prevent the
        # official Folder Size column from working.
        self.watcher = None
        pill_requested = pill_enabled()
        if pill_requested:
            try:
                self.watcher = PillWatcher(self.engine)
            except Exception:
                log_exception("starting pill watcher")
                self.watcher = None
        self.column_waiters = {}
        self.column_locations = ()
        self.column_checked_at = 0.0
        if not pill_requested:
            log("floating bar disabled by configuration")

    def column_is_visible(self, path):
        try:
            now = time.monotonic()
            if now - self.column_checked_at >= 0.25:
                self.column_checked_at = now
                locations = set()
                for window in _items(Gtk.Window.get_toplevels()):
                    if window is None:
                        continue
                    for view in _find_files_views_in_window(window):
                        if self._has_size_column(view):
                            directory = _local_path(view.get_property("location"))
                            if directory is not None:
                                locations.add(directory.rstrip("/") + "/")
                self.column_locations = tuple(locations)
            return any(path.startswith(directory) for directory in self.column_locations)
        except Exception:
            self.column_locations = ()
            log_exception("column_is_visible")
            return False

    def _has_size_column(self, view):
        visible = False
        for widget in _find_selection_widgets(view):
            if not isinstance(widget, Gtk.ColumnView) or not widget.get_mapped():
                continue
            for column in _items(widget.get_columns()):
                if column.get_title() != "Folder Size":
                    continue
                if not getattr(column, "_foldersize_watched", False):
                    column.connect("notify::visible", self._column_visibility_changed)
                    column._foldersize_watched = True
                visible |= column.get_visible()
        return visible

    @safe("Folder Size column visibility changed")
    def _column_visibility_changed(self, column, _pspec):
        self.column_checked_at = 0.0
        if not column.get_visible():
            return
        widget = column.get_column_view()
        model = widget.get_model() if widget is not None else None
        if model is not None:
            GLib.idle_add(self._queue_existing_rows, column.weak_ref(), model.weak_ref(), 0)

    @safe("refreshing newly shown Folder Size rows")
    def _queue_existing_rows(self, column_ref, model_ref, offset):
        column, model = column_ref(), model_ref()
        if column is None or model is None or not column.get_visible():
            return False
        widget = column.get_column_view()
        if widget is None or not widget.get_mapped() or widget.get_model() != model:
            return False
        end = min(offset + 32, model.get_n_items())
        for index in range(offset, end):
            row = model.get_item(index)
            if row is not None:
                self.queue_column(_row_file(row))
        if end < model.get_n_items():
            GLib.idle_add(self._queue_existing_rows, column_ref, model_ref, end)
        return False

    @safe("queueing Folder Size column scan")
    def queue_column(self, file_info):
        if not file_info.is_directory():
            return
        if file_info.get_uri_scheme() != "file":
            return
        path = _local_path(file_info.get_location())
        if path is None or not self.column_is_visible(path):
            return

        # Nautilus retains the previously published attribute until its info
        # update completes. Replace it with a blank value while measuring.
        if file_info.get_string_attribute("folder_size"):
            file_info.add_string_attribute("folder_size", "")
        file_ref = file_info.weak_ref()
        waiters = self.column_waiters.get(path)
        if waiters is not None:
            if not any(ref() == file_info for ref in waiters):
                waiters.append(file_ref)
            return
        self.column_waiters[path] = [file_ref]
        self.engine.request(
            (path,),
            functools.partial(self.column_result, path),
            wanted=functools.partial(self.column_is_visible, path),
        )

    @safe("applying Folder Size column result")
    def column_result(self, path, size):
        waiters = self.column_waiters.pop(path, ())
        if size is None or not self.column_is_visible(path):
            return
        text = format_bytes(size)
        if text is None:
            return
        for file_ref in waiters:
            try:
                file_info = file_ref()
                if (
                    file_info is not None
                    and not file_info.is_gone()
                    and _local_path(file_info.get_location()) == path
                ):
                    file_info.add_string_attribute("folder_size", text)
            except Exception:
                log_exception("setting Folder Size column")


def ensure_started():
    global _core
    with _core_lock:
        if _core is None:
            _core = Core()
            log(
                "started v%s (Nautilus API %s), pill=%s"
                % (
                    __version__,
                    NAUTILUS_API,
                    "on" if _core.watcher else "off",
                ),
                syslog.LOG_INFO,
            )
        return _core


class FolderSizeColumnProvider(GObject.GObject, Nautilus.ColumnProvider):
    def __init__(self):
        GObject.GObject.__init__(self)
        try:
            self.core = ensure_started()
        except Exception:
            log_exception("starting extension from column provider")
            self.core = None

    def get_columns(self):
        try:
            return [
                Nautilus.Column(
                    name="NautilusPython::folder_size_column",
                    attribute="folder_size",
                    label="Folder Size",
                    description="Disk space used by the folder and its contents",
                )
            ]
        except Exception:
            log_exception("get_columns")
            return []


class FolderSizeInfoProvider(GObject.GObject, Nautilus.InfoProvider):
    def __init__(self):
        GObject.GObject.__init__(self)
        try:
            self.core = ensure_started()
        except Exception:
            log_exception("starting extension from info provider")
            self.core = None

    @safe("update_file_info")
    def update_file_info(self, file_info):
        if self.core is not None:
            self.core.queue_column(file_info)
