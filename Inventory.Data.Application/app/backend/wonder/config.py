"""Runtime configuration. Reads a local .env (never committed).

The whole point of the adapter design: flip DATA_SOURCE / TICKET_SINK and fill the
BigQuery / Jira slots, and the same validation loop runs against the real services.
With the defaults below it runs fully offline against bundled fixtures.
"""
from typing import Optional
from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict



def _parse_email_list(raw: Optional[str]) -> set[str]:
    """Comma-separated emails: trim, lowercase, drop empty entries."""
    return {e.strip().lower() for e in (raw or "").split(",") if e.strip()}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # --- App datastore (SQLite locally; swap to Cloud SQL Postgres in prod) ---
    app_db_url: str = "sqlite:///./wonder.db"

    # --- Adapters ---
    data_source: str = "fixtures"   # "fixtures" | "bigquery"
    ticket_sink: str = "memory"     # "memory"   | "jira"

    # --- Validation run ---
    history_days: int = 21          # seed builds this many daily runs ending on run_date
    run_date: Optional[str] = None  # YYYY-MM-DD; default = latest fixture/today
    autoclose_consecutive_runs: int = 1  # close after issue absent for N runs

    # --- Over-receipt thresholds (catalog PO-03 / PO-04) ---
    # Per Pavel: 30-99% over is a supply-chain signal (High), >=100% over (received >=2x ordered)
    # is a likely receiving error (Urgent). The >2x "implausible" tier folds into the Urgent band.
    over_receipt_high_pct: float = 0.30    # flag + High floor: received exceeds ordered by >30%
    over_receipt_urgent_pct: float = 1.00  # over-receipt severity split: 30-99% over -> High, >=100% -> Urgent

    # PO-07: an open Purchase PO with nothing received is flagged once it's this many days past its
    # expected receipt date without being cancelled/closed by Supply Chain.
    po_no_receipt_overdue_days: int = 2
    # Only look back this many days from the expected receipt date, so the rule focuses on recently-
    # overdue POs instead of the full historical backlog (keeps the initial run small). 0 = no floor.
    po_no_receipt_overdue_lookback_days: int = 7

    # PO-08: a Purchase PO that received SOMETHING but less than ordered and hasn't been closed by
    # Supply Chain this many days past its expected receipt date. Same lookback semantics as PO-07.
    po_partial_not_closed_days: int = 3
    po_partial_not_closed_lookback_days: int = 7

    # PO-11: a ledger "Correction" transaction (l1_action LIKE '%correct%') with no correction_ref_id.
    # Only scan the last N days of ledger events (recency window; keeps the initial run small).
    po_correction_missing_ref_lookback_days: int = 7

    # PO-09: how far back (days of PO date) the one-time BACKFILL sweeps for the existing backlog
    # (seed.py, or `python -m wonder.backfill_rule PO-09` on a live DB). The nightly run only looks at
    # POs dated the run-date, like the other rules, and re-checks open tickets for a fix.
    # 120 days covers the known Roncadin $0 POs (Sep 2026).
    po_missing_price_lookback_days: int = 120

    # PO-06: a purchased Wonder-family item whose Consumable SKU <> Vendor SKU can't be resolved to a
    # unit conversion in the supply-chain catalog (no catalog record, or the PO's vendor SKU isn't
    # linked). Daily flags items purchased on the run-date; only meaningful when units differ (a
    # conversion is genuinely needed). Backfill sweeps this many days of purchases; keeps the run small.
    po_missing_uom_conversion_lookback_days: int = 7

    # --- Waste thresholds ---
    # Daily facility waste $ thresholds are per-facility-type and live in
    # reference.WASTE_DAILY_THRESHOLDS (banded High/Urgent), not here.

    # --- BigQuery (only used when data_source=bigquery) ---
    gcp_project: Optional[str] = None   # ledger's project (e.g. "wonder-gold-prod")
    bq_dataset: Optional[str] = None
    bq_ledger_table: Optional[str] = None   # e.g. "unified_inventory_ledger"
    bq_po_table: Optional[str] = None        # e.g. "purchase_order_table"
    # The PO table now lives in its own GCP project (silver), separate from the ledger's (gold), though
    # both still share bq_dataset. Falls back to gcp_project when unset, so a single-project config
    # (local/dev with both tables in one project) still works without setting this.
    # Env name is GCP_PO_PROJECT everywhere it's set (.env, pipeline, Terraform); BQ_PO_PROJECT
    # also accepted. Without the alias the field read only BQ_PO_PROJECT, so GCP_PO_PROJECT was
    # silently ignored and PO queries fell back to gold, where the PO table doesn't exist.
    bq_po_project: Optional[str] = Field(
        default=None, validation_alias=AliasChoices("gcp_po_project", "bq_po_project"))
    # Supply-chain product/UoM catalog — the master unit-conversion source used by PO-06.
    # hdr_product_sku = PO consumable_sku; vendor_product_skus = PO supplier_sku. Lives in its own
    # project: it was NOT moved to gold with the ledger (verified 2026-12-01, a view in dw-prod-brd).
    bq_catalog_project: str = "wonder-dw-prod-brd"
    bq_catalog_dataset: str = "supply_chain_catalog"
    bq_products_table: str = "wonder_products"
    google_application_credentials: Optional[str] = None  # path to read-only SA key
    # Raw SA key JSON (e.g. pulled from Azure Key Vault into an env var / App Setting) — used instead
    # of a key *file* when the runtime has no GCP ADC available (Cloud Run does; Azure does not).
    # If unset, falls back to google_application_credentials / ADC as before.
    google_service_account_json: Optional[str] = None
    # ERP standard-cost source (Dynamics), cross-project; ITEMID = consumable_sku. See SCHEMA_NOTES.md.
    erp_project: str = "wonder-raw-prod"
    erp_dataset: str = "erp_prod_batch"
    # Project that query JOBS run in and are billed to, separate from the projects the tables live in
    # (every query names its tables fully as project.dataset.table). Wonder grants the app's SA
    # `WonderDWJob` (bigquery.jobs.create) only on its own project, won-inventory-dq, and read-only
    # `WonderDWReader` on the datasets it reads, so with that SA this must be "won-inventory-dq".
    # Unset (or empty) = gcp_project, which is the old single-project behaviour.
    bq_job_project: Optional[str] = None
    # Per-query BigQuery scan cap in GB (maximum_bytes_billed), env BQ_MAX_GB. A query that would scan
    # more is refused by BigQuery before it runs, so nothing is billed. The prod ledger,
    # wonder-gold-prod.inventory.consolidated_inventory_ledger, is a view that partition filters
    # can't prune: PO-01 alone needed ~136 GB in Dec 2026, so 60 refuses it. Raise this per
    # environment instead of editing code.
    bq_max_gb: float = 60

    # --- GCP auth mode ---
    # "default":   GOOGLE_SERVICE_ACCOUNT_JSON if set, else ADC (gcloud / GOOGLE_APPLICATION_CREDENTIALS).
    #              For local dev without a key, use ADC impersonating the app SA:
    #              gcloud auth application-default login --impersonate-service-account=<gcp_wif_service_account>
    # "azure_wif": keyless. Azure App Service managed identity token -> Google STS (Workload Identity
    #              Federation) -> impersonate gcp_wif_service_account. Needs the three GCP_WIF_*/AZURE_MI_TOKEN_RESOURCE settings below and
    #              the App Service's system-assigned (or user-assigned) managed identity turned on.
    gcp_auth_mode: str = "default"
    # Full provider resource name, from the platform team's WIF pool/provider:
    # //iam.googleapis.com/projects/<PROJECT_NUMBER>/locations/global/workloadIdentityPools/<POOL>/providers/<PROVIDER>
    gcp_wif_audience: Optional[str] = None
    # SA to impersonate, e.g. inventory-dq-ro-sa@won-inventory-dq.iam.gserviceaccount.com
    gcp_wif_service_account: Optional[str] = None
    # The Entra "resource" the managed-identity token is requested for (api://AzureADTokenExchange).
    # NOTE: the issued v2.0 token's `aud` claim is that resource's app GUID, not the URI (verified on
    # dev 2026-12-01: aud=fb60f99c-7a34-4190-8149-302f77469936), so the GCP provider's
    # allowed_audiences must list the GUID. Issuer is login.microsoftonline.com/<tenant>/v2.0.
    azure_mi_token_resource: Optional[str] = None
    # Only for a USER-assigned managed identity; leave unset for the system-assigned one.
    azure_mi_client_id: Optional[str] = None

    # --- Jira Cloud (only used when ticket_sink=jira) ---
    jira_base_url: Optional[str] = None      # https://your-org.atlassian.net
    jira_email: Optional[str] = None
    jira_api_token: Optional[str] = None
    jira_project_key: str = "WIQ"
    jira_issue_type: str = "Task"
    jira_fingerprint_field: Optional[str] = None  # customfield_xxxxx (else a label is used)
    jira_done_transition: str = "Done"       # transition name used for auto-close

    # --- Dev server ---
    cors_origins: str = "*"

    # --- Sign-in (who is using the console) ---
    # Sign-in itself is App Service built-in authentication ("Easy Auth") in front of the app, set up
    # as a custom OpenID Connect provider against Okta (dev: grubhub.okta.com/oauth2/default). The app
    # has no login code. It only reads the signed-in user that Easy Auth passes in request headers.
    # "none":     no sign-in (local dev, or before Easy Auth is on). Everyone acts as dev_user_*.
    # "easyauth": read the user from Easy Auth's X-MS-CLIENT-PRINCIPAL* headers. Only turn this on
    #             once Easy Auth is enabled. Easy Auth strips those headers from incoming requests,
    #             but without it anyone could send them and act as someone else.
    app_env: str = "local"  # "local" | "dev" | "qa" | "prod" (non-local requires AUTH_MODE=easyauth)
    auth_mode: str = "none"
    dev_user_name: str = "Mike Dietrich"
    dev_user_email: Optional[str] = None
    # Okta RBAC groups (read from Easy Auth X-MS-CLIENT-PRINCIPAL groups claims) + email fallback
    # so admins can be gated immediately even before Okta's groups claim is added (ETSD-36695).
    okta_admin_group: str = "wonder-inventory-admin"
    okta_viewer_group: str = "wonder-inventory-viewer"
    admin_emails: str = ""  # comma-separated, case-insensitive
    # Temporary testing override. Listed emails resolve strictly to viewer, even if the user is in
    # the Okta admin group or in ADMIN_EMAILS. Same format: comma-separated, case-insensitive.
    viewer_emails: str = ""
    # Shared secret for the nightly trigger (the Azure Function). It calls /api/scheduled/run and
    # /api/scheduled/runinfo, which are excluded from Easy Auth (the Function can't sign in to Okta)
    # and require this value in the X-Run-Secret header instead. Unset = those endpoints refuse (403).
    run_trigger_secret: Optional[str] = None

    # --- Daily scheduler (localhost stand-in for Cloud Scheduler) ---
    # Off by default; at go-live leave this off and let Cloud Scheduler drive POST /api/run instead
    # (so the job isn't double-triggered). When on, the backend runs the prior-day validation nightly.
    scheduler_enabled: bool = False
    scheduler_hour: int = 0     # America/Los_Angeles — 00:15 PST = just after the data day closes
    scheduler_minute: int = 15
    scheduler_catchup_on_start: bool = True  # if the latest run is behind yesterday, run once at startup


    def parsed_admin_emails(self) -> set[str]:
        return _parse_email_list(self.admin_emails)

    def parsed_viewer_emails(self) -> set[str]:
        return _parse_email_list(self.viewer_emails)

    def is_local_env(self) -> bool:
        return (self.app_env or "").strip().lower() in ("", "local", "test")

    def validate_runtime_security(self) -> None:
        """Fail fast if a deployed environment (dev/qa/prod) is configured with AUTH_MODE!=easyauth."""
        if not self.is_local_env() and (self.auth_mode or "").strip().lower() != "easyauth":
            raise RuntimeError(
                f"APP_ENV={self.app_env!r} requires AUTH_MODE='easyauth' "
                f"(got {self.auth_mode!r}); refusing to fall back to unauthenticated mode outside local dev."
            )


settings = Settings()
