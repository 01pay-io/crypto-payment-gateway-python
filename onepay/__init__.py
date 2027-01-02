"""01Pay API client for Python 3.8+. Standard library only.

Safe by default: HTTPS only (except localhost), no redirects, 20 s timeout,
responses capped at 1 MB, ids checked before they go into a URL, webhook
signatures compared in constant time with a 5-minute replay window.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Mapping, Optional

__all__ = ["OnePay", "OnePayError", "verify_webhook"]
__version__ = "1.0.1"

_KEY_RE = re.compile(r"^(?:01p|cg)_(live|test)_[A-Za-z0-9_-]{40}$")
_ID_RE = re.compile(r"^(?:(?:inv|chk|po|pay|wl)_[A-Za-z0-9]{6,40}|c[a-z0-9]{20,30})$")
_IDEM_RE = re.compile(r"^[\w-]{8,64}$")
_USD_RE = re.compile(r"^\d+(\.\d{1,2})?$")
_MAX = 1_048_576


class OnePayError(Exception):
    def __init__(self, message: str, status: int = 0, code: Optional[str] = None):
        super().__init__(message)
        self.status = status
        self.code = code


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        raise OnePayError("Redirects are not followed.", code)


def _id(value: str) -> str:
    if not isinstance(value, str) or not _ID_RE.match(value):
        raise OnePayError("Malformed id.")
    return urllib.parse.quote(value, safe="")


def _clean(d: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in d.items() if v is not None}


def _price(usd: Any, amount: Any, currency: Optional[str]) -> Dict[str, Any]:
    if amount is None and currency is None and usd is not None:
        return {"amount_usd": float(usd)}
    if usd is not None or amount is None or not currency:
        raise OnePayError("Send amount_usd, or price_amount with price_currency.")
    return {"price_amount": float(amount), "price_currency": str(currency).strip().upper()}


class OnePay:
    """client = OnePay("01p_live_…", base_url="https://app.01pay.io")"""

    def __init__(self, api_key: str, base_url: str, timeout: float = 20.0):
        if not isinstance(api_key, str) or not _KEY_RE.match(api_key):
            raise OnePayError("Malformed API key: expected 01p_live_… or 01p_test_….")
        u = urllib.parse.urlsplit(base_url)
        local = u.hostname in ("localhost", "127.0.0.1", "::1")
        if u.scheme != "https" and not (local and u.scheme == "http"):
            raise OnePayError("base_url must be https://")
        if u.username or u.password or u.query or u.fragment or (u.path not in ("", "/")):
            raise OnePayError("base_url must be a plain origin.")
        self._key = api_key
        self._base = f"{u.scheme}://{u.netloc}"
        self._timeout = timeout
        self._opener = urllib.request.build_opener(_NoRedirect())

    # ── coins ──
    def coins(self) -> List[Dict[str, Any]]:
        return self._call("GET", "/v1/coins")["items"]

    def currencies(self) -> List[Dict[str, Any]]:
        """The currencies a price may be in now, and the dollars for one unit of each."""
        return self._call("GET", "/v1/currencies")["items"]

    # ── hosted checkout: send the buyer to pay_url ──
    def create_checkout(self, order_id: str, amount_usd: Optional[float] = None, description: Optional[str] = None,
                        coins: Optional[List[str]] = None, success_url: Optional[str] = None,
                        cancel_url: Optional[str] = None, callback_url: Optional[str] = None, *,
                        price_amount: Optional[float] = None, price_currency: Optional[str] = None) -> Dict[str, Any]:
        """Dollars (amount_usd), or a price in another currency (price_amount and price_currency)."""
        return self._call("POST", "/v1/checkouts", _clean({
            "order_id": order_id, **_price(amount_usd, price_amount, price_currency), "description": description, "coins": coins,
            "success_url": success_url, "cancel_url": cancel_url, "callback_url": callback_url}))

    def get_checkout(self, checkout_id: str) -> Dict[str, Any]:
        return self._call("GET", f"/v1/checkouts/{_id(checkout_id)}")

    def pick_coin(self, checkout_id: str, network: str, coin: str) -> Dict[str, Any]:
        """H2H: open the invoice for the coin the buyer picked on your own page."""
        return self._call("POST", f"/v1/checkouts/{_id(checkout_id)}/coin", {"network": network, "coin": coin})

    # ── permanent deposit addresses: one per customer, every deposit credited ──
    def static_wallet(self, customer_id: str, network: str) -> Dict[str, Any]:
        """The customer's address on a network (tron, or evm for all EVM networks); always the same for the same customer."""
        return self._call("POST", "/v1/static-wallets", {"customer_id": customer_id, "network": network})

    def get_static_wallet(self, customer_id: str) -> Dict[str, Any]:
        return self._call("GET", "/v1/static-wallets?" + urllib.parse.urlencode({"customer_id": customer_id}))

    def static_deposits(self, customer_id: Optional[str] = None, limit: int = 50, before: Optional[str] = None) -> List[Dict[str, Any]]:
        q = urllib.parse.urlencode(_clean({"customer_id": customer_id, "limit": limit, "before": before}))
        return self._call("GET", "/v1/static-wallets/deposits?" + q)["items"]

    # ── invoices (H2H with the coin chosen up front) ──
    def create_invoice(self, order_id: str, amount_usd: Optional[float] = None, network: str = "", coin: str = "",
                       description: Optional[str] = None, success_url: Optional[str] = None,
                       callback_url: Optional[str] = None, *,
                       price_amount: Optional[float] = None, price_currency: Optional[str] = None) -> Dict[str, Any]:
        """Dollars (amount_usd), or a price in another currency (price_amount and price_currency)."""
        if not network or not coin:
            raise OnePayError("network and coin are required.")
        return self._call("POST", "/v1/invoices", _clean({
            "order_id": order_id, **_price(amount_usd, price_amount, price_currency), "network": network, "coin": coin,
            "description": description, "success_url": success_url, "callback_url": callback_url}))

    def get_invoice(self, invoice_id: str) -> Dict[str, Any]:
        return self._call("GET", f"/v1/invoices/{_id(invoice_id)}")

    def list_invoices(self, order_id: Optional[str] = None, status: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
        q = urllib.parse.urlencode(_clean({"order_id": order_id, "status": status, "limit": limit}))
        return self._call("GET", "/v1/invoices?" + q)["items"]

    # ── balance and withdrawals ──
    def balances(self) -> Dict[str, Any]:
        return self._call("GET", "/v1/balances")

    def addresses(self) -> List[Dict[str, Any]]:
        return self._call("GET", "/v1/addresses")["items"]

    def create_payout(self, address_id: str, amount_usd: str, idempotency_key: str, coin: Optional[str] = None) -> Dict[str, Any]:
        """Withdraw to one of your whitelisted addresses. Reuse idempotency_key on retries."""
        if not _IDEM_RE.match(idempotency_key):
            raise OnePayError("idempotency_key: 8–64 letters, digits, - or _.")
        if not isinstance(amount_usd, str) or not _USD_RE.match(amount_usd):
            raise OnePayError('amount_usd: a string like "125.50".')
        return self._call("POST", "/v1/payouts", _clean({"address_id": address_id, "amount_usd": amount_usd, "coin": coin}),
                          {"Idempotency-Key": idempotency_key})

    def get_payout(self, payout_id: str) -> Dict[str, Any]:
        return self._call("GET", f"/v1/payouts/{_id(payout_id)}")

    def _call(self, method: str, path: str, body: Any = None, headers: Optional[Dict[str, str]] = None) -> Any:
        data = None if body is None else json.dumps(body).encode()
        h = {"Authorization": f"Bearer {self._key}", "Accept": "application/json", "User-Agent": "01pay-python/1.0"}
        if data is not None:
            h["Content-Type"] = "application/json"
        h.update(headers or {})
        req = urllib.request.Request(self._base + path, data=data, method=method, headers=h)
        try:
            with self._opener.open(req, timeout=self._timeout) as r:
                status, raw = r.status, r.read(_MAX + 1)
        except urllib.error.HTTPError as e:
            status, raw = e.code, e.read(_MAX + 1)
        except OnePayError:
            raise
        except Exception as e:  # network, TLS, timeout
            raise OnePayError(f"Network error: {e}") from None
        if len(raw) > _MAX:
            raise OnePayError("Response too large.", status)
        try:
            out = json.loads(raw.decode("utf-8")) if raw else None
        except ValueError:
            raise OnePayError("Response is not JSON.", status) from None
        if status >= 400:
            msg = out.get("message") if isinstance(out, dict) else None
            code = out.get("error") if isinstance(out, dict) else None
            raise OnePayError(msg or f"HTTP {status}", status, code)
        if not isinstance(out, dict):
            raise OnePayError("Empty response.", status)
        return out


def verify_webhook(raw_body: bytes, headers: Mapping[str, str], secret: str, tolerance: int = 300) -> Dict[str, Any]:
    """Check a webhook and return its event. Pass the RAW body bytes exactly as received.
    Also store event["id"] and ignore an id you have already handled."""
    if not secret:
        raise OnePayError("Webhook: the secret is empty.")
    low = {k.lower(): v for k, v in headers.items()}
    ts = str(low.get("x-01pay-timestamp", ""))
    sig = str(low.get("x-01pay-signature", ""))
    if not re.fullmatch(r"\d{9,12}", ts) or not sig.startswith("v1="):
        raise OnePayError("Webhook: missing signature headers.")
    if abs(time.time() - int(ts)) > tolerance:
        raise OnePayError("Webhook: timestamp outside the allowed window.")
    if isinstance(raw_body, str):
        raw_body = raw_body.encode()
    want = "v1=" + hmac.new(secret.encode(), ts.encode() + b"." + raw_body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(want, sig):
        raise OnePayError("Webhook: bad signature.")
    ev = json.loads(raw_body.decode("utf-8"))
    if not isinstance(ev, dict) or ev.get("id") != low.get("x-01pay-event-id"):
        raise OnePayError("Webhook: event id mismatch.")
    return ev
