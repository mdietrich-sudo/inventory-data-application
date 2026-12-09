import time

from wonder import scheduler
from wonder.config import settings


def test_startup_does_not_wait_for_the_catch_up(monkeypatch):
    calls = []
    monkeypatch.setattr(settings, "scheduler_enabled", True)
    monkeypatch.setattr(settings, "scheduler_catchup_on_start", True)
    monkeypatch.setattr(scheduler, "_catch_up", lambda: (time.sleep(30), calls.append("ran")))
    t0 = time.monotonic()
    scheduler.start()
    try:
        assert time.monotonic() - t0 < 2          # returned immediately, not after the 30s catch-up
        assert calls == []                         # catch-up did not run inline
        job = scheduler._scheduler.get_job("startup-catch-up")
        assert job is not None and job.func is scheduler._catch_up
        assert scheduler._scheduler.get_job("daily-validation") is not None
    finally:
        scheduler.shutdown()


def test_a_second_run_is_skipped_while_one_is_in_progress(monkeypatch):
    ran = []
    monkeypatch.setattr(scheduler, "run_daily", lambda db: ran.append(db))
    assert scheduler._run_lock.acquire(blocking=False)   # a run is in progress
    try:
        scheduler._run_daily_job()
        assert ran == []
    finally:
        scheduler._run_lock.release()
    monkeypatch.setattr(scheduler, "SessionLocal", lambda: type("DB", (), {"close": lambda self: None})())
    monkeypatch.setattr(scheduler, "run_daily", lambda db: (_ for _ in ()).throw(RuntimeError("boom")))
    scheduler._run_daily_job()                           # a failed run still releases the lock
    assert scheduler._run_lock.acquire(blocking=False)
    scheduler._run_lock.release()
