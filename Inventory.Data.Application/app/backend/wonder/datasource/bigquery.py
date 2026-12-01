"""BigQuery adapter (used only when DATA_SOURCE=bigquery).

Reads the prior-day ledger partition and the PO table via the Storage/Query API and
returns rows as plain dicts keyed by schema_map column names. Pushdown-to-SQL of the
rule logic is a later optimization (PLAN Phase 6); this first pass selects the
partition and lets the Python engine evaluate, which is fine at prototype volumes.

Auth: see gcp_auth.py — SA key JSON from Key Vault or ADC (GCP_AUTH_MODE=default), or keyless
Azure managed identity -> Workload Identity Federation (GCP_AUTH_MODE=azure_wif).
"""
from typing import List, Dict, Optional

from .base import DataSource
from ..config import settings
from ..schema_map import LEDGER_TABLE, PO_TABLE, LEDGER


class BigQueryDataSource(DataSource):
    def __init__(self):
        try:
            from google.cloud import bigquery  # noqa
        except ImportError as e:  # pragma: no cover
            raise RuntimeError(
                "DATA_SOURCE=bigquery requires google-cloud-bigquery. "
                "Install with: pip install 'google-cloud-bigquery>=3.17'"
            ) from e
        from google.cloud import bigquery
        for req in ("gcp_project", "bq_dataset", "bq_ledger_table", "bq_po_table"):
            if not getattr(settings, req):
                raise RuntimeError("DATA_SOURCE=bigquery requires %s in .env" % req.upper())
        from .gcp_auth import build_credentials, job_project
        self._bq = bigquery
        # The client's project is where query jobs run and bill (bq_job_project, e.g.
        # won-inventory-dq), not where the tables live; every query names its tables in full.
        self.client = bigquery.Client(project=job_project(), credentials=build_credentials())

    def _q(self, table: str, project: Optional[str] = None) -> str:
        return "`%s.%s.%s`" % (project or settings.gcp_project, settings.bq_dataset, table)

    def fetch_table(self, table: str, run_date: Optional[str] = None) -> List[Dict]:
        if table == PO_TABLE:
            po_project = settings.bq_po_project or settings.gcp_project
            sql = "SELECT * FROM %s" % self._q(settings.bq_po_table, po_project)
            return [dict(r) for r in self.client.query(sql).result()]
        if table == LEDGER_TABLE:
            col = LEDGER["txn_date"]
            sql = "SELECT * FROM %s WHERE %s = @run_date" % (self._q(settings.bq_ledger_table), col)
            cfg = self._bq.QueryJobConfig(query_parameters=[
                self._bq.ScalarQueryParameter("run_date", "DATE", run_date)
            ])
            return [dict(r) for r in self.client.query(sql, job_config=cfg).result()]
        return []
