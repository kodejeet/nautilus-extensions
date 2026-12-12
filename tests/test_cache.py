"""Scan scheduling tests use real queues with workers driven by the test."""


def service_without_workers(fs, monkeypatch):
    monkeypatch.setattr(fs.threading.Thread, "start", lambda _thread: None)
    monkeypatch.setattr(fs, "MAX_WORKERS", 1)
    fs.GLib.run_idle()
    return fs.SizeService()


def finish_scan(fs, service, size):
    paths, clients = service._queue.get_nowait()
    service._finished(paths, clients, size)
    return paths


def test_share_only_inflight_requests(fs, monkeypatch):
    service = service_without_workers(fs, monkeypatch)
    first, second = [], []
    service.request(("/a",), first.append)
    service.request(("/a",), second.append)
    fs.GLib.run_idle()
    assert service._queue.qsize() == 1
    assert finish_scan(fs, service, 64) == ("/a",)
    assert first == second == [64]

    service.request(("/a",), first.append)
    fs.GLib.run_idle()
    assert finish_scan(fs, service, 128) == ("/a",)
    assert first == [64, 128]


def test_interactive_scan_precedes_queued_column_scan(fs, monkeypatch):
    service = service_without_workers(fs, monkeypatch)
    service.request(("/first-column",), lambda _: None)
    fs.GLib.run_idle()
    service.request(("/second-column",), lambda _: None)
    service.request(("/selection",), lambda _: None, interactive=True)
    assert finish_scan(fs, service, 1) == ("/first-column",)
    fs.GLib.run_idle()
    assert finish_scan(fs, service, 2) == ("/selection",)
    fs.GLib.run_idle()
    assert finish_scan(fs, service, 3) == ("/second-column",)


def test_cancelled_scan_cannot_deliver_to_replacement(fs, monkeypatch):
    service = service_without_workers(fs, monkeypatch)
    previous, current = [], []
    request = service.request(("/a",), previous.append)
    fs.GLib.run_idle()
    service.cancel(request)
    service.request(("/a",), current.append)
    finish_scan(fs, service, 1)
    assert previous == current == []
    fs.GLib.run_idle()
    finish_scan(fs, service, 2)
    assert previous == []
    assert current == [2]


def test_obsolete_columns_are_skipped_before_launch(fs, monkeypatch):
    service = service_without_workers(fs, monkeypatch)
    result = []
    service.request(("/a",), result.append, wanted=lambda: False)
    fs.GLib.run_idle()
    assert service._queue.empty()
    assert result == [None]
