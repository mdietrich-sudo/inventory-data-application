"""Who is using the console.

Sign-in is App Service built-in authentication (Easy Auth) in front of the app, pointed at Okta. Easy
Auth handles the login and passes the signed-in user to the app in request headers:

- X-MS-CLIENT-PRINCIPAL-NAME  the user's name (whichever claim Easy Auth treats as the name)
- X-MS-CLIENT-PRINCIPAL       base64 JSON: {"auth_typ": ..., "claims": [{"typ": ..., "val": ...}], ...}

With settings.auth_mode == "none" (local dev, or before Easy Auth is enabled) every request acts as
settings.dev_user_name.
"""
import base64
import hmac
import json
from dataclasses import dataclass
from typing import Dict, List, Optional

from fastapi import Header, HTTPException, Request

from ..config import settings

# Claim names Okta's ID token uses, plus the long URI forms some providers map them to.
_NAME_CLAIMS = ("name", "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/name")
_EMAIL_CLAIMS = ("email", "preferred_username",
                 "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/emailaddress")
_GIVEN_CLAIMS = ("given_name", "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/givenname")
_FAMILY_CLAIMS = ("family_name", "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/surname")


@dataclass
class CurrentUser:
    name: str
    email: Optional[str]
    auth_mode: str

    def to_json(self) -> dict:
        return {"name": self.name, "email": self.email, "authMode": self.auth_mode}


def _claims(header: Optional[str]) -> Dict[str, str]:
    """Decode X-MS-CLIENT-PRINCIPAL into {claim type: first value}. Bad input gives {}."""
    if not header:
        return {}
    try:
        raw = base64.b64decode(header + "=" * (-len(header) % 4))
        items: List[dict] = json.loads(raw).get("claims") or []
    except Exception:
        return {}
    out: Dict[str, str] = {}
    for c in items:
        typ, val = c.get("typ"), c.get("val")
        if typ and val and typ not in out:
            out[typ] = val
    return out


def _first(claims: Dict[str, str], keys) -> Optional[str]:
    for k in keys:
        if claims.get(k):
            return claims[k]
    return None


def user_from_headers(principal: Optional[str], principal_name: Optional[str]) -> Optional[CurrentUser]:
    claims = _claims(principal)
    email = _first(claims, _EMAIL_CLAIMS)
    name = _first(claims, _NAME_CLAIMS)
    if not name:
        given, family = _first(claims, _GIVEN_CLAIMS), _first(claims, _FAMILY_CLAIMS)
        name = " ".join(p for p in (given, family) if p) or None
    name = name or principal_name or email
    if not name:
        return None
    return CurrentUser(name=name, email=email or (principal_name if principal_name and "@" in principal_name else None),
                       auth_mode="easyauth")


def current_user(request: Request) -> CurrentUser:
    """FastAPI dependency: the signed-in user. 401 if Easy Auth is expected but sent no user."""
    if settings.auth_mode != "easyauth":
        return CurrentUser(name=settings.dev_user_name, email=settings.dev_user_email, auth_mode="none")
    user = user_from_headers(request.headers.get("x-ms-client-principal"),
                             request.headers.get("x-ms-client-principal-name"))
    if user is None:
        raise HTTPException(401, "Not signed in")
    return user


def require_run_trigger_secret(x_run_secret: Optional[str] = Header(None)) -> None:
    """FastAPI dependency for the nightly trigger's endpoints, which sit outside Easy Auth.

    Unconfigured is 403, not 503: the Function treats 502/503/504 as "the front end cut the
    request off, the run is still going" and would poll instead of failing loudly.
    """
    expected = settings.run_trigger_secret
    if not expected:
        raise HTTPException(403, "Scheduled trigger is not configured (RUN_TRIGGER_SECRET is unset)")
    if not x_run_secret or not hmac.compare_digest(x_run_secret.encode(), expected.encode()):
        raise HTTPException(401, "Bad or missing X-Run-Secret")
