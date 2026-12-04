"""GCP auth selection + the keyless Azure managed identity -> WIF -> SA impersonation chain.

No network: a fake google-auth transport stands in for the Azure identity endpoint, Google STS
and IAM Credentials, so the whole token refresh path is exercised offline.
"""
import json
import os
from urllib.parse import parse_qs, urlparse

os.environ.setdefault("APP_DB_URL", "sqlite:///./test_wonder.db")
os.environ.setdefault("DATA_SOURCE", "fixtures")
os.environ.setdefault("TICKET_SINK", "memory")

import pytest  # noqa: E402
from google.auth import exceptions  # noqa: E402

from wonder.config import settings  # noqa: E402
from wonder.datasource import gcp_auth  # noqa: E402

AUDIENCE = ("//iam.googleapis.com/projects/123456/locations/global/"
            "workloadIdentityPools/azure-pool/providers/entra")
SA = "inventory-dq-ro-sa@won-inventory-dq.iam.gserviceaccount.com"
RESOURCE = "api://AzureADTokenExchange"
ENDPOINT = "http://169.254.129.2:8081/msi/token"


class _Resp:
    def __init__(self, status, payload):
        self.status = status
        self.headers = {"content-type": "application/json"}
        self.data = json.dumps(payload).encode() if not isinstance(payload, bytes) else payload


class _FakeTransport:
    """Records calls; answers the Azure MI endpoint, Google STS and IAM Credentials."""

    def __init__(self, mi_status=200):
        self.calls = []
        self.mi_status = mi_status

    def __call__(self, url, method="GET", body=None, headers=None, timeout=None, **kw):
        self.calls.append({"url": url, "method": method, "body": body, "headers": headers or {}})
        if url.startswith(ENDPOINT):
            if self.mi_status != 200:
                return _Resp(self.mi_status, {"error": "invalid_resource"})
            return _Resp(200, {"access_token": "azure-jwt", "expires_on": "9999999999"})
        if url.startswith("https://sts.googleapis.com/"):
            return _Resp(200, {"access_token": "federated-token", "issued_token_type":
                               "urn:ietf:params:oauth:token-type:access_token",
                               "token_type": "Bearer", "expires_in": 3600})
        if url.startswith("https://iamcredentials.googleapis.com/"):
            return _Resp(200, {"accessToken": "sa-token", "expireTime": "2099-01-01T00:00:00Z"})
        raise AssertionError("unexpected URL " + url)


@pytest.fixture
def wif(monkeypatch):
    monkeypatch.setattr(settings, "gcp_auth_mode", "azure_wif")
    monkeypatch.setattr(settings, "gcp_wif_audience", AUDIENCE)
    monkeypatch.setattr(settings, "gcp_wif_service_account", SA)
    monkeypatch.setattr(settings, "azure_mi_token_resource", RESOURCE)
    monkeypatch.setattr(settings, "azure_mi_client_id", None)
    monkeypatch.setenv("IDENTITY_ENDPOINT", ENDPOINT)
    monkeypatch.setenv("IDENTITY_HEADER", "secret-header")


def test_job_project_overrides_table_project(monkeypatch):
    monkeypatch.setattr(settings, "gcp_project", "wonder-gold-prod")
    monkeypatch.setattr(settings, "bq_job_project", None)
    assert gcp_auth.job_project() == "wonder-gold-prod"
    monkeypatch.setattr(settings, "bq_job_project", "")  # empty pipeline var = unset
    assert gcp_auth.job_project() == "wonder-gold-prod"
    monkeypatch.setattr(settings, "bq_job_project", "won-inventory-dq")
    assert gcp_auth.job_project() == "won-inventory-dq"


def test_default_mode_without_key_uses_adc(monkeypatch):
    monkeypatch.setattr(settings, "gcp_auth_mode", "default")
    monkeypatch.setattr(settings, "google_service_account_json", None)
    assert gcp_auth.build_credentials() is None


def test_unknown_mode_rejected(monkeypatch):
    monkeypatch.setattr(settings, "gcp_auth_mode", "keyless")
    with pytest.raises(RuntimeError, match="GCP_AUTH_MODE"):
        gcp_auth.build_credentials()


