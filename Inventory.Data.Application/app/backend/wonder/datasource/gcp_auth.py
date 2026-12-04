"""Google credentials for the BigQuery adapter, chosen by settings.gcp_auth_mode.

  default    GOOGLE_SERVICE_ACCOUNT_JSON (a key from Key Vault) if set, else ADC. This is the
             current production path and stays the default until WIF is live.
  azure_wif  Keyless. Azure App Service has no GCP metadata server, so the subject token comes
             from the App Service managed identity endpoint (IDENTITY_ENDPOINT/IDENTITY_HEADER),
             is exchanged at Google STS against the platform team's Workload Identity provider,
             and the federated token then impersonates the app SA (inventory-dq-ro-sa). Needs
             roles/iam.workloadIdentityUser on that SA for the managed identity's principal.

Verify on the box (App Service SSH console) without running validation or touching Jira:

    python -m wonder.datasource.gcp_auth

It fetches table metadata for the ledger and PO tables (no scan) and dry-runs a query in the
job project (checks bigquery.jobs.create there; dry runs are free).

Add --select1 to also run REAL queries: a bare `SELECT 1` (proves auth + job creation end to end),
then `SELECT 1 FROM <table> LIMIT 1` per table (proves the SA can actually read each one). SELECT 1
references no columns, so these scan ~0 bytes on tables; the report prints the billed bytes.

    python -m wonder.datasource.gcp_auth --select1
"""
import json
import os
import sys
from typing import Optional
from urllib.parse import urlencode

from google.auth import exceptions, identity_pool

from ..config import settings

BQ_SCOPES = ["https://www.googleapis.com/auth/bigquery"]

_STS_TOKEN_URL = "https://sts.googleapis.com/v1/token"
_JWT_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:jwt"
_IMPERSONATION_URL = ("https://iamcredentials.googleapis.com/v1/projects/-/serviceAccounts/"
                      "%s:generateAccessToken")
# App Service / Functions managed identity protocol version that uses X-IDENTITY-HEADER.
_MI_API_VERSION = "2019-08-01"


def job_project() -> Optional[str]:
    """Project that query jobs run in and are billed to (tables are always fully qualified)."""
    return settings.bq_job_project or settings.gcp_project


def build_credentials():
    """Credentials for bigquery.Client, or None to let the client use ADC."""
    mode = (settings.gcp_auth_mode or "default").strip().lower()
    if mode == "azure_wif":
        return _azure_wif_credentials()
    if mode != "default":
        raise RuntimeError("GCP_AUTH_MODE must be 'default' or 'azure_wif', got %r"
                           % settings.gcp_auth_mode)
    if settings.google_service_account_json:
        from google.oauth2 import service_account
        info = json.loads(settings.google_service_account_json)
        return service_account.Credentials.from_service_account_info(info, scopes=BQ_SCOPES)
    return None


def _azure_wif_credentials():
    missing = [name.upper() for name in ("gcp_wif_audience", "gcp_wif_service_account",
                                         "azure_mi_token_resource")
               if not getattr(settings, name)]
    if missing:
        raise RuntimeError("GCP_AUTH_MODE=azure_wif requires %s" % ", ".join(missing))
    supplier = AzureManagedIdentitySupplier(settings.azure_mi_token_resource,
                                            settings.azure_mi_client_id)
    return identity_pool.Credentials(
        audience=settings.gcp_wif_audience,
        subject_token_type=_JWT_TOKEN_TYPE,
        token_url=_STS_TOKEN_URL,
        subject_token_supplier=supplier,
        service_account_impersonation_url=_IMPERSONATION_URL % settings.gcp_wif_service_account,
        scopes=BQ_SCOPES,
    )


