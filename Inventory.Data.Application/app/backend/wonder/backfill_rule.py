"""One-time backlog seed for specific rules on a LIVE database (no reset — unlike seed.py).

The nightly run only looks at what's new (e.g. PO-09: POs dated the run-date). When a rule is added
or widened after go-live, its existing backlog has to be caught once with the rule's backfill window
(PO-09: settings.po_missing_price_lookback_days). This runs just those rules in backfill mode against
the latest run date, through the normal path: dedup by fingerprint (already-open tickets are left
alone), routing, Jira ticket creation, and the auto-close re-check of only those rules' open tickets.

LIVE: with TICKET_SINK=jira this creates real Jira tickets. Use --dry-run first to see the count.

    python -m wonder.backfill_rule PO-09 --dry-run
    python -m wonder.backfill_rule PO-09
"""
import argparse

from sqlalchemy import select

from .config import settings
from .db import SessionLocal
from .models import Error, Rule, ValidationRun
from .datasource import get_datasource
from .tickets import get_ticket_sink
from .jobs.validate import run_validation, fingerprint, OPEN_STATES


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("rule_ids", nargs="+", help="rule ids to backfill, e.g. PO-09")
    ap.add_argument("--dry-run", action="store_true", help="count what would be created; write nothing")
    args = ap.parse_args(argv)
    rule_ids = set(args.rule_ids)

    if settings.data_source != "bigquery":
        raise SystemExit("data_source is not bigquery — backfill needs live BigQuery. Aborting.")

    db = SessionLocal()
    try:
        known = {r.id for r in db.scalars(select(Rule).where(Rule.enabled.is_(True)))}
        missing = rule_ids - known
        if missing:
            raise SystemExit("Not enabled / unknown rule(s): %s" % ", ".join(sorted(missing)))
        # Same date as the latest run: doesn't move the console's run date forward, and tickets the
        # nightly already raised for that date aren't counted as a recurrence.
        run_date = db.scalar(select(ValidationRun.run_date).order_by(ValidationRun.run_date.desc()))
        if not run_date:
            raise SystemExit("No prior runs; seed the database first.")
        ds = get_datasource([run_date])

        if args.dry_run:
            from .rules.bq_finder import find_bigquery
            rules = [r for r in db.scalars(select(Rule)) if r.id in rule_ids]
            findings, _ = find_bigquery(ds, run_date, rules, backfill=True)
            new = 0
            for f in findings:
                ex = db.scalars(select(Error).where(Error.fingerprint == fingerprint(f.rule_id, f.entity_key))
                                .order_by(Error.id.desc())).first()
                new += not (ex and ex.status in OPEN_STATES)
            print("DRY RUN %s as of %s: %d finding(s), %d would be NEW tickets (sink=%s). Nothing written."
                  % (", ".join(sorted(rule_ids)), run_date, len(findings), new, settings.ticket_sink))
            return

        sink = get_ticket_sink()
        run = run_validation(db, run_date, ds, sink, backfill=True, rule_ids=rule_ids)
        print("BACKFILL %s as of %s: seen=%d new=%d auto-closed=%d (sink=%s)"
              % (", ".join(sorted(rule_ids)), run_date, run.error_count, run.new_count,
                 run.autoclosed_count, settings.ticket_sink))
        # Drop this partial run's record: the dashboard trend takes the LAST run of each day, and a
        # one-rule run would make that day dip. The tickets it created stay.
        db.delete(run)
        db.commit()
    finally:
        db.close()


if __name__ == "__main__":
    main()
