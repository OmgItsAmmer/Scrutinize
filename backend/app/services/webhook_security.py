"""URL and credential handling for server-executed webhook tools.

Two distinct problems live here, both of which turn the webhook dispatcher into
an attacker's tool if left unsolved.

**SSRF (limitation L-25).** `webhook_url` is attacker-influenced: whoever can
register or edit a tool chooses where Scrutinize sends an authenticated HTTP
request from inside our network. Without validation that reaches cloud metadata
endpoints, Fly private addresses, and anything else the platform will happily
resolve. Validation happens twice — once when the URL is written, and again at
dispatch — because DNS can change between the two, which is the classic
rebinding bypass. The connection is then pinned to the address that was
validated, so there is no third resolution for an attacker to race.

**Credential custody (limitation L-26).** `webhook_headers` is where a caller's
service token lives. Header values are encrypted at rest, redacted on read, and
best of all may be stored as `${ENV_VAR}` references that never enter the
database at all.
"""

from __future__ import annotations

import logging
import os
import re
import socket
from ipaddress import ip_address, ip_network
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

ALLOWED_SCHEMES = {"https"}

# Loopback, RFC1918, link-local (which is where cloud metadata services live),
# carrier-grade NAT, and their IPv6 equivalents.
BLOCKED_NETS = [
    ip_network(n)
    for n in (
        "0.0.0.0/8",
        "10.0.0.0/8",
        "100.64.0.0/10",
        "127.0.0.0/8",
        "169.254.0.0/16",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "::1/128",
        "fc00::/7",
        "fe80::/10",
    )
]

# Hostnames the platform resolves to internal services. Checked by name as well
# as by address because some of these resolve to public-looking addresses.
BLOCKED_SUFFIXES = (".flycast", ".internal", ".local", ".localdomain", "localhost")

# Header names whose values are credentials and must never be returned.
SENSITIVE_HEADERS = {
    "authorization",
    "proxy-authorization",
    "x-api-key",
    "x-auth-token",
    "cookie",
    "set-cookie",
}

REDACTED = "***REDACTED***"

_ENV_REF = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)\}$")


class WebhookSecurityError(ValueError):
    """A webhook URL or credential failed validation."""


def _is_blocked_address(addr: str) -> bool:
    try:
        parsed = ip_address(addr)
    except ValueError:
        return True
    if parsed.is_private or parsed.is_loopback or parsed.is_link_local or parsed.is_reserved:
        return True
    return any(parsed in net for net in BLOCKED_NETS)


def resolve_webhook_host(
    url: str, *, allow_http: bool = False, allowed_hosts: list[str] | None = None
) -> str:
    """Validate a webhook URL and return the single address it may be sent to.

    Returning the resolved address rather than a bare pass/fail is the point:
    the caller connects to exactly what was checked, so there is no second
    resolution between the check and the request for DNS to change under.

    ``allowed_hosts``, when configured, turns this from an unbounded blocklist
    problem into a trivially correct allowlist one.
    """
    parsed = urlparse(url)

    schemes = ALLOWED_SCHEMES | ({"http"} if allow_http else set())
    if parsed.scheme not in schemes:
        raise WebhookSecurityError(
            f"Webhook URL must use {' or '.join(sorted(schemes))}; got '{parsed.scheme or 'none'}'."
        )

    host = (parsed.hostname or "").lower()
    if not host:
        raise WebhookSecurityError("Webhook URL has no host.")

    if allowed_hosts is not None:
        if host not in {h.lower() for h in allowed_hosts}:
            raise WebhookSecurityError(
                f"Host '{host}' is not in this project's allowed webhook hosts."
            )
    elif host.endswith(BLOCKED_SUFFIXES) or host == "localhost":
        raise WebhookSecurityError(f"Host '{host}' is an internal name.")

    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80))
    except socket.gaierror as exc:
        raise WebhookSecurityError(f"Host '{host}' does not resolve: {exc}") from exc

    addresses = [info[4][0] for info in infos]
    if not addresses:
        raise WebhookSecurityError(f"Host '{host}' does not resolve to any address.")

    # Every address must pass. A host with one public and one private A record
    # is a rebinding attempt, and picking the public one would walk into it.
    for addr in addresses:
        if _is_blocked_address(addr):
            raise WebhookSecurityError(
                f"Host '{host}' resolves to non-public address {addr}."
            )

    return addresses[0]


