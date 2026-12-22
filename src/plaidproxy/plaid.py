"""Minimal Plaid client over httpx (no SDK) + webhook verification.

Env: PLAID_CLIENT_ID, PLAID_SECRET, PLAID_ENV=sandbox|production, PLAID_WEBHOOK_URL (optional).
"""
import base64
import hashlib
import json
import logging
import os
import time

import httpx
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, utils

HOSTS = {"sandbox": "https://sandbox.plaid.com", "production": "https://production.plaid.com"}


log = logging.getLogger("plaidproxy")

# Calls that make Plaid sign in at the bank right away (or let a person do it in Link). On a bank that signs in with a password,
# each failed one counts toward the bank's lockout, so every one of them is logged.
REACHES_BANK = {"/transactions/refresh": "fresh data from the bank", "/investments/refresh": "fresh holdings from the bank",
                "/link/token/create": "Plaid Link opened", "/item/public_token/exchange": "Plaid Link finished"}


class PlaidError(Exception):
    """A refused Plaid call. str() starts with the error code (callers check it), then Plaid's message and request id, which Plaid support asks for."""

    def __init__(self, message: str = "", code: str = "", type: str = "", display: str = "", request_id: str = "", path: str = "", status: int = 0):
        super().__init__(message)
        self.code, self.type, self.display, self.request_id, self.path, self.status = code, type, display, request_id, path, status


class PlaidLimit(PlaidError):
    """Our own guard said no (daily call cap, monthly budget). Not a problem with the bank."""


