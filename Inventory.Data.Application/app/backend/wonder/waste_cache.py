"""Dashboard waste-by-location, cached per run date.

It is a live BigQuery aggregation over the ledger view, which can't prune, so it takes a while. The
daily run warms it as it finishes (jobs.daily.run_daily), so the first console load after a new run
reads it from memory instead of waiting on BigQuery. The cache is per worker process.

It follows the WASTE-DAILY rule's on/off switch: with that rule disabled in Admin, nothing is queried.
"""
from .config import settings
from .datasource import get_datasource
from .models import Rule

RULE_ID = "WASTE-DAILY"

_CACHE = {}  # run_date -> list of rows


def enabled(db) -> bool:
    rule = db.get(Rule, RULE_ID)
    return bool(rule and rule.enabled)


def get(db, run_date: str):
    """Waste-by-location rows for run_date: [] off-BigQuery or with the rule disabled (not cached,
    so turning the rule on takes effect at once), and [] (cached) on a query error."""
    if settings.data_source != "bigquery" or not enabled(db):
        return []
    if run_date in _CACHE:
        return _CACHE[run_date]
    try:
        from .rules.bq_finder import waste_by_location
        rows = waste_by_location(get_datasource([run_date]), run_date)
    except Exception:  # pragma: no cover - network/perm
        rows = []
    _CACHE[run_date] = rows
    return rows