def test_wif_names_missing_settings(wif, monkeypatch):
    monkeypatch.setattr(settings, "gcp_wif_audience", None)
    monkeypatch.setattr(settings, "azure_mi_token_resource", None)
    with pytest.raises(RuntimeError) as e:
        gcp_auth.build_credentials()
    assert "GCP_WIF_AUDIENCE" in str(e.value) and "AZURE_MI_TOKEN_RESOURCE" in str(e.value)
    assert "GCP_WIF_SERVICE_ACCOUNT" not in str(e.value)


def test_wif_full_refresh_chain(wif):
    creds = gcp_auth.build_credentials()
    transport = _FakeTransport()
    creds.refresh(transport)
    assert creds.token == "sa-token"

    mi, sts, iam = transport.calls
    # 1. Azure managed identity endpoint, with the App Service header and the configured resource.
    q = parse_qs(urlparse(mi["url"]).query)
    assert mi["method"] == "GET" and mi["headers"]["X-IDENTITY-HEADER"] == "secret-header"
    assert q["resource"] == [RESOURCE] and q["api-version"] == ["2019-08-01"]
    assert "client_id" not in q
    # 2. Google STS exchange of that Azure JWT against the WIF provider.
    form = parse_qs(sts["body"].decode() if isinstance(sts["body"], bytes) else sts["body"])
    assert form["subject_token"] == ["azure-jwt"]
    assert form["audience"] == [AUDIENCE]
    assert form["subject_token_type"] == ["urn:ietf:params:oauth:token-type:jwt"]
    # 3. Impersonation of the app SA with the federated token.
    assert iam["url"].endswith("/serviceAccounts/%s:generateAccessToken" % SA)
    assert iam["headers"]["authorization"] == "Bearer federated-token"
    assert json.loads(iam["body"])["scope"] == gcp_auth.BQ_SCOPES


def test_wif_user_assigned_identity_sends_client_id(wif, monkeypatch):
    monkeypatch.setattr(settings, "azure_mi_client_id", "11111111-2222-3333-4444-555555555555")
    transport = _FakeTransport()
    gcp_auth.build_credentials().refresh(transport)
    q = parse_qs(urlparse(transport.calls[0]["url"]).query)
    assert q["client_id"] == ["11111111-2222-3333-4444-555555555555"]


def test_wif_off_azure_gives_clear_error(wif, monkeypatch):
    monkeypatch.delenv("IDENTITY_ENDPOINT")
    with pytest.raises(exceptions.RefreshError, match="managed identity is not turned on"):
        gcp_auth.build_credentials().refresh(_FakeTransport())


def test_wif_identity_endpoint_error_surfaces(wif):
    with pytest.raises(exceptions.RefreshError, match="HTTP 400.*invalid_resource"):
        gcp_auth.build_credentials().refresh(_FakeTransport(mi_status=400))


def test_select1_runs_real_queries_per_table(monkeypatch, capsys):
    ran = []

    class Job:
        total_bytes_billed = 0

        def result(self):
            return [(1,)]

    class Client:
        def query(self, sql, job_config=None):
            ran.append(sql)
            return Job()

    refs = [("ledger", "p.d.t1"), ("po", "p.d.t2")]
    assert gcp_auth._select1(Client(), refs, "jp") is True
    assert ran == ["SELECT 1", "SELECT 1 FROM `p.d.t1` LIMIT 1", "SELECT 1 FROM `p.d.t2` LIMIT 1"]
    assert capsys.readouterr().out.count("OK   select1") == 3


def test_select1_reports_failure_per_table(capsys):
    class Client:
        def query(self, sql, job_config=None):
            if "t2" in sql:
                raise RuntimeError("403 denied")

            class Job:
                total_bytes_billed = 0

                def result(self):
                    return [(1,)]
            return Job()

    assert gcp_auth._select1(Client(), [("a", "p.d.t1"), ("b", "p.d.t2")], "jp") is False
    out = capsys.readouterr().out
    assert "OK   select1 a" in out and "FAIL select1 b" in out
