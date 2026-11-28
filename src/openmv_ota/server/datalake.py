"""The update server as the datalake's operator: purging a forgotten device's data, and
reading an account's usage on its behalf.

Everything else between the two services is a signed grant the device or a dashboard
carries; these calls need the datalake's admin token (``OPENMV_OTA_DATALAKE_ADMIN_TOKEN``). Unconfigured means the
call is skipped, not failed: a self-hosted server with no datalake forgets devices the
same as before.
"""

from __future__ import annotations


class DatalakeError(Exception):
    """The datalake refused or could not be reached; the caller decides what that means."""


def _count(body: dict, key: str) -> int:
    """``body[key]`` as a count (absent: 0); a DatalakeError when it is no number."""
    value = body.get(key) or 0
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise DatalakeError("its %s is not a number" % key)
    return int(value)


def _lever(value):
    """A limit as the datalake gives it: a whole number, or None for none."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise DatalakeError("a limit it gave is not a whole number")
    return value


class DatalakeAdmin:
    def __init__(self, settings, http=None):
        self._base = (settings.datalake_url or "").rstrip("/")
        self._token = settings.datalake_admin_token or ""
        self._http = http

    @property
    def configured(self) -> bool:
        return bool(self._base and self._token)

    def _call(self, method: str, path: str) -> dict:
        """One admin request's JSON body; DatalakeError on any failure."""
        if self._http is None:                     # pragma: no cover - wired in prod only
            from . import upstream
            self._http = upstream.client(upstream.SMALL, timeout=30)
        try:
            r = self._http.request(method, self._base + path,
                                   headers={"Authorization": "Bearer " + self._token})
        except Exception as e:                     # noqa: BLE001 - one failure class for the caller
            raise DatalakeError(str(e)[:120]) from e
        if r.status_code != 200:
            raise DatalakeError(f"HTTP {r.status_code}")
        # an answer of another shape is the datalake failing, as a refusal is (a 502 to the
        # caller), not this server's 500
        try:
            body = r.json()
        except ValueError:
            raise DatalakeError("its answer is not JSON") from None
        if not isinstance(body, dict):
            raise DatalakeError("its answer is not a JSON object")
        return body

    def purge_device(self, account_id: str, product, device_id: str) -> dict:
        """``{"deleted": n, "bytes": b}`` once the datalake has removed what the device stored
        under the account and ``product``: a product id, or ``"*"`` for every product (and
        what it filed under none). Raises DatalakeError on any failure."""
        from .datalog import account_key
        # (as the datalake files it: the server's own account is "default" there, and a
        # product is its decimal id; anything else there is a 400)
        product = "*" if product == "*" else "%d" % int(product)
        body = self._call("DELETE", f"/api/v1/admin/accounts/{account_key(account_id)}"
                                    f"/products/{product}/devices/{device_id}")
        return {"deleted": _count(body, "deleted"), "bytes": _count(body, "bytes")}

    def account_usage(self, account: str) -> dict:
        """The account's datalake reading: bytes stored, bytes uploaded today against the
        daily quota (refused batches included, as the quota counts them), the batches the
        quota refused today, and the retention window -- an override where the account has
        one, else the deployment's default. Raises DatalakeError on any failure."""
        usage = self._call("GET", f"/api/v1/admin/accounts/{account}/usage")
        limits = self._call("GET", f"/api/v1/admin/accounts/{account}/limits")
        defaults = limits.get("defaults")
        if defaults is None:
            defaults = {}
        if not isinstance(defaults, dict):
            raise DatalakeError("its default limits are not a JSON object")

        def lever(name):
            own = limits.get(name)
            return _lever(own if own is not None else defaults.get(name))
        return {"stored_bytes": _count(usage, "bytes"),
                "ingested_today": _count(usage, "ingested_today"),
                "quota_bytes_per_day": lever("bytes_per_day"),
                "rejected_today": _count(usage, "rejected_today"),
                "retention_days": lever("retention_days")}