def _b64d(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


class Plaid:
    def __init__(self, transport: httpx.BaseTransport | None = None, usage=None):
        self.usage = usage   # object with before(path) -> may raise PlaidError, and record(path)
        self.client_id = os.environ.get("PLAID_CLIENT_ID", "")
        self.secret = os.environ.get("PLAID_SECRET", "")
        self.header_auth = os.environ.get("PLAID_AUTH") == "header"       # send credentials as PLAID-CLIENT-ID / PLAID-SECRET headers instead of in the body
        self.base = os.environ.get("PLAID_BASE_URL") or HOSTS.get(os.environ.get("PLAID_ENV", "sandbox"), HOSTS["sandbox"])   # PLAID_BASE_URL: test servers only
        self.webhook_url = os.environ.get("PLAID_WEBHOOK_URL", "")
        self.version = os.environ.get("PLAID_VERSION", "2020-09-14")        # pinned, so a change of the default version in the Plaid dashboard cannot change what this app receives
        self.redirect_uri = os.environ.get("PLAID_REDIRECT_URI", "")      # needed for banks that sign you in on their own site (OAuth); must be HTTPS and registered in the Plaid dashboard
        self.http = httpx.Client(timeout=30, transport=transport)
        self._keys: dict[str, dict] = {}
        self._key_fetches: list[float] = []      # when we last asked Plaid for a key we didn't have (forged kids must not use up the daily call cap)
        self._seen: dict[str, float] = {}        # signatures already accepted, so a copied webhook can't be replayed

    def configure(self, client_id: str, secret: str, env: str) -> None:
        """Use keys entered in the app instead of (or over) the environment. PLAID_BASE_URL, for test servers, still wins for the address."""
        self.client_id, self.secret = client_id or "", secret or ""
        if not os.environ.get("PLAID_BASE_URL"):
            self.base = HOSTS.get(env or "sandbox", HOSTS["sandbox"])

    @property
    def configured(self) -> bool:
        return bool(self.client_id and self.secret)

    def post(self, path: str, body: dict) -> dict:
        if not self.configured:
            raise PlaidError("Plaid not configured (PLAID_CLIENT_ID / PLAID_SECRET)")
        if self.usage:
            self.usage.before(path)
            self.usage.record(path)
        if self.header_auth:
            r = self.http.post(self.base + path, json=body, headers={"PLAID-CLIENT-ID": self.client_id, "PLAID-SECRET": self.secret, "Plaid-Version": self.version})
        else:
            r = self.http.post(self.base + path, json={"client_id": self.client_id, "secret": self.secret, **body}, headers={"Plaid-Version": self.version})
        if path in REACHES_BANK:
            log.info("plaid %s: %s", path, REACHES_BANK[path])
        if r.status_code >= 400:
            try:
                e = r.json()
            except ValueError:
                log.warning("plaid %s failed: HTTP %s, no error body", path, r.status_code)
                raise PlaidError(f"HTTP {r.status_code}", status=r.status_code, path=path)
            code, typ, rid = str(e.get("error_code") or ""), str(e.get("error_type") or ""), str(e.get("request_id") or "")
            disp = str(e.get("display_message") or "")
            log.warning("plaid %s failed: HTTP %s %s %s: %s%s (request %s)", path, r.status_code, typ, code, e.get("error_message"),
                        f" / bank says: {disp}" if disp else "", rid or "none")
            raise PlaidError(f"{code}: {e.get('error_message')}" + (f" ({disp})" if disp else "") + (f" [request {rid}]" if rid else ""),
                             code=code, type=typ, display=disp, request_id=rid, path=path, status=r.status_code)
        return r.json()

    def link_token(self, user_id: str, update_item_token: str | None = None, add_accounts: bool = False) -> str:
        body = {"user": {"client_user_id": user_id}, "client_name": "plaid-firefly-connector", "country_codes": ["US"], "language": "en"}
        if update_item_token:           # relink mode (e.g. Discover -> Capital One migration)
            body["access_token"] = update_item_token
            if add_accounts:            # show the account list again, so an account opened since can be ticked (a new teen checking account)
                body["update"] = {"account_selection_enabled": True}
        else:
            body["products"] = ["transactions"]
            body["optional_products"] = ["investments"]          # holdings for brokerage/IRA accounts; liabilities is never used, so it is not asked for (less for a bank to approve or re-check)
        if self.webhook_url:
            body["webhook"] = self.webhook_url
        if self.redirect_uri:
            body["redirect_uri"] = self.redirect_uri
        return self.post("/link/token/create", body)["link_token"]

    def exchange(self, public_token: str) -> dict:
        return self.post("/item/public_token/exchange", {"public_token": public_token})

    def accounts(self, access_token: str) -> dict:
        return self.post("/accounts/get", {"access_token": access_token})

    def item(self, access_token: str) -> dict:
        return self.post("/item/get", {"access_token": access_token})

    def institution_status(self, institution_id: str) -> dict:
        """Plaid's own live health for a bank: per-product status (HEALTHY/DEGRADED/DOWN) and any open incident, e.g. a bank-side
        outage like Huntington's November 2026 re-auth issue. Free: not a billed call."""
        return self.post("/institutions/get_by_id", {"institution_id": institution_id, "country_codes": ["US"], "options": {"include_status": True}})["institution"]

    def sync(self, access_token: str, cursor: str | None):
        body = {"access_token": access_token, "count": 500}
        if cursor:
            body["cursor"] = cursor
        return self.post("/transactions/sync", body)

    def refresh(self, access_token: str) -> dict:
        """Ask Plaid to go check the institution for new data now, instead of waiting for its own background refresh
        (which can run as little as 1-4x/day, or stall on an institution for days). Async: this call only acknowledges
        the request: sync() picks up whatever it finds on this or a later round."""
        return self.post("/transactions/refresh", {"access_token": access_token})

    def recurring(self, access_token: str, account_ids: list[str]) -> dict:
        return self.post("/transactions/recurring/get", {"access_token": access_token, "account_ids": account_ids})

    def holdings(self, access_token: str) -> dict:
        return self.post("/investments/holdings/get", {"access_token": access_token})

    # ---- webhook verification (https://plaid.com/docs/api/webhooks/webhook-verification/) ----
    KEY_FETCHES_PER_HOUR = 10

    def verify_webhook(self, body: bytes, token: str | None, now: float | None = None) -> bool:
        """True only if the JWT is ES256, from Plaid's key, fresh (within 5 min either way) and matches the body hash.
        The cheap checks come first, so a forged token never makes us call Plaid more than a few times an hour."""
        try:
            t = now or time.time()
            h_b64, p_b64, s_b64 = (token or "").split(".")
            header, payload = json.loads(_b64d(h_b64)), json.loads(_b64d(p_b64))
            if header.get("alg") != "ES256" or not header.get("kid") or len(str(header["kid"])) > 100:
                return False
            if abs(t - float(payload.get("iat", 0))) > 300:
                return False
            if payload.get("request_body_sha256") != hashlib.sha256(body).hexdigest():
                return False
            kid = str(header["kid"])
            jwk = self._keys.get(kid)
            if jwk is None:
                self._key_fetches = [x for x in self._key_fetches if t - x < 3600]
                if len(self._key_fetches) >= self.KEY_FETCHES_PER_HOUR:
                    log.warning("plaid webhook refused: too many unknown signing keys this hour")
                    return False
                self._key_fetches.append(t)
                jwk = self.post("/webhook_verification_key/get", {"key_id": kid})["key"]
                if len(self._keys) >= 20:
                    self._keys.clear()
                self._keys[kid] = jwk
            if jwk.get("expired_at"):
                return False
            pub = ec.EllipticCurvePublicNumbers(
                int.from_bytes(_b64d(jwk["x"]), "big"), int.from_bytes(_b64d(jwk["y"]), "big"), ec.SECP256R1()).public_key()
            sig = _b64d(s_b64)
            der = utils.encode_dss_signature(int.from_bytes(sig[:32], "big"), int.from_bytes(sig[32:], "big"))
            pub.verify(der, f"{h_b64}.{p_b64}".encode(), ec.ECDSA(hashes.SHA256()))
            return True
        except Exception:
            return False

    def first_time(self, token: str | None, now: float | None = None) -> bool:
        """False if this exact signed webhook was already accepted in the last 10 minutes (a replay)."""
        t = now or time.time()
        sig = (token or "").rsplit(".", 1)[-1]
        self._seen = {k: v for k, v in self._seen.items() if t - v < 600}
        if sig in self._seen:
            return False
        self._seen[sig] = t
        return True
