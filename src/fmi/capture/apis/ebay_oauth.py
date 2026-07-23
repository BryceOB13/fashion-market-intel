"""eBay application OAuth token minting (client credentials grant).

The Browse API needs an application access token, and eBay application
tokens expire in about two hours. A token pasted into the environment by
hand therefore cannot power a daily pipeline: it is stale before the next
scheduled run. This module mints tokens on demand from the App ID
(client id) and Cert ID (client secret) and caches them in memory until
shortly before expiry, so an unattended daily harvest keeps working
without a human refreshing anything.

Credentials come from the environment only and are never logged, never
written to the repository and never included in an error message:
- EBAY_APP_ID    the App ID / Client ID
- EBAY_CERT_ID   the Cert ID / Client Secret
- EBAY_OAUTH_TOKEN  optional pre-minted token, used as-is when set

Source Overview sheet, eBay row: official API is the system of record and
the sanctioned ingestion route, so this is the preferred access path for
eBay rather than page rendering.
"""

from __future__ import annotations

import base64
import os
import threading
import time
from dataclasses import dataclass

from fmi.capture.apis import ApiError, MissingCredentialsError

__all__ = [
    "DEFAULT_SCOPE",
    "OAUTH_TOKEN_URL",
    "EbayTokenProvider",
    "MintedToken",
]

OAUTH_TOKEN_URL = "https://api.ebay.com/identity/v1/oauth2/token"
SANDBOX_TOKEN_URL = "https://api.sandbox.ebay.com/identity/v1/oauth2/token"

# The public data scope that the Browse API accepts for application tokens.
DEFAULT_SCOPE = "https://api.ebay.com/oauth/api_scope"

# Refresh this many seconds before the reported expiry, so a long harvest
# never starts a call with a token that dies mid-flight.
EXPIRY_SAFETY_MARGIN_SECONDS = 300


@dataclass(frozen=True)
class MintedToken:
    """One application access token and the moment it stops being usable."""

    access_token: str
    expires_at: float

    def is_fresh(self, now: float | None = None, margin: float = EXPIRY_SAFETY_MARGIN_SECONDS) -> bool:
        current = time.time() if now is None else now
        return current < (self.expires_at - margin)


class EbayTokenProvider:
    """Mints and caches eBay application tokens from App ID and Cert ID.

    A pre-minted EBAY_OAUTH_TOKEN, when present, is returned verbatim and
    never refreshed, because the caller supplied it deliberately. Without
    one, the client credentials grant runs against App ID plus Cert ID.
    """

    def __init__(
        self,
        app_id: str | None = None,
        cert_id: str | None = None,
        static_token: str | None = None,
        scope: str = DEFAULT_SCOPE,
        token_url: str = OAUTH_TOKEN_URL,
        transport: object | None = None,
        timeout: float = 30.0,
    ) -> None:
        self._app_id = app_id if app_id is not None else os.environ.get("EBAY_APP_ID")
        self._cert_id = cert_id if cert_id is not None else os.environ.get("EBAY_CERT_ID")
        self._static_token = (
            static_token if static_token is not None else os.environ.get("EBAY_OAUTH_TOKEN")
        )
        self._scope = scope
        self._token_url = token_url
        self._transport = transport
        self._timeout = timeout
        self._cached: MintedToken | None = None
        self._lock = threading.Lock()

    @property
    def can_mint(self) -> bool:
        """True when both halves of the client credential are present."""
        return bool(self._app_id and self._cert_id)

    def basic_auth_header(self) -> str:
        """Base64 client-id:client-secret for the grant request."""
        if not self.can_mint:
            raise MissingCredentialsError(
                "EBAY_APP_ID and EBAY_CERT_ID are both required to mint an "
                "application token; set them in the environment."
            )
        raw = f"{self._app_id}:{self._cert_id}".encode()
        return "Basic " + base64.b64encode(raw).decode("ascii")

    def token(self, now: float | None = None) -> str:
        """Return a usable application access token.

        Order: an explicitly supplied static token, then a cached minted
        token that is still fresh, then a newly minted one. Raises
        MissingCredentialsError naming the missing variables when nothing
        can produce a token.
        """
        if self._static_token:
            return self._static_token
        with self._lock:
            if self._cached is not None and self._cached.is_fresh(now):
                return self._cached.access_token
            if not self.can_mint:
                missing = []
                if not self._app_id:
                    missing.append("EBAY_APP_ID")
                if not self._cert_id:
                    missing.append("EBAY_CERT_ID")
                raise MissingCredentialsError(
                    "eBay Browse API needs an application OAuth token. Set "
                    "EBAY_OAUTH_TOKEN directly, or set "
                    + " and ".join(missing)
                    + " so a token can be minted (client credentials grant)."
                )
            self._cached = self._mint(now)
            return self._cached.access_token

    def _mint(self, now: float | None = None) -> MintedToken:
        """Run the client credentials grant. Secrets never enter an error."""
        import httpx

        started = time.time() if now is None else now
        client_kwargs: dict[str, object] = {"timeout": self._timeout}
        if self._transport is not None:
            client_kwargs["transport"] = self._transport
        with httpx.Client(**client_kwargs) as http:  # type: ignore[arg-type]
            response = http.post(
                self._token_url,
                headers={
                    "Authorization": self.basic_auth_header(),
                    "Content-Type": "application/x-www-form-urlencoded",
                },
                data={"grant_type": "client_credentials", "scope": self._scope},
            )
        if response.status_code != 200:
            # Report status and eBay's own error body, never the credential.
            detail = ""
            try:
                payload = response.json()
                detail = str(payload.get("error_description") or payload.get("error") or "")
            except ValueError:
                detail = response.text[:200]
            raise ApiError(
                f"eBay token request failed with HTTP {response.status_code}"
                + (f": {detail}" if detail else "")
                + ". Check that the App ID and Cert ID are from the same "
                "Production keyset and that the keyset is enabled."
            )
        payload = response.json()
        access_token = payload.get("access_token")
        if not access_token:
            raise ApiError("eBay token response contained no access_token.")
        expires_in = payload.get("expires_in")
        lifetime = float(expires_in) if isinstance(expires_in, (int, float)) else 7200.0
        return MintedToken(access_token=str(access_token), expires_at=started + lifetime)
