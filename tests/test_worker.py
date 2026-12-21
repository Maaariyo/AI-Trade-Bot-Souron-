import pytest

from services.worker import main
from services.worker.main import HEARTBEAT_SECONDS, build_scheduler


def test_scheduler_runs_heartbeat_in_ist() -> None:
    scheduler = build_scheduler()
    job = scheduler.get_job("heartbeat")
    assert job is not None
    assert str(scheduler.timezone) == "Asia/Kolkata"
    assert job.trigger.interval.total_seconds() == HEARTBEAT_SECONDS


def test_price_job_scheduled_weekdays_from_1830_to_2300_ist() -> None:
    ids = sorted(j.id for j in build_scheduler().get_jobs() if j.id.startswith("prices-"))
    assert ids == [
        "prices-1830",
        "prices-1930",
        "prices-2030",
        "prices-2130",
        "prices-2230",
        "prices-2300",
    ]


def test_nightly_runs_after_the_last_price_attempt() -> None:
    """The nightly pipeline (which now includes the screen) starts at 23:15 IST, after the
    23:00 price attempt; the queue is polled every minute."""
    scheduler = build_scheduler()
    job = scheduler.get_job("nightly")
    assert job is not None
    assert "day_of_week='mon-fri'" in str(job.trigger)
    assert "hour='23'" in str(job.trigger) and "minute='15'" in str(job.trigger)
    assert scheduler.get_job("screen-2330") is None
    queue = scheduler.get_job("queue")
    assert queue is not None and queue.trigger.interval.total_seconds() == 60


def test_track_record_daily_and_backtest_on_saturday() -> None:
    """The snapshot refreshes at 07:30 IST, after the nightly run and before the open;
    the backtest runs on Saturday morning."""
    scheduler = build_scheduler()
    tr = scheduler.get_job("track-record")
    assert tr is not None
    assert "hour='7'" in str(tr.trigger) and "minute='30'" in str(tr.trigger)
    bt = scheduler.get_job("backtest-sat")
    assert bt is not None
    assert "day_of_week='sat'" in str(bt.trigger) and "hour='8'" in str(bt.trigger)


def test_tracked_jobs_record_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, ...]] = []

    class FakeConn:
        autocommit = False

        def __enter__(self) -> "FakeConn":
            return self

        def __exit__(self, *a: object) -> None:
            return None

    monkeypatch.setattr(main, "connect", lambda: FakeConn())

    def start(conn: object, kind: str, at: object) -> int:
        calls.append(("start", kind))
        return 7

    monkeypatch.setattr(main, "start_run", start)
    monkeypatch.setattr(
        main, "finish_run", lambda conn, run_id, status, detail: calls.append((status, detail))
    )

    def boom(conn: object, now: object) -> str:
        raise ValueError("no TRI")

    main._tracked("backtest", boom)  # logged, not raised
    main._tracked("track_record", lambda conn, now: "track_record_runs 3")
    assert calls == [
        ("start", "backtest"),
        ("failed", "ValueError: no TRI"),
        ("start", "track_record"),
        ("succeeded", "track_record_runs 3"),
    ]


def test_backup_check_runs_daily_after_the_backup() -> None:
    """The backup service dumps at 07:15 IST; the worker checks at 09:05 IST."""
    job = build_scheduler().get_job("backup-check")
    assert job is not None
    assert "hour='9'" in str(job.trigger) and "minute='5'" in str(job.trigger)
