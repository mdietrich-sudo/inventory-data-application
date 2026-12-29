"""Tests for Easy Auth (Okta) identity, group RBAC, ADMIN_EMAILS fallback, APP_ENV, and async runs."""
import base64
import json
import threading
import time

import pytest
from fastapi.testclient import TestClient

from wonder.api.identity import user_from_headers
from wonder.config import settings
from wonder.main import app


def _principal(*claims) -> str:
    payload = {"auth_typ": "okta", "claims": [{"typ": t, "val": v} for t, v in claims]}
    return base64.b64encode(json.dumps(payload).encode()).decode()


def _client() -> TestClient:
    return TestClient(app)


def _reset_run_state():
    from wonder.api import routes
    with routes._RUN_LOCK:
        routes._RUN_STATE.update({
            "running": False,
            "runId": None,
            "requestedDate": None,
            "startedAt": None,
            "finishedAt": None,
            "lastResult": None,
            "lastError": None,
        })


def test_user_from_headers_reads_okta_claims_and_multiple_groups():
    h = _principal(
        ("name", "Alex Rivera"),
        ("email", "alex@wonder.com"),
        ("groups", "Everyone"),
        ("groups", "wonder-inventory-viewer"),
        ("groups", "wonder-inventory-admin"),
    )
    u = user_from_headers(h, "ignored@wonder.com")
    assert u is not None
    assert u.name == "Alex Rivera"
    assert u.email == "alex@wonder.com"
    assert u.auth_mode == "easyauth"
    assert u.groups == ["Everyone", "wonder-inventory-viewer", "wonder-inventory-admin"]
    assert u.roles == ["admin"]
    assert u.is_admin is True


def test_user_from_headers_viewer_when_only_viewer_group_and_denied_when_no_groups():
    h_viewer = _principal(
        ("name", "Viewer User"),
        ("email", "viewer@wonder.com"),
        ("groups", "Everyone"),
        ("groups", "wonder-inventory-viewer"),
    )
    u = user_from_headers(h_viewer, None)
    assert u is not None
    assert u.roles == ["viewer"]
    assert u.is_admin is False

    h_none = _principal(("given_name", "Sam"), ("family_name", "Kim"), ("preferred_username", "sam@wonder.com"))
    u2 = user_from_headers(h_none, None)
    assert u2 is not None
    assert u2.name == "Sam Kim"
    assert u2.roles == []
    assert u2.is_admin is False


def test_user_from_headers_falls_back_to_principal_name_and_handles_garbage():
    u = user_from_headers("not-valid-base64!!!", "jordan@wonder.com")
    assert u is not None
    assert u.name == "jordan@wonder.com"
    assert u.email == "jordan@wonder.com"
    assert u.roles == []
    assert user_from_headers(None, None) is None


def test_me_in_local_mode_grants_admin_and_ignores_headers(monkeypatch):
    monkeypatch.setattr(settings, "app_env", "local")
    monkeypatch.setattr(settings, "auth_mode", "none")
    monkeypatch.setattr(settings, "dev_user_name", "Dev Person")
    monkeypatch.setattr(settings, "dev_user_email", None)
    r = _client().get("/api/me", headers={"X-MS-CLIENT-PRINCIPAL-NAME": "spoofed@x.com"})
    assert r.status_code == 200
    assert r.json() == {
        "name": "Dev Person",
        "email": None,
        "authMode": "none",
        "roles": ["admin"],
        "groups": [],
        "isAdmin": True,
    }


def test_non_local_app_env_refuses_auth_mode_none(monkeypatch):
    for env in ("dev", "qa", "prod", "staging"):
        monkeypatch.setattr(settings, "app_env", env)
        monkeypatch.setattr(settings, "auth_mode", "none")
        with pytest.raises(RuntimeError, match="requires AUTH_MODE='easyauth'"):
            settings.validate_runtime_security()

    monkeypatch.setattr(settings, "app_env", "prod")
    monkeypatch.setattr(settings, "auth_mode", "easyauth")
    settings.validate_runtime_security()  # ok


