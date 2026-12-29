"""Who is using the console, and what role they hold.

Sign-in is App Service built-in authentication (Easy Auth) in front of the app, pointed at Okta. Easy
Auth handles the login and passes the signed-in user to the app in request headers:

- X-MS-CLIENT-PRINCIPAL-NAME  the user's name (whichever claim Easy Auth treats as the name)
- X-MS-CLIENT-PRINCIPAL       base64 JSON: {"auth_typ": ..., "claims": [{"typ": ..., "val": ...}], ...}

Role resolution when settings.auth_mode == "easyauth", first match wins:
1. "viewer" if the user's email is listed in settings.viewer_emails. This overrides the Okta
   admin group and ADMIN_EMAILS, so the user is viewer-only in the UI and on admin endpoints.
2. "admin"  if the user's email is listed in settings.admin_emails (even with no Okta groups).
3. Okta group claims: settings.okta_admin_group -> "admin", settings.okta_viewer_group -> "viewer".
   If both groups are present, admin wins.
4. Otherwise denied: signed in, but in none of the lists or groups (403 on the console API).

Email lists and group names are compared case-insensitively after trimming whitespace.

With settings.auth_mode == "none" (local dev only; blocked outside local APP_ENV) every request acts
as settings.dev_user_name with the "admin" role so local development works seamlessly.
"""
import base64
import hmac
import json
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from fastapi import Depends, Header, HTTPException, Request
from fastapi.responses import JSONResponse

from ..config import settings

# Claim names Okta's ID token uses, plus the long URI forms some providers map them to.
_NAME_CLAIMS = ("name", "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/name")
_EMAIL_CLAIMS = ("email", "preferred_username",
                 "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/emailaddress")
_GIVEN_CLAIMS = ("given_name", "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/givenname")
_FAMILY_CLAIMS = ("family_name", "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/surname")
_GROUP_CLAIMS = (
    "groups",
    "group",
    "roles",
    "http://schemas.microsoft.com/ws/2008/06/identity/claims/role",
    "http://schemas.xmlsoap.org/claims/Group",
)


@dataclass
class CurrentUser:
    name: str
    email: Optional[str]
    auth_mode: str
    roles: List[str] = field(default_factory=lambda: ["viewer"])
    groups: List[str] = field(default_factory=list)

    @property
    def is_admin(self) -> bool:
        return "admin" in self.roles

    @property
    def actor(self) -> str:
        return self.email or self.name

    def to_json(self) -> dict:
        return {
            "name": self.name,
            "email": self.email,
            "authMode": self.auth_mode,
            "roles": list(self.roles),
            "groups": list(self.groups),
            "isAdmin": self.is_admin,
        }


def _claims(header: Optional[str]) -> Dict[str, List[str]]:
    """Decode X-MS-CLIENT-PRINCIPAL into {claim type: [all non-empty values]}. Bad input gives {}."""
    if not header:
        return {}
    try:
        raw = base64.b64decode(header + "=" * (-len(header) % 4))
        items: List[dict] = json.loads(raw).get("claims") or []
    except Exception:
        return {}
    out: Dict[str, List[str]] = {}
    for c in items:
        typ, val = c.get("typ"), c.get("val")
        if not typ or val is None:
            continue
        vals = val if isinstance(val, list) else [val]
        bucket = out.setdefault(typ, [])
        for v in vals:
            s = str(v).strip()
            if s and s not in bucket:
                bucket.append(s)
    return out


def _first(claims: Dict[str, List[str]], keys) -> Optional[str]:
    for k in keys:
        vals = claims.get(k)
        if vals:
            return vals[0]
    return None


def _all(claims: Dict[str, List[str]], keys) -> List[str]:
    seen = set()
    out: List[str] = []
    for k in keys:
        for v in claims.get(k, ()):
            if v not in seen:
                seen.add(v)
                out.append(v)
    return out


