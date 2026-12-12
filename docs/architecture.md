# Architecture

This document explains how the Folder Size extension fits into Nautilus and
where the important invariants live. It is aimed at contributors changing
`extensions/foldersize.py`.

## Process model

`nautilus-python` imports each module from `extensions/` inside every Nautilus process that
loads user extensions. The module is imported once; `ensure_started()` creates
a process-wide `Core` object lazily when either provider is instantiated.

```text
Nautilus process
├── Gtk main loop
│   ├── FolderSizeColumnProvider (official extension API)
│   ├── FolderSizeInfoProvider   (official extension API)
│   └── PillWatcher              (experimental, optional)
│       └── BarState per floating bar
│           ├── label watcher (notify::label)
│           └── selection watcher (selection-changed)
└── SizeService
    ├── prioritized in-flight requests
    └── daemon worker threads
```

The GTK main loop is never allowed to block. All scanning runs on daemon
threads. Results are delivered with `GLib.idle_add()`.

## Nautilus API compatibility

The module requests the `Nautilus-4.1` typelib first and falls back to
`Nautilus-4.0`:

```python
for candidate in ("4.1", "4.0"):
    gi.require_version("Nautilus", candidate)
```

Ubuntu 26.04 ships Nautilus 50 with the 4.1 typelib; Ubuntu 24.04 ships
Nautilus 46 with 4.0. The Python surface used here is the same on both:
`ColumnProvider`, `InfoProvider`, and `Column`.

`Nautilus.LocationWidgetProvider` no longer exists in the 4.x Python API.
The extension deliberately does not use it. The floating bar is found in the
GTK widget tree instead, and the files view is reached from the bar's ancestors
and from the `location` property.

## Folder Size column

`FolderSizeColumnProvider.get_columns()` declares:

```text
name      NautilusPython::folder_size_column
attribute folder_size
label     Folder Size
```

`FolderSizeInfoProvider.update_file_info()` fills that attribute:

1. Reject non-directories and non-`file://` URIs.
2. Require a mapped list view showing the Folder Size column for the folder.
3. Clear the previous attribute while the worker scans. Attach any additional
   file objects for the same path to the existing request.
4. Publish the completed value on the main loop after checking that the row
   still refers to the same path and the column is still visible.

The provider returns promptly so Nautilus can continue processing file info
for other rows and extensions. When the column is enabled in an open list,
existing rows are queued in short GTK idle batches.

## Selection paths

The primary source of truth is the in-process selection model:

```text
NautilusFilesView
└── Gtk.GridView / Gtk.ColumnView / Gtk.ListView
    └── Gtk.SelectionModel
        └── Gtk.TreeListRow
            └── NautilusViewItem.file  (NautilusVFSFile / Nautilus.FileInfo)
```

`read_selection()` reads the current model and returns unique paths for an
all-directory selection of local folders, up to 2,000 items. The floating
bar keeps Nautilus's text when the selection cannot be read or measured.

## Floating-bar detection

Nautilus' floating bar is a `NautilusFloatingBar` with the GTK CSS class
`floating-bar`. The extension:

1. finds the files views in `Gtk.Window.get_toplevels()`;
2. locates each view's floating bar by CSS class or GType;
3. attaches to its selection model and uses the parenthesis-shaped details
   label for completed sizes.

Label order is only a tie-breaker. The code does not depend on a fixed
container hierarchy, which makes it resilient to GTK layout changes.

If no bar is found while a Nautilus files view exists, a 15-second grace period
starts. After that, the pill subsystem logs one warning and disables itself.
The official column is unaffected. A Nautilus process restart re-arms it.

## Feedback-loop avoidance

Writing a details label emits `notify::label`. The signal handler skips
notifications from the extension's own writes. The extension remembers the
label and text it wrote so it can restore the original text without removing
sizes added by Nautilus itself. A selection change invalidates the previous
request before the next GTK idle update.

## Background service

`SizeService` uses a small worker pool. Selecting a folder moves its pending
scan ahead of column work. Requests for the same paths can share a running
scan. Superseded selections and columns that are no longer visible can drop
pending work. The service does not persist any sizes between requests.

Workers read mount metadata before scanning paths. They make one `du` call
per request with allocated-byte accounting, a timeout and a one-filesystem
boundary. Nonzero exits, timeouts and roots that change during the scan
produce no value. The GTK loop receives only completed results.

A small set of directory monitors refreshes selected folders after direct
changes. The monitors are shallow, so changes deep inside a selected tree
may require selecting it again or reloading the list view.

## Failure isolation

Every GTK callback is wrapped by `@safe(context)`. `log_exception()` is
rate-limited per context and message so a broken callback cannot flood the
journal. The pill and the column start independently: a failure in
`PillWatcher` leaves `Core.column_provider` usable.

The kill switch is evaluated once at startup:

1. `NAUTILUS_FOLDERSIZE_NO_PILL`
2. `NAUTILUS_FOLDERSIZE_DISABLE_PILL`
3. `{"pill": false}` (or `enable_pill` / `pill_enabled`) in `config.json`

Any of them disables only the watcher. The column providers still start.

## Privacy

The extension:

- reads directory entries and metadata to compute sizes;
- does not open or upload file contents;
- makes no network requests;
- has no telemetry;
- keeps measurements in memory while displaying them.

## Invariants

Changes must preserve these:

1. Never block the GTK main loop. Scan only in workers.
2. Apply all UI changes on the main loop (`GLib.idle_add`).
3. Every callback is exception-guarded; never raise into Nautilus.
4. Do not follow symlinks during scans.
5. Do not scan remote/pseudo filesystems.
6. Do not patch or rebuild Nautilus; install per user only.
7. No hardcoded home directories, usernames, or machine-specific paths.
8. The pill is optional; the official column must keep working if it fails.
9. Keep the extension importable on both `Nautilus-4.0` and `Nautilus-4.1`.
10. New logic needs a headless test in `tests/`.
