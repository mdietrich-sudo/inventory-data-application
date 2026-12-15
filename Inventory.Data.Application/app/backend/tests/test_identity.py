import base64
import json

from fastapi import FastAPI
from fastapi.testclient import TestClient

from wonder.api.identity import user_from_headers
from wonder.api.routes import router
from wonder.config import settings


def _principal(*claims):
    body = {"auth_typ": "okta", "claims": [{"typ": t, "val": v} for t, v in claims]}
    return base64.b64encode(json.dumps(body).encode()).decode()


def _client():
    app = FastAPI()   # just the routes: no startup, so no database or BigQuery
    app.include_router(router)
    return TestClient(app)


def test_name_and_email_come_from_okta_claims():
    u = user_from_headers(_principal(("name", "Pat Lee"), ("email", "pat@wonder.com")), "00u123")
    assert (u.name, u.email) == ("Pat Lee", "pat@wonder.com")


def test_falls_back_to_given_and_family_name_then_header():
    u = user_from_headers(_principal(("given_name", "Pat"), ("family_name", "Lee")), None)
    assert u.name == "Pat Lee"
    u = user_from_headers(None, "pat@wonder.com")
    assert (u.name, u.email) == ("pat@wonder.com", "pat@wonder.com")


def test_garbage_principal_is_ignored():
    assert user_from_headers("not base64 json!!", None) is None


def test_me_without_sign_in_is_the_dev_user(monkeypatch):
    monkeypatch.setattr(settings, "auth_mode", "none")
    monkeypatch.setattr(settings, "dev_user_name", "Dev Person")
    r = _client().get("/api/me", headers={"X-MS-CLIENT-PRINCIPAL-NAME": "spoofed@x.com"})
    assert r.status_code == 200
    assert r.json() == {"name": "Dev Person", "email": None, "authMode": "none"}   # headers ignored


def test_me_with_easy_auth(monkeypatch):
    monkeypatch.setattr(settings, "auth_mode", "easyauth")
    c = _client()
    assert c.get("/api/me").status_code == 401
    r = c.get("/api/me", headers={"X-MS-CLIENT-PRINCIPAL": _principal(("name", "Pat Lee"), ("email", "pat@wonder.com"))})
    assert r.json() == {"name": "Pat Lee", "email": "pat@wonder.com", "authMode": "easyauth"}


def test_scheduled_endpoints_need_the_trigger_secret(monkeypatch):
    from wonder.api import routes
    monkeypatch.setattr(settings, "auth_mode", "easyauth")
    monkeypatch.setattr(routes, "_run", lambda body, db: {"ran": "2026-12-14"})
    monkeypatch.setattr(routes, "runinfo", lambda db: {"runDate": "2026-12-14"})
    c = _client()

    monkeypatch.setattr(settings, "run_trigger_secret", None)            # not configured: refuse
    assert c.post("/api/scheduled/run", headers={"X-Run-Secret": "anything"}).status_code == 403

    monkeypatch.setattr(settings, "run_trigger_secret", "s3cret")
    assert c.post("/api/scheduled/run").status_code == 401                # no header
    assert c.post("/api/scheduled/run", headers={"X-Run-Secret": "wrong"}).status_code == 401
    ok = {"X-Run-Secret": "s3cret"}
    assert c.post("/api/scheduled/run", headers=ok, json={}).json() == {"ran": "2026-12-14"}
    assert c.get("/api/scheduled/runinfo", headers=ok).json() == {"runDate": "2026-12-14"}
    assert c.post("/api/run", json={}).status_code == 401                 # console's run needs a user