def _resolve_roles(groups: List[str], email: Optional[str]) -> List[str]:
    """Return ["viewer"], ["admin"], or [] when the signed-in user is denied."""
    groups_lower = {g.strip().lower() for g in groups if g.strip()}
    admin_group = (settings.okta_admin_group or "").strip().lower()
    viewer_group = (settings.okta_viewer_group or "").strip().lower()
    email_lower = (email or "").strip().lower()

    if email_lower and email_lower in settings.parsed_viewer_emails():
        return ["viewer"]
    if email_lower and email_lower in settings.parsed_admin_emails():
        return ["admin"]
    if admin_group and admin_group in groups_lower:
        return ["admin"]
    if viewer_group and viewer_group in groups_lower:
        return ["viewer"]
    return []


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
    resolved_email = email or (principal_name if principal_name and "@" in principal_name else None)
    groups = _all(claims, _GROUP_CLAIMS)
    roles = _resolve_roles(groups, resolved_email)
    email_lower = (resolved_email or "").strip().lower()
    # A VIEWER_EMAILS override must not leave the Okta admin group on the payload the UI reads.
    if roles == ["viewer"] and email_lower and email_lower in settings.parsed_viewer_emails():
        admin_group = (settings.okta_admin_group or "").strip().lower()
        if admin_group:
            groups = [g for g in groups if g.strip().lower() != admin_group]
    return CurrentUser(
        name=name,
        email=resolved_email,
        auth_mode="easyauth",
        roles=roles,
        groups=groups,
    )


def current_user(request: Request) -> CurrentUser:
    """FastAPI dependency: the signed-in user. 401 if Easy Auth is expected but sent no user."""
    if (settings.auth_mode or "").strip().lower() != "easyauth":
        settings.validate_runtime_security()
        return CurrentUser(
            name=settings.dev_user_name,
            email=settings.dev_user_email,
            auth_mode="none",
            roles=["admin"],
            groups=[],
        )
    user = user_from_headers(request.headers.get("x-ms-client-principal"),
                             request.headers.get("x-ms-client-principal-name"))
    if user is None:
        raise HTTPException(401, "Not signed in")
    if not user.roles:
        raise HTTPException(403, "Access denied")
    return user


def require_admin(user: CurrentUser = Depends(current_user)) -> CurrentUser:
    """FastAPI dependency: require the admin role (403 for viewers, 401 if unauthenticated)."""
    if not user.is_admin:
        raise HTTPException(403, "Admin role required")
    return user


def require_viewer(user: CurrentUser = Depends(current_user)) -> CurrentUser:
    """FastAPI dependency: require viewer or admin. Denied users never reach here (403)."""
    if "viewer" not in user.roles and "admin" not in user.roles:
        raise HTTPException(403, "Access denied")
    return user


# Console API paths that must stay reachable without an Okta user role.
# /api/health is the probe. The scheduled paths are excluded from Easy Auth and use X-Run-Secret.
_ROLE_EXEMPT_PATHS = {"/api/health", "/api/scheduled/run", "/api/scheduled/runinfo"}


def enforce_console_access(request: Request):
    """Deny signed-in users who resolve to no role, including routes that do not depend on current_user.

    Returns a JSON response to send, or None to continue. Local AUTH_MODE=none is unchanged.
    """
    if request.method == "OPTIONS":
        return None
    path = request.url.path.rstrip("/") or "/"
    if not path.startswith("/api") or path in _ROLE_EXEMPT_PATHS:
        return None
    if (settings.auth_mode or "").strip().lower() != "easyauth":
        return None
    user = user_from_headers(
        request.headers.get("x-ms-client-principal"),
        request.headers.get("x-ms-client-principal-name"),
    )
    # No principal: leave the request alone. Easy Auth is what requires sign-in, and routes that
    # need a user still 401 in current_user. Only a signed-in user with no role is denied here.
    if user is None:
        return None
    if not user.roles:
        return JSONResponse({"detail": "Access denied"}, status_code=403)
    return None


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