def test_okta_admin_group_and_viewer_rbac_on_all_admin_endpoints(monkeypatch):
    from wonder.api import routes
    _reset_run_state()
    monkeypatch.setattr(settings, "app_env", "dev")
    monkeypatch.setattr(settings, "auth_mode", "easyauth")
    monkeypatch.setattr(settings, "admin_emails", "")
    monkeypatch.setattr(routes, "_trigger_async_run", lambda body: {"status": "accepted", "runId": "test1"})

    c = _client()

    # Unauthenticated -> 401
    assert c.get("/api/me").status_code == 401
    assert c.post("/api/run", json={}).status_code == 401

    # Viewer (wonder-inventory-viewer, not admin) -> reads OK, all 6 writes + /run + /sync -> 403
    viewer_hdr = {"X-MS-CLIENT-PRINCIPAL": _principal(
        ("name", "Pat Viewer"),
        ("email", "pat@wonder.com"),
        ("groups", "Everyone"),
        ("groups", "wonder-inventory-viewer"),
    )}
    me_v = c.get("/api/me", headers=viewer_hdr)
    assert me_v.status_code == 200
    assert me_v.json()["roles"] == ["viewer"]
    assert me_v.json()["isAdmin"] is False

    assert c.patch("/api/rules/PO-01", json={"enabled": True}, headers=viewer_hdr).status_code == 403
    assert c.put("/api/thresholds", json={"bands": []}, headers=viewer_hdr).status_code == 403
    assert c.put("/api/waste-combos", json={"combos": []}, headers=viewer_hdr).status_code == 403
    assert c.put("/api/retention", json={"days": 30}, headers=viewer_hdr).status_code == 403
    assert c.post("/api/retention/purge", headers=viewer_hdr).status_code == 403
    assert c.put("/api/xfer-aging", json={"noPickDays": 2, "notReceivedDays": 3}, headers=viewer_hdr).status_code == 403
    assert c.post("/api/sync", headers=viewer_hdr).status_code == 403
    assert c.post("/api/run", json={}, headers=viewer_hdr).status_code == 403

    # Admin via multi-value Okta groups (case-insensitive) -> allowed
    admin_hdr = {"X-MS-CLIENT-PRINCIPAL": _principal(
        ("name", "Mike Admin"),
        ("email", "mike@wonder.com"),
        ("groups", "Everyone"),
        ("groups", "Wonder-Inventory-Admin"),
    )}
    me_a = c.get("/api/me", headers=admin_hdr)
    assert me_a.status_code == 200
    assert me_a.json()["roles"] == ["admin"]
    assert me_a.json()["isAdmin"] is True
    assert c.post("/api/run", json={}, headers=admin_hdr).status_code == 200
    assert c.put("/api/thresholds", json={"bands": []}, headers=admin_hdr).status_code == 200


def test_admin_emails_fallback_grants_admin_without_okta_groups(monkeypatch):
    from wonder.api import routes
    monkeypatch.setattr(settings, "app_env", "dev")
    monkeypatch.setattr(settings, "auth_mode", "easyauth")
    monkeypatch.setattr(settings, "admin_emails", "  Mike@Wonder.com , karora@wonder.com ")
    monkeypatch.setattr(routes, "_trigger_async_run", lambda body: {"status": "accepted", "runId": "test2"})

    c = _client()
    hdr = {"X-MS-CLIENT-PRINCIPAL": _principal(("name", "Kartik Arora"), ("email", "KARORA@wonder.com"))}
    r = c.get("/api/me", headers=hdr)
    assert r.status_code == 200
    assert r.json()["roles"] == ["admin"]
    assert r.json()["isAdmin"] is True
    assert c.post("/api/run", json={}, headers=hdr).status_code == 200


