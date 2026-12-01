"""Lidl Plus: digital receipts through the (unofficial, undocumented) API of the mobile app.

Flow:
  1. `authorize_url()`   the user opens it and signs in at Lidl (password + SMS/e-mail code)
  2. Lidl redirects to `com.lidlplus.app://callback?code=…` – the user pastes that address back
  3. `exchange(code, …)` -> access token and refresh token
  4. `tickets(page)` / `ticket(id)` use that access token and renew it with `refresh()` only once it has expired
     (renewing a token that was just issued is answered with `invalid_grant`)
  5. the refresh token is replaced on every renewal: store the new one (`on_tokens`)

Lidl may change this at any time. Without dependency on FastAPI/Paperless so that it can be tested in isolation
(an `httpx` transport can be injected).
"""
from __future__ import annotations

import base64
import hashlib
import secrets
import time
from typing import Any, Callable, Optional
from urllib.parse import parse_qs, urlencode, urlparse

import httpx

AUTH_URL = "https://accounts.lidl.com"
TICKETS_URL = "https://tickets.lidlplus.com/api"
CLIENT_ID = "LidlPlusNativeClient"
CLIENT_SECRET = "secret"                       # public constant of the app (the flow is protected by PKCE)
REDIRECT_URI = "com.lidlplus.app://callback"
SCOPE = "openid profile offline_access lpprofile lpapis"
APP_VERSION = "17.9.3"                         # the ticket service rejects implausible versions
EXPIRY_MARGIN = 60                             # renew this many seconds before the access token expires


class LidlError(Exception):
    def __init__(self, message: str, status: int = 0):
        super().__init__(message)
        self.status = status


class LoginRequired(LidlError):
    """The tokens are no longer accepted: the user has to sign in again."""


class RateLimited(LidlError):
    """Too many requests: try again later."""


def new_pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    return verifier, challenge


def authorize_url(country: str, language: str, challenge: str, state: str) -> str:
    q = {"client_id": CLIENT_ID, "response_type": "code", "scope": SCOPE, "redirect_uri": REDIRECT_URI, "state": state,
         "code_challenge": challenge, "code_challenge_method": "S256", "Country": country.upper(),
         "language": f"{language.lower()}-{country.upper()}"}
    return f"{AUTH_URL}/connect/authorize?{urlencode(q)}"


def parse_callback(pasted: str) -> tuple[str, str]:
    """(code, state) from the pasted redirect address; DevTools may wrap it in other text."""
    s = (pasted or "").strip().strip("'\"")
    at = s.find(REDIRECT_URI)
    if at >= 0:
        s = s[at:].split()[0].rstrip("'\".,)")
    q = parse_qs(urlparse(s).query)
    return (q.get("code") or [""])[0], (q.get("state") or [""])[0]


class LidlPlus:
    def __init__(self, country: str = "BE", language: str = "fr", transport: Optional[httpx.AsyncBaseTransport] = None,
                 tokens: Optional[dict] = None, on_tokens: Optional[Callable[[dict], None]] = None):
        """`tokens`: access_token, refresh_token, access_expires (epoch seconds); `on_tokens` receives every new set."""
        self.country, self.language, self.transport = country.upper(), language.lower(), transport
        self.tokens, self.on_tokens = dict(tokens or {}), on_tokens

    async def _req(self, step: str, method: str, url: str, **kw) -> Any:
        try:
            async with httpx.AsyncClient(transport=self.transport, timeout=30) as c:
                r = await c.request(method, url, **kw)
        except httpx.HTTPError as e:
            raise LidlError(f"{step}: not reachable ({type(e).__name__})")
        if r.status_code >= 400:
            try:
                detail = r.json()
                detail = detail.get("error_description") or detail.get("error") or detail.get("message") or ""
            except (ValueError, AttributeError):
                detail = ""
            msg = f"{step}: HTTP {r.status_code} {detail}".strip()
            if r.status_code == 401 or detail == "invalid_grant":
                raise LoginRequired(msg, r.status_code)
            if r.status_code == 429:
                raise RateLimited(msg, r.status_code)
            raise LidlError(msg, r.status_code)
        try:
            return r.json()
        except ValueError:                    # e.g. a captcha or maintenance page
            raise LidlError(f"{step}: unexpected answer (not JSON)", r.status_code)

    async def _token(self, step: str, data: dict) -> dict:
        res = await self._req(step, "POST", f"{AUTH_URL}/connect/token", data=data, auth=(CLIENT_ID, CLIENT_SECRET))
        if not res.get("access_token") or not res.get("refresh_token"):
            raise LidlError(f"{step}: the token answer is incomplete")
        self.tokens = {"access_token": res["access_token"], "refresh_token": res["refresh_token"],
                       "access_expires": time.time() + float(res.get("expires_in") or 600)}
        if self.on_tokens:
            self.on_tokens(self.tokens)
        return self.tokens

    async def exchange(self, code: str, verifier: str) -> dict:
        return await self._token("sign-in", {"grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT_URI,
                                             "code_verifier": verifier})

    async def refresh(self, refresh_token: Optional[str] = None) -> dict:
        return await self._token("token renewal", {"grant_type": "refresh_token",
                                                   "refresh_token": refresh_token or self.tokens.get("refresh_token") or ""})

    async def _api(self, path: str, **kw) -> Any:
        if not self.tokens.get("access_token") or time.time() >= (self.tokens.get("access_expires") or 0) - EXPIRY_MARGIN:
            await self.refresh()
        headers = {"Authorization": f"Bearer {self.tokens['access_token']}", "App-Version": APP_VERSION, "Operating-System": "iOs",
                   "App": "com.lidl.eci.lidl.plus", "Accept-Language": self.language}
        return await self._req("receipts", "GET", f"{TICKETS_URL}/{path}", headers=headers, **kw)

    async def tickets(self, page: int = 1) -> dict:
        """{"tickets": [{"id": …, "date": …}], "totalCount": n, "size": n} – newest first."""
        return await self._api(f"v2/{self.country}/tickets", params={"pageNumber": page, "onlyFavorite": "false"})

    async def ticket(self, ticket_id: str) -> dict:
        """One receipt; depending on the country only the newer or the older version of the service answers."""
        try:
            return await self._api(f"v3/{self.country}/tickets/{ticket_id}")
        except (LoginRequired, RateLimited):
            raise
        except LidlError as e:
            try:
                return await self._api(f"v2/{self.country}/tickets/{ticket_id}")
            except (LoginRequired, RateLimited):
                raise
            except LidlError:
                raise e
