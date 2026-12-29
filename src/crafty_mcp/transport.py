"""HTTPS transport for the Crafty panel API v2.

Security properties:
  * HTTPS-only origin, no credentials embedded in the URL;
  * system CA verification by default; when a certificate fingerprint pin is
    configured and the panel uses a private CA, connection falls back to
    unverified-but-pinned mode where the SHA-256 fingerprint MUST match;
  * every path is guarded: only /api/v2/ prefixes, no CR/LF/# injection;
  * errors are mapped to sanitized categories (see errors.py) — no token,
    no local paths, no stack traces ever leave this module.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import re
import ssl
from urllib.parse import urlsplit

from .errors import AuthError, ConfigError, NetworkError, ServerError, ValidationError, excerpt

METRICS_PATHS_EXACT = {"/metrics", "/metrics/host"}
METRICS_SERVER_RE = re.compile(r"^/metrics/servers/[0-9A-Fa-f-]{8,64}$")


def split_origin(url: str):
    """Validate and parse a bare HTTPS origin."""
    parsed = urlsplit((url or "").strip().rstrip("/"))
    if parsed.scheme != "https":
        raise ConfigError("The Crafty panel URL must be plain HTTPS (http:// is refused)")
    if not parsed.hostname or parsed.username or parsed.password:
        raise ConfigError("The Crafty panel URL must not contain embedded credentials")
    if parsed.query or parsed.fragment:
        raise ConfigError("The Crafty panel URL must not contain a query string or fragment")
    return parsed


class Transport:
    def __init__(self, url: str, token: str, fingerprint: str | None = None, timeout: float = 25.0):
        self.origin = split_origin(url)
        self.token = token
        self.fingerprint = (fingerprint or "").strip().lower() or None
        self.timeout = timeout

    # -- internals ---------------------------------------------------------------

    def _context(self, verify: bool) -> ssl.SSLContext:
        ctx = ssl.create_default_context()
        if not verify:
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        return ctx

    def _connect(self, verify: bool) -> http.client.HTTPSConnection:
        conn = http.client.HTTPSConnection(
            self.origin.hostname,
            self.origin.port or 443,
            context=self._context(verify),
            timeout=self.timeout,
        )
        conn.connect()
        return conn

    def _open(self) -> http.client.HTTPSConnection:
        try:
            return self._connect(True)
        except ssl.SSLCertVerificationError:
            if not self.fingerprint:
                raise NetworkError(
                    "TLS certificate verification failed. Fix the panel certificate chain, "
                    "or configure certificate_sha256 fingerprint pinning."
                ) from None
            # Private CA + pin configured: trust the pin instead of the CA store.
            return self._connect(False)

    @staticmethod
    def _check_path(path: str) -> None:
        if path in METRICS_PATHS_EXACT or METRICS_SERVER_RE.match(path):
            # Prometheus endpoints live outside /api/v2 but are read-only and safe.
            if any(ch in path for ch in ("\r", "\n", "#")):
                raise ValidationError("CR, LF and '#' characters are forbidden in API paths")
            return
        if not path.startswith("/api/v2/"):
            raise ValidationError("Only /api/v2/ API paths (and the read-only /metrics endpoints) are accepted")
        if any(ch in path for ch in ("\r", "\n", "#")):
            raise ValidationError("CR, LF and '#' characters are forbidden in API paths")

    @staticmethod
    def _check_fingerprint(conn: http.client.HTTPSConnection, expected: str | None) -> None:
        if not expected:
            return
        cert = conn.sock.getpeercert(binary_form=True)
        actual = hashlib.sha256(cert).hexdigest() if cert else None
        if actual != expected:
            raise NetworkError(
                "Server TLS certificate does not match the pinned fingerprint. "
                "Verify the new certificate before updating the pin."
            )

    @staticmethod
    def sanitize_error_body(value):
        """Render an error body safely.

        Some Crafty builds echo raw Python tracebacks for unhandled exceptions;
        those contain panel-side filesystem paths. Collapse them to the final
        exception line so diagnostics stay useful without leaking internals.
        """
        if isinstance(value, str) and "Traceback (most recent call last)" in value:
            lines = [ln.strip() for ln in value.splitlines() if ln.strip()]
            tail = lines[-1] if lines else "unknown error"
            return f"panel internal error (final exception): {tail[:200]}"
        return excerpt(value)

    # -- public API ----------------------------------------------------------------

    def request(
        self,
        method: str,
        path: str,
        *,
        json_body=None,
        raw_body: bytes | None = None,
        headers: dict | None = None,
        max_response_bytes: int = 16 * 1024 * 1024,
    ):
        """Perform one API call and return the decoded JSON body (or text)."""
        self._check_path(path)
        method = method.upper()
        body = raw_body
        if body is None and json_body is not None:
            body = json.dumps(json_body).encode("utf-8")

        hdrs = {"Accept": "application/json"}
        if body is not None:
            hdrs["Content-Type"] = "application/octet-stream" if raw_body is not None else "application/json"
        hdrs["Authorization"] = "Bearer " + self.token
        if headers:
            hdrs.update(headers)

        conn = self._open()
        try:
            self._check_fingerprint(conn, self.fingerprint)
            conn.request(method, path, body=body, headers=hdrs)
            response = conn.getresponse()
            payload = response.read(max_response_bytes + 1)
            status = response.status
        except TimeoutError as err:
            raise NetworkError(f"Request timed out after {self.timeout:g}s") from err
        except ssl.SSLError as err:
            raise NetworkError(f"TLS failure while contacting the panel: {err.__class__.__name__}") from err
        except OSError as err:
            raise NetworkError("Network failure while contacting the Crafty panel") from err
        finally:
            try:
                conn.close()
            except Exception:  # pragma: no cover
                pass

        if len(payload) > max_response_bytes:
            raise NetworkError("Panel response exceeds the safety size limit")

        text = payload.decode("utf-8", "replace")
        try:
            parsed = json.loads(text) if text.strip() else None
        except ValueError:
            parsed = text

        if status in (401, 403):
            raise AuthError(f"The panel rejected the API key or its permissions (HTTP {status}).")
        if status >= 400:
            raise ServerError(f"Crafty HTTP {status}: {self.sanitize_error_body(parsed)}")
        if isinstance(parsed, dict) and parsed.get("status") == "error":
            raise ServerError(f"Crafty error: {self.sanitize_error_body(parsed)}")
        return parsed

    def download(self, path: str, max_bytes: int) -> bytes:
        """GET a binary endpoint with a hard size cap."""
        self._check_path(path)
        conn = self._open()
        try:
            self._check_fingerprint(conn, self.fingerprint)
            conn.request("GET", path, headers={"Authorization": "Bearer " + self.token})
            response = conn.getresponse()
            if response.status in (401, 403):
                raise AuthError("The panel rejected the API key or its permissions.")
            if response.status >= 400:
                body = response.read(4096).decode("utf-8", "replace")
                raise ServerError(f"Crafty HTTP {response.status}: {excerpt(body)}")
            chunks = []
            total = 0
            while chunk := response.read(65536):
                total += len(chunk)
                if total > max_bytes:
                    raise NetworkError(f"File exceeds the configured download limit ({max_bytes} bytes)")
                chunks.append(chunk)
            return b"".join(chunks)
        except TimeoutError as err:
            raise NetworkError(f"Download timed out after {self.timeout:g}s") from err
        except ssl.SSLError as err:
            raise NetworkError("TLS failure during download") from err
        except OSError as err:
            raise NetworkError("Network failure during download") from err
        finally:
            try:
                conn.close()
            except Exception:  # pragma: no cover
                pass
