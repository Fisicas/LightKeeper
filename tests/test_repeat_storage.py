"""Storage safeguards and final accounting, no instrument or real disk exhaustion."""
import datetime as dt
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from lightkeeper import repeat
from lightkeeper.schedule import RunPlan


def recording(folder, **options):
    start = dt.datetime(2026, 6, 1, 10, tzinfo=dt.timezone.utc)
    plan = RunPlan(int_ms=50, burst_every_min=0, pre_darks=False, post_darks=False, **options)
    return repeat.Recording(folder, json.dumps(plan.to_dict()), start,
                            start + dt.timedelta(hours=1), 2068, 8000, 60000000)


def test_shared_volume_reserves_both_runs_and_both_series(tmp_path):
    run = recording(tmp_path)
    minute = int(run.start.timestamp() // 60)
    reserved = repeat.remaining_bytes(run, minute)
    assert reserved > 0
    assert repeat.remaining_bytes(run, minute + 30) == reserved // 2
    assert repeat.remaining_bytes(run, minute + 60) == 0
    device = repeat.volume(tmp_path)
    one = repeat.export_bytes(2068)
    exports = [(None, 10 * one), (device, 20 * one), (device + 1, 10000 * one)]
    space = SimpleNamespace(free=repeat.HEADROOM + 2 * reserved + 30 * one)
    with patch.object(repeat.time, "time", return_value=run.start.timestamp()), \
            patch.object(repeat.shutil, "disk_usage", return_value=space):
        assert repeat.check_space(tmp_path, [run, run], exports) == device
        space.free -= 1
        with pytest.raises(OSError, match="Low disk space"):
            repeat.check_space(tmp_path, [run, run], exports)
        assert repeat.check_space(tmp_path, [run], exports) == device


def test_shortest_exposure_and_future_days(tmp_path):
    base = recording(tmp_path, save_all_frames=True)
    fast = recording(tmp_path, save_all_frames=True, backoff_step_ms=10)
    multi = recording(tmp_path, run_days=2)
    minute = int(base.start.timestamp() // 60)
    assert repeat.remaining_bytes(fast, minute) > 4 * repeat.remaining_bytes(base, minute)
    assert repeat.remaining_bytes(multi, minute + 60) > 0


def test_worker_rechecks_before_each_save(tmp_path):
    task = repeat.SeriesWriter(tmp_path, "S1", "run", 10)
    write = Mock()
    space = SimpleNamespace(free=repeat.HEADROOM + 5000000)
    with patch.object(repeat.shutil, "disk_usage", return_value=space):
        task.save(write, None, None, None, [], [(None, 1000)])
        space.free = 1
        with pytest.raises(OSError, match="Low disk space"):
            task.save(write, None, None, None, [], [(None, 900)])
    assert write.call_count == task.summary["saved"] == 1


def test_late_error_logged_after_window_close(tmp_path, monkeypatch):
    monkeypatch.setenv("LIGHTKEEPER_HOME", str(tmp_path))
    task = repeat.SeriesWriter(tmp_path, "S1", "run", 10)
    entered, release = threading.Event(), threading.Event()
    gui_thread = threading.get_ident()

    def remember(folder):
        assert threading.get_ident() != gui_thread
        return {"path": str(folder)}

    def fail(*args):
        entered.set()
        assert release.wait(5)
        raise OSError("late error")

    with patch.object(repeat, "remember_path", side_effect=remember), ThreadPoolExecutor(1) as pool:
        pending = pool.submit(task.save, fail, None, None, None, [], [])
        assert entered.wait(5)
        done = pool.submit(task.finish, "Window closed")
        release.set()
        with pytest.raises(OSError, match="late error"):
            pending.result()
        done.result()
    row = json.loads((tmp_path / "logs" / "repeat_save.jsonl").read_text())
    assert row["error"] == "late error" and row["saved"] == 0 and row["reason"] == "Window closed"