def test_async_run_and_scheduled_run_non_blocking_with_concurrency_guard(monkeypatch):
    from wonder.api import routes
    _reset_run_state()
    monkeypatch.setattr(settings, "app_env", "dev")
    monkeypatch.setattr(settings, "auth_mode", "easyauth")
    monkeypatch.setattr(settings, "run_trigger_secret", "s3cret")

    gate = threading.Event()
    calls = []

    def fake_run(body, db):
        calls.append(body.run_date if body else None)
        gate.wait(timeout=2.0)
        return {"ran": "2026-12-23", "scanned": 100, "seen": 2, "new": 1, "autoClosed": 0}

    monkeypatch.setattr(routes, "_run", fake_run)
    monkeypatch.setattr(routes, "latest_run_date", lambda db: "2026-12-23")

    c = _client()

    # /scheduled/run still enforces X-Run-Secret
    monkeypatch.setattr(settings, "run_trigger_secret", None)
    assert c.post("/api/scheduled/run", headers={"X-Run-Secret": "anything"}).status_code == 403

    monkeypatch.setattr(settings, "run_trigger_secret", "s3cret")
    assert c.post("/api/scheduled/run").status_code == 401
    assert c.post("/api/scheduled/run", headers={"X-Run-Secret": "wrong"}).status_code == 401

    ok = {"X-Run-Secret": "s3cret"}
    r1 = c.post("/api/scheduled/run", headers=ok, json={"run_date": "2026-12-23"})
    assert r1.status_code == 202
    assert r1.json()["status"] == "accepted"
    run_id = r1.json()["runId"]

    # Concurrent second call returns 202 with status="running" and same runId (no duplicate run)
    admin_hdr = {"X-MS-CLIENT-PRINCIPAL": _principal(
        ("name", "Admin"), ("email", "a@wonder.com"), ("groups", "wonder-inventory-admin")
    )}
    r2 = c.post("/api/run", headers=admin_hdr, json={})
    assert r2.status_code == 202
    assert r2.json()["status"] == "running"
    assert r2.json()["runId"] == run_id

    info_during = c.get("/api/scheduled/runinfo", headers=ok).json()
    assert info_during["running"] is True
    assert info_during["runDate"] == "2026-12-23"

    # Let background thread finish and verify state updates
    gate.set()
    for _ in range(40):
        info_after = c.get("/api/runinfo").json()
        if not info_after["running"]:
            break
        time.sleep(0.05)

    assert info_after["running"] is False
    assert info_after["lastError"] is None
    assert info_after["lastResult"]["ran"] == "2026-12-23"
    assert len(calls) == 1


def _easyauth(monkeypatch, viewer_emails="", admin_emails=""):
    monkeypatch.setattr(settings, "app_env", "dev")
    monkeypatch.setattr(settings, "auth_mode", "easyauth")
    monkeypatch.setattr(settings, "viewer_emails", viewer_emails)
    monkeypatch.setattr(settings, "admin_emails", admin_emails)
    monkeypatch.setattr(settings, "okta_admin_group", "wonder-inventory-admin")
    monkeypatch.setattr(settings, "okta_viewer_group", "wonder-inventory-viewer")


def _hdr(email, *groups):
    claims = [("name", email), ("email", email)]
    claims.extend(("groups", g) for g in groups)
    return {"X-MS-CLIENT-PRINCIPAL": _principal(*claims)}


def test_viewer_emails_overrides_okta_admin_group(monkeypatch):
    _easyauth(monkeypatch, viewer_emails="pat@wonder.com")
    c = _client()
    hdr = _hdr("PAT@wonder.com", "Everyone", "wonder-inventory-admin")
    me = c.get("/api/me", headers=hdr)
    assert me.status_code == 200
    body = me.json()
    assert body["roles"] == ["viewer"]
    assert body["isAdmin"] is False
    assert "wonder-inventory-admin" not in [g.lower() for g in body["groups"]]
    assert c.post("/api/run", json={}, headers=hdr).status_code == 403
    assert c.put("/api/thresholds", json={"bands": []}, headers=hdr).status_code == 403
    assert c.get("/api/bootstrap", headers=hdr).status_code == 200


