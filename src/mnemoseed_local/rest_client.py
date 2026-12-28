"""Internal daemon REST client for the CLI surface (A2 local trim, FR-7.12).

Every state-changing CLI verb talks to the daemon through this client instead
of touching ``config.toml`` or the storage layers directly: base URL comes from
``--baseurl`` / ``config.baseurl``; the profile is
``MNEMOSEED_LOCAL_PROFILE_ID`` or the ``default`` profile (no identity/accounts
in the local MVP); and every call forwards ``X-MnemoSeed-Actor: cli`` so the
daemon attributes audit entries to the CLI surface.

The daemon credential rides the same client: :func:`client_for` is the one
place a client picks it up, and it attaches it as a bearer header. Which issuer
signed the value is none of the client's business — that is the seam that lets
a cloud authorization server replace the local one without touching a caller.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from mnemoseed_local import endpoint
from mnemoseed_local.credential import read_credential_or_none

#: Audit-attribution header the daemon trusts (actor cli|console|mcp|hook).
ACTOR_HEADER = "X-MnemoSeed-Actor"
DEFAULT_ACTOR = "cli"

#: The bearer header carrying the daemon credential.
AUTHORIZATION_HEADER = "Authorization"


def credential_headers(credential: str) -> dict[str, str]:
    """The header set that presents a daemon credential (the client contract)."""
    return {AUTHORIZATION_HEADER: f"Bearer {credential}"}


#: The local MVP's single profile at the application boundary.
DEFAULT_PROFILE_ID = "default"

DEFAULT_BASEURL = "http://localhost:7788"

REQUEST_TIMEOUT_SECONDS = 30.0

_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def _json_body(content: bytes) -> Any:
    """Parse a daemon body as UTF-8, independent of locale and headers."""
    try:
        return json.loads(content.decode("utf-8"))
    except ValueError:
        return None


class DaemonUnavailableError(Exception):
    """The daemon did not answer (connect refused, timeout, DNS, ...)."""


class DaemonRestError(Exception):
    """The daemon answered with a non-2xx status."""

    def __init__(self, status: int, detail: Any) -> None:
        self.status = status
        self.detail = detail
        suffix = f": {detail}" if detail else ""
        super().__init__(f"HTTP {status}{suffix}")


@dataclass(frozen=True)
class DaemonClient:
    """Small httpx JSON client pinned to one daemon and one actor identity."""

    base_url: str
    profile_id: str = DEFAULT_PROFILE_ID
    actor: str = DEFAULT_ACTOR
    # httpx.Timeout allowed so per-phase budgets (hook SessionEnd lane) ride
    # the same client without a second request path.
    timeout: float | httpx.Timeout = REQUEST_TIMEOUT_SECONDS
    # The daemon credential this client presents. None means nothing is
    # attached; every production client picks the value up through
    # :func:`client_for`, so no call site drifts into forgetting it.
    token: str | None = None

    def _headers(self) -> dict[str, str]:
        headers = {ACTOR_HEADER: self.actor}
        if self.token:
            headers.update(credential_headers(self.token))
        return headers

    def _decode(self, response: httpx.Response) -> dict[str, Any]:
        body = _json_body(response.content)
        if response.status_code >= 400:
            detail = body.get("detail") if isinstance(body, dict) else None
            raise DaemonRestError(response.status_code, detail)
        return body if isinstance(body, dict) else {}

    def get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            response = httpx.get(
                f"{self.base_url}{path}",
                params=params,
                headers=self._headers(),
                timeout=self.timeout,
            )
        except httpx.HTTPError as exc:
            raise DaemonUnavailableError(f"cannot reach {self.base_url}: {exc}") from exc
        return self._decode(response)

    def post(self, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            response = httpx.post(
                f"{self.base_url}{path}",
                json=body,
                headers=self._headers(),
                timeout=self.timeout,
            )
        except httpx.HTTPError as exc:
            raise DaemonUnavailableError(f"cannot reach {self.base_url}: {exc}") from exc
        return self._decode(response)


def is_loopback(base_url: str) -> bool:
    """True for any loopback baseurl representation, else False."""
    host = (urlsplit(base_url).hostname or "").lower()
    if host in _LOOPBACK_HOSTS:
        return True
    return host.startswith("127.")


def _arg_baseurl(args: Any) -> str | None:
    value = getattr(args, "baseurl", None)
    return str(value).rstrip("/") if value else None


def client_for(
    base_url: str,
    *,
    profile_id: str = DEFAULT_PROFILE_ID,
    actor: str = DEFAULT_ACTOR,
    timeout: float | httpx.Timeout = REQUEST_TIMEOUT_SECONDS,
) -> DaemonClient:
    """The single channel every daemon HTTP client is built through.

    The daemon credential is attached here and nowhere else, so a client that
    stands itself up still presents it instead of being refused at the gate.
    """
    return DaemonClient(
        base_url=base_url,
        profile_id=profile_id,
        actor=actor,
        timeout=timeout,
        token=read_credential_or_none(),
    )


def requested_base_url(args: Any) -> tuple[str, bool]:
    """The requested daemon base URL and whether it overrides endpoint verification.

    Base URL order: ``--baseurl``, then ``MNEMOSEED_LOCAL_BASEURL``, then the
    config baseurl. The first two are explicit overrides that skip instance
    verification; the config baseurl is verified.
    """
    from mnemoseed_local.config import ConfigError, load_config

    try:
        config_base = load_config().baseurl
    except ConfigError:
        config_base = DEFAULT_BASEURL
    arg_base = _arg_baseurl(args)
    env_base = (os.environ.get("MNEMOSEED_LOCAL_BASEURL") or "").strip().rstrip("/") or None
    override = arg_base is not None or env_base is not None
    return (arg_base or env_base or config_base.rstrip("/")), override


def resolve_client(args: Any, *, require_session: bool = False) -> DaemonClient:
    """Build a client from the CLI args + config.

    Base URL order: ``--baseurl``, then ``MNEMOSEED_LOCAL_BASEURL``, then the
    config baseurl. The first two skip instance verification with a warning;
    the config baseurl is verified before any credential is attached.
    """
    requested, override = requested_base_url(args)
    base_url = endpoint.resolve(requested, override=override)
    profile_id = os.environ.get("MNEMOSEED_LOCAL_PROFILE_ID") or DEFAULT_PROFILE_ID
    if require_session and not profile_id:
        raise DaemonUnavailableError("no profile selected: set MNEMOSEED_LOCAL_PROFILE_ID")
    return client_for(base_url, profile_id=profile_id)


# ---------------------------------------------------------------- config --force offline escape


def _toml_value(value: Any) -> str:
    """Render a scalar as TOML (JSON scalar syntax is valid TOML)."""
    rendered = json.dumps(value)
    if rendered in ("true", "false", "null"):
        return "false" if rendered == "null" else rendered
    return rendered


def _is_header(line: str) -> bool:
    stripped = line.strip()
    return stripped.startswith("[") and stripped.endswith("]") and not stripped.startswith("[[")


def set_config_toml_offline(path: Path, key_path: str, value: Any) -> Path:
    """Offline ``--force`` escape: surgical line patch of ``config.toml``.

    Only the named key line changes (or a fresh ``key = value`` is inserted
    under the matching ``[section]``); every other byte — comments, unrelated
    keys, ordering — is preserved. Composite values (dict/list) are refused:
    those always need the daemon REST.
    """
    if isinstance(value, (dict, list)):
        raise DaemonRestError(422, f"key {key_path!r} has a composite value; use the daemon REST")
    if not path.exists():
        raise DaemonRestError(404, f"no config.toml to patch at {path} (run `mnemoseed-local init`)")
    segments = key_path.split(".")
    section = ".".join(segments[:-1])
    leaf = segments[-1]
    rendered = _toml_value(value)

    lines = path.read_text(encoding="utf-8").split("\n")
    current_section = ""
    replaced = False
    out: list[str] = []
    section_insert_at: int | None = None
    for index, line in enumerate(lines):
        if _is_header(line):
            current_section = line.strip()[1:-1].strip()
            section_insert_at = index + 1 if current_section == section else section_insert_at
        if current_section == section and not replaced:
            stripped = line.strip()
            if stripped.startswith(f"{leaf} =") or stripped == leaf:
                indent = line[: len(line) - len(line.lstrip(" \t"))]
                out.append(f"{indent}{leaf} = {rendered}")
                replaced = True
                continue
        out.append(line)
    if not replaced:
        if section and section_insert_at is not None:
            out.insert(section_insert_at, f"{leaf} = {rendered}")
        elif section:
            if out and out[-1].strip():
                out.append("")
            out.append(f"[{section}]")
            out.append(f"{leaf} = {rendered}")
        else:
            # root-level key: replace an existing top line or append.
            out.append(f"{leaf} = {rendered}")
    path.write_text("\n".join(out).rstrip("\n") + "\n", encoding="utf-8")
    return path
