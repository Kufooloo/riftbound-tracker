"""Long-running scheduler for the collector container."""

from __future__ import annotations

import logging

from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from . import db
from .cli import run_job
from .config import Settings

log = logging.getLogger(__name__)


def _safe(name: str, settings: Settings) -> None:
    try:
        run_job(name, settings)
    except Exception:
        log.exception("scheduled job %s failed", name)  # the failure is also in collector_run


def run_forever(settings: Settings) -> None:
    conn = db.connect(settings.database_url)
    db.apply_schema(conn)
    conn.close()

    sched = BlockingScheduler(timezone=settings.timezone)
    jobs = [
        ("catalog", CronTrigger(hour=5, minute=10)),
        # TCGCSV updates once a day; checking last-updated.txt every 2 hours is one tiny request.
        ("prices", IntervalTrigger(hours=2)),
        ("bluesky", IntervalTrigger(minutes=30)),
        ("youtube", IntervalTrigger(hours=3)),
        ("decks", IntervalTrigger(hours=6)),
        ("tag", IntervalTrigger(minutes=30)),
        # Signals then alerts, every 3 hours (alerts dedupe, so reruns don't repeat messages).
        ("signals", CronTrigger(hour="*/3", minute=40)),
        ("alerts", CronTrigger(hour="*/3", minute=50)),
    ]
    for name, trigger in jobs:
        sched.add_job(_safe, trigger, args=[name, settings], id=name, max_instances=1,
                      coalesce=True, misfire_grace_time=600)
    # Run everything once at start-up so a fresh install fills quickly.
    for name in ("catalog", "prices", "bluesky", "youtube", "decks", "tag", "signals"):
        _safe(name, settings)
    log.info("scheduler started")
    sched.start()