def test_viewer_emails_overrides_admin_emails(monkeypatch):
    _easyauth(
        monkeypatch,
        viewer_emails="  Pat@Wonder.com , ",
        admin_emails="pat@wonder.com, mike@wonder.com",
    )
    c = _client()
    hdr = _hdr("pat@wonder.com")
    me = c.get("/api/me", headers=hdr)
    assert me.status_code == 200
    assert me.json()["roles"] == ["viewer"]
    assert me.json()["isAdmin"] is False
    assert c.post("/api/sync", headers=hdr).status_code == 403


def test_admin_emails_grants_admin_without_okta_groups(monkeypatch):
    _easyauth(monkeypatch, admin_emails="  Mike@Wonder.com , karora@wonder.com ")
    c = _client()
    hdr = _hdr("KARORA@wonder.com")
    me = c.get("/api/me", headers=hdr)
    assert me.status_code == 200
    assert me.json()["roles"] == ["admin"]
    assert me.json()["isAdmin"] is True


def test_viewer_emails_grants_viewer_without_okta_groups(monkeypatch):
    _easyauth(monkeypatch, viewer_emails="viewer@wonder.com")
    c = _client()
    hdr = _hdr("Viewer@Wonder.com")
    me = c.get("/api/me", headers=hdr)
    assert me.status_code == 200
    assert me.json()["roles"] == ["viewer"]
    assert me.json()["isAdmin"] is False
    assert c.post("/api/run", json={}, headers=hdr).status_code == 403
    assert c.get("/api/bootstrap", headers=hdr).status_code == 200


def test_okta_admin_only_and_okta_viewer_only(monkeypatch):
    _easyauth(monkeypatch)
    c = _client()
    admin = c.get("/api/me", headers=_hdr("admin@wonder.com", "Wonder-Inventory-Admin"))
    assert admin.status_code == 200
    assert admin.json()["roles"] == ["admin"]
    assert admin.json()["isAdmin"] is True

    viewer = c.get("/api/me", headers=_hdr("viewer@wonder.com", "Wonder-Inventory-Viewer"))
    assert viewer.status_code == 200
    assert viewer.json()["roles"] == ["viewer"]
    assert viewer.json()["isAdmin"] is False
    assert c.post("/api/run", json={}, headers=_hdr("viewer@wonder.com", "wonder-inventory-viewer")).status_code == 403


def test_neither_email_list_nor_okta_group_is_denied(monkeypatch):
    _easyauth(monkeypatch, viewer_emails="", admin_emails=" , ")
    c = _client()
    hdr = _hdr("nobody@wonder.com", "Everyone")
    me = c.get("/api/me", headers=hdr)
    assert me.status_code == 403
    assert me.json()["detail"] == "Access denied"
    # Routes that do not depend on current_user are denied too.
    assert c.get("/api/bootstrap", headers=hdr).status_code == 403
    assert c.get("/api/runinfo", headers=hdr).status_code == 403
    assert c.post("/api/exceptions/1/subassign", json={}, headers=hdr).status_code == 403
    assert c.post("/api/run", json={}, headers=hdr).status_code == 403
    # Health and the secret-protected scheduler paths stay outside this role check.
    assert c.get("/api/health", headers=hdr).status_code == 200


def test_email_lists_ignore_case_whitespace_and_empty_entries(monkeypatch):
    _easyauth(monkeypatch, viewer_emails=" ,  VIEWER@Wonder.com ,, ", admin_emails=" ,, ")
    u = user_from_headers(_hdr("  viewer@wonder.com  ")["X-MS-CLIENT-PRINCIPAL"], None)
    assert u is not None
    assert u.roles == ["viewer"]

    _easyauth(monkeypatch, viewer_emails="", admin_emails="  ADMIN@Wonder.com , ")
    u = user_from_headers(_hdr("admin@wonder.com")["X-MS-CLIENT-PRINCIPAL"], None)
    assert u is not None
    assert u.roles == ["admin"]

    assert settings.parsed_viewer_emails() == set()
    monkeypatch.setattr(settings, "viewer_emails", " , , ")
    assert settings.parsed_viewer_emails() == set()