class AzureManagedIdentitySupplier(identity_pool.SubjectTokenSupplier):
    """Hands google-auth an Entra access token for the App Service's managed identity.

    google-auth calls get_subject_token whenever it needs a fresh Google token (about hourly);
    the managed identity endpoint caches its own tokens, so no caching here.
    """

    def __init__(self, resource: str, client_id: Optional[str] = None):
        self._resource = resource
        self._client_id = client_id

    def get_subject_token(self, context, request):
        endpoint = os.environ.get("IDENTITY_ENDPOINT")
        header = os.environ.get("IDENTITY_HEADER")
        if not endpoint or not header:
            raise exceptions.RefreshError(
                "GCP_AUTH_MODE=azure_wif but IDENTITY_ENDPOINT/IDENTITY_HEADER are not set: not "
                "running on Azure App Service, or its managed identity is not turned on. For local "
                "dev use GCP_AUTH_MODE=default with ADC impersonation.")
        params = {"resource": self._resource, "api-version": _MI_API_VERSION}
        if self._client_id:
            params["client_id"] = self._client_id
        sep = "&" if "?" in endpoint else "?"
        resp = request(url=endpoint + sep + urlencode(params), method="GET",
                       headers={"X-IDENTITY-HEADER": header})
        body = resp.data.decode("utf-8") if isinstance(resp.data, bytes) else str(resp.data)
        if resp.status != 200:
            # The endpoint's error body names the problem (e.g. bad resource) and holds no token.
            raise exceptions.RefreshError(
                "Azure managed identity token request failed (HTTP %s): %s" % (resp.status, body[:500]))
        try:
            return json.loads(body)["access_token"]
        except (ValueError, KeyError) as e:
            raise exceptions.RefreshError(
                "Azure managed identity response had no access_token") from e


def check(select1: bool = False) -> int:
    """Auth smoke test: table metadata + a dry-run query (+ real SELECT 1s). Returns an exit code."""
    from google.cloud import bigquery
    creds = build_credentials()
    jp = job_project()
    print("auth mode   : %s" % (settings.gcp_auth_mode or "default"))
    if settings.gcp_auth_mode == "azure_wif":
        print("impersonate : %s" % settings.gcp_wif_service_account)
    print("job project : %s" % jp)
    client = bigquery.Client(project=jp, credentials=creds)
    po_project = settings.bq_po_project or settings.gcp_project
    refs = [
        ("ledger", "%s.%s.%s" % (settings.gcp_project, settings.bq_dataset, settings.bq_ledger_table)),
        ("po", "%s.%s.%s" % (po_project, settings.bq_dataset, settings.bq_po_table)),
        ("catalog", "%s.%s.%s" % (settings.bq_catalog_project, settings.bq_catalog_dataset,
                                  settings.bq_products_table)),
    ] + [("erp", "%s.%s.%s" % (settings.erp_project, settings.erp_dataset, t))
         for t in ("inventitempriceftistaging", "inventdimftistaging")]
    ok = True
    for label, ref in refs:
        try:
            t = client.get_table(ref)
            print("OK   read    %-8s %s (%s rows)" % (label, ref, format(t.num_rows or 0, ",")))
        except Exception as e:  # report every failure, not just the first
            ok = False
            print("FAIL read    %-8s %s: %s" % (label, ref, e))
    # get_table only reads metadata, which succeeds on a VIEW even when its underlying tables are not
    # readable (e.g. wonder_products, a view over wonder-raw-prod.kafka). A dry-run query checks access
    # to every table a view resolves to, so dry-run each ref, not just the ledger. Nothing is billed.
    cfg = bigquery.QueryJobConfig(dry_run=True, use_query_cache=False)
    for label, ref in refs:
        try:
            job = client.query("SELECT 1 FROM `%s` LIMIT 1" % ref, job_config=cfg)
            print("OK   query   %-8s dry run in %s (a real run would scan %s bytes)"
                  % (label, jp, format(job.total_bytes_processed or 0, ",")))
        except Exception as e:
            ok = False
            print("FAIL query   %-8s dry run in %s: %s" % (label, jp, e))
    if select1:
        ok = _select1(client, refs, jp) and ok
    return 0 if ok else 1


def _select1(client, refs, jp) -> bool:
    """Run real (non-dry) queries: bare SELECT 1, then SELECT 1 FROM each table LIMIT 1."""
    ok = True
    queries = [("bare", "SELECT 1", "SELECT 1")] + [
        (label, ref, "SELECT 1 FROM `%s` LIMIT 1" % ref) for label, ref in refs]
    for label, shown, sql in queries:
        try:
            job = client.query(sql)
            rows = list(job.result())
            print("OK   select1 %-8s %s -> %s row(s), %s bytes billed"
                  % (label, shown, len(rows), format(job.total_bytes_billed or 0, ",")))
        except Exception as e:
            ok = False
            print("FAIL select1 %-8s %s: %s" % (label, shown, e))
    return ok


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(check(select1="--select1" in sys.argv[1:]))