def validate_webhook_url(url: str, *, allow_http: bool = False) -> None:
    """Write-time check. Dispatch re-validates; this is to fail fast on registration."""
    resolve_webhook_host(url, allow_http=allow_http)


def resolve_header_value(value: str) -> str:
    """Expand a `${ENV_VAR}` reference, leaving any other value untouched.

    A secret held as a reference never enters the database, so rotation is a
    deploy rather than a migration and a database backup leaks nothing.
    """
    match = _ENV_REF.match(value.strip()) if isinstance(value, str) else None
    if not match:
        return value
    resolved = os.environ.get(match.group(1))
    if resolved is None:
        raise WebhookSecurityError(
            f"Webhook header references environment variable '{match.group(1)}', which is not set."
        )
    return resolved


_ENC_PREFIX = "enc:v1:"


def _fernet():
    key = os.environ.get("WEBHOOK_SECRET_KEY", "").strip()
    if not key:
        return None
    from cryptography.fernet import Fernet

    return Fernet(key.encode("utf-8"))


def encrypt_headers(headers: dict | None) -> dict | None:
    """Encrypt header values before they are written to the database.

    Values stay readable only inside the dispatcher. A Neon backup, a stray
    `SELECT *`, or a read endpoint that forgets to redact then leaks ciphertext
    instead of a live credential.

    A `${ENV_VAR}` reference is left as-is: it is not a secret, and encrypting
    it would defeat the point of keeping the real value out of the database.
    """
    if not headers:
        return headers
    fernet = _fernet()
    if fernet is None:
        logger.warning(
            "WEBHOOK_SECRET_KEY is not set; webhook header values are being stored in plaintext."
        )
        return headers
    out = {}
    for key, val in headers.items():
        text = str(val)
        if text.startswith(_ENC_PREFIX) or _ENV_REF.match(text.strip()):
            out[key] = text
        else:
            out[key] = _ENC_PREFIX + fernet.encrypt(text.encode("utf-8")).decode("ascii")
    return out


def decrypt_headers(headers: dict | None) -> dict | None:
    """Reverse `encrypt_headers`. Values written before a key existed pass through."""
    if not headers:
        return headers
    fernet = _fernet()
    out = {}
    for key, val in headers.items():
        text = str(val)
        if not text.startswith(_ENC_PREFIX):
            out[key] = text
            continue
        if fernet is None:
            raise WebhookSecurityError(
                f"Header '{key}' is encrypted but WEBHOOK_SECRET_KEY is not set."
            )
        from cryptography.fernet import InvalidToken

        try:
            out[key] = fernet.decrypt(text[len(_ENC_PREFIX):].encode("ascii")).decode("utf-8")
        except InvalidToken as exc:
            raise WebhookSecurityError(
                f"Header '{key}' could not be decrypted; WEBHOOK_SECRET_KEY may have been rotated."
            ) from exc
    return out


def redact_headers(headers: dict | None) -> dict | None:
    """Replace credential values with a placeholder for any read path.

    Applied to every header whose value is a secret reference as well, because
    the *name* of the environment variable a deployment uses is itself a hint
    worth not publishing.
    """
    if not headers:
        return None

    def _hide(key: str, val: object) -> bool:
        text = str(val).strip()
        return (
            key.lower() in SENSITIVE_HEADERS
            or bool(_ENV_REF.match(text))
            or text.startswith(_ENC_PREFIX)
        )

    return {key: (REDACTED if _hide(key, val) else val) for key, val in headers.items()}
