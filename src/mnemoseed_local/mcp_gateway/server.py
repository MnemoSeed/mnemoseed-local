"""Minimal MCP stdio gateway (A3 T3, design/01 §4.5).

Transport: newline-delimited JSON-RPC 2.0 over stdin/stdout — one message
per line, no Content-Length framing. Stdout carries protocol traffic only;
any diagnostics go to stderr via ``logging``. Zero new dependencies.

Protocol surface (MCP ``2024-11-05`` shape):

- ``initialize`` -> protocolVersion + capabilities + serverInfo + instructions
  (any client protocolVersion is accepted; the gateway always reports its own,
  and the instruction block is built in ``instructions.py`` — when the block
  cannot be built the failure is logged and the optional field is left out,
  never the response);
- ``notifications/initialized`` and every other ``notifications/*`` ->
  ignored, never answered;
- ``tools/list`` -> the daemon tools (recall / remember / capture / supersede /
  dream_once / recent_sessions / session_windows / recall_feedback —
  recent_sessions is the B2 time-ordered resume surface, session_windows the
  B2.4 per-session time-window surface, supersede the deliberate
  belief-replacement verb, capture the hook-less chat write arm of remember,
  and recall_feedback the store-only one-shot miss signal);
- ``tools/call`` -> proxied to the daemon REST (actor ``mcp``); daemon
  failures and unknown tools come back as structured ``isError`` results so
  the stdin loop never dies;
- ``ping`` -> empty result;
- unknown method with an id -> error -32601; unparseable line -> error
  -32700 when an id can be salvaged from the raw bytes, else dropped.

A request line carrying an id always gets exactly one response.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, Final, TextIO

from mnemoseed_local import __version__, daemon_state, endpoint
from mnemoseed_local.daemon.observability import RECALL_FEEDBACK_KINDS, is_iso8601
from mnemoseed_local.mcp_gateway import instructions
from mnemoseed_local.mcp_gateway.reliable_client import (
    DAEMON_AUTH_HINT,
    DAEMON_DISABLED_HINT,
    DAEMON_DOWN_HINT,
    GatewayClient,
)
from mnemoseed_local.rest_client import (
    DEFAULT_BASEURL,
    DEFAULT_PROFILE_ID,
    DaemonClient,
    DaemonRestError,
    DaemonUnavailableError,
    requested_base_url,
    resolve_client,
)

logger = logging.getLogger(__name__)

#: MCP protocol revision this gateway speaks.
PROTOCOL_VERSION = "2024-11-05"

#: JSON-RPC error codes used on the wire.
PARSE_ERROR = -32700
METHOD_NOT_FOUND = -32601

#: Audit actor the daemon attributes this surface to.
ACTOR = "mcp"

#: Immutable failure vocabulary; each gateway failure has exactly one kind.
ENTRY_FAILURE_KINDS: Final[frozenset[str]] = frozenset(
    {"entry_unavailable", "auth_refused", "result_not_delivered", "tool_error"}
)

#: Alternate entry advertised when the daemon could not be entered.
STDIO_ALTERNATE = "stdio gateway: mnemoseed-local mcp"

#: Credential and config-home cues carried on a refused-credential failure.
AUTH_ALTERNATE = (
    "credential/config-home: check MNEMOSEED_LOCAL_HOME on both processes "
    "or run 'mnemoseed-local credential rotate'"
)

#: Bounded retry guidance carried on every typed entry failure.
RETRY_POLICY = "one bounded retry via the stdio gateway"

#: The tool surface: JSON Schema inputSchemas in MCP tools/list shape.
TOOLS: list[dict[str, Any]] = [
    {
        "name": "recall",
        "description": "Recall memories from the mnemoseed-local daemon "
        "(hybrid retrieval over the configured profile).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "the recall query text"},
                "top_k": {"type": "integer", "description": "maximum number of entries to return"},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "remember",
        "description": "Pin a fact into mnemoseed-local memory (stored verbatim).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "the fact text to remember"},
                "rules": {
                    "type": "array",
                    "description": "optional standing constraints carried with the pin",
                    "items": {
                        "type": "object",
                        "properties": {
                            "kind": {"type": "string"},
                            "value": {},
                            "ttl_turns": {"type": "integer"},
                            "scope": {"type": "string"},
                            "session_id": {"type": ["string", "null"]},
                        },
                        "required": ["kind", "value"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["text"],
            "additionalProperties": False,
        },
    },
    {
        "name": "capture",
        "description": "Record a durable decision, preference, or constraint the user stated, quoted "
        "in the user's own words verbatim — never paraphrase, and never record your own guesses, "
        "drafts, or reasoning. A capture is not a pin: it carries no pin marker and never replaces "
        "an entry the user pinned. Use it in a session that has no injected memory block; use "
        "'remember' when the user explicitly asks to pin something.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {
                    "type": "string",
                    "description": "the user's statement, quoted verbatim",
                },
            },
            "required": ["text"],
            "additionalProperties": False,
        },
    },
    {
        "name": "supersede",
        "description": "Record in mnemoseed-local that one belief replaces another: "
        "the superseded node's current version is closed (history preserved) and an explicit "
        "SUPERSEDES edge links the successor. A willful act only — never fired automatically.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "superseded_node_id": {"type": "string", "description": "the node being replaced"},
                "successor_node_id": {"type": "string", "description": "the node that replaces it"},
            },
            "required": ["superseded_node_id", "successor_node_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "dream_once",
        "description": "Launch exactly one dream consolidation cycle; returns the launched/state payload.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "recent_sessions",
        "description": "Fetch the most recent sessions' verbatim tails from mnemoseed-local — "
        "use it to re-anchor on where the previous conversation ended "
        "(scoped resume, newest session group first). "
        "CAUTION: groups may be OTHER conversations. active=true means that conversation is still "
        "in progress — do not adopt or continue its work here unless the user explicitly asks; "
        "for dormant sessions resume only what the user asks THIS session to continue. "
        "The response's guidance field restates this. "
        "When resume_query is provided, the daemon extracts anchor identifiers from the "
        "raw user prompt and returns only sessions whose USER content matches; "
        "use self_parent_id=None for root callers (filters child sessions out). "
        "Pass caller_cwd (the current workspace directory) for project-context recovery: "
        "the daemon verifies the project binding first and serves only the bound project's "
        "root conversation — selection=unresolved with a reason means nothing was recovered, "
        "never search other workspaces or chats on your own. "
        "Only resume_query produces anchors: its raw text is scanned for bare kebab-case "
        "identifiers, snake_case, backticked tokens, dotted paths and path basenames. "
        "n_sessions, n_per_session, self_parent_id and caller_cwd never produce anchors: "
        "caller_cwd only verifies the binding and self_parent_id only filters roots. "
        "selection=unresolved carries a reason and next_step and means resolution failed, "
        "never 'no relevant history'; follow next_step (bind a workspace with "
        "'mnemoseed-local project bind --root <dir> --profile <id>', or add an identifier "
        "to resume_query) instead of reporting no history.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "n_sessions": {
                    "type": "integer",
                    "description": "how many recent session groups to return (default 2, max 5); "
                    "does not produce anchors",
                },
                "n_per_session": {
                    "type": "integer",
                    "description": "verbatim tail size per session, in chunks (default 20, max 100); "
                    "does not produce anchors",
                },
                "resume_query": {
                    "type": "string",
                    "description": "raw current prompt for scoped-resume matching (max 500 chars); "
                    "the ONLY field whose text produces anchors (kebab-case, snake_case, "
                    "backticked tokens, dotted paths, path basenames)",
                },
                "self_parent_id": {
                    "type": "string",
                    "description": "the calling session's own parent id (None=root caller, string=child); "
                    "filters roots, never produces anchors",
                },
                "caller_cwd": {
                    "type": "string",
                    "description": "the current workspace directory; enables project-context recovery "
                    "verified against the project binding registry; verifies the binding only, "
                    "never an anchor — with no binding and no anchors the result is "
                    "selection=unresolved with a binding next_step",
                },
            },
            "required": ["resume_query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "session_windows",
        "description": "Fetch per-session activity time windows (first/latest ISO-8601 UTC, chunk counts, "
        "active flags) from mnemoseed-local — use it to attribute an unfamiliar workspace artifact "
        "(file mtime) to the session that produced it by time comparison.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "n_sessions": {
                    "type": "integer",
                    "description": "how many recent session groups to return (default 3, max 10)",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "recall_feedback",
        "description": "Record a one-shot 'this recall was not useful' signal after a recall miss. "
        "Stores the signal only: no reranking, no retention change, and no calibration from it alone. "
        "Call it once per miss; it never changes what future recalls return.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "kind": {
                    "type": "string",
                    "enum": sorted(RECALL_FEEDBACK_KINDS),
                    "description": "stable signal kind; the first cut serves only 'not_useful'",
                },
                "observed_at": {
                    "type": "string",
                    "description": "ISO-8601 instant the miss was observed",
                },
            },
            "required": ["kind", "observed_at"],
            "additionalProperties": False,
        },
    },
]

#: Sentinel: no request id could be salvaged from a broken line.
_MISSING: Any = object()

_ID_TOKEN_RE = re.compile(r'"id"\s*:\s*("(?:[^"\\]|\\.)*"|-?\d+)')


@dataclass(frozen=True)
class _UnavailableClient:
    """Duck-typed client for a startup whose endpoint could not be resolved.

    The gateway handshake must work while the daemon is down: every request
    fails with the down-daemon hint so tools/call reports a structured
    ``entry_unavailable`` instead of the gateway exiting at startup.
    """

    base_url: str
    profile_id: str
    actor: str = ACTOR
    reason: str = ""

    def _message(self) -> str:
        if daemon_state.is_disabled():
            hint = DAEMON_DISABLED_HINT.format(base_url=self.base_url)
        else:
            hint = DAEMON_DOWN_HINT.format(base_url=self.base_url)
        return f"{hint} ({self.reason})" if self.reason else hint

    def get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        del path, params
        raise DaemonUnavailableError(self._message())

    def post(self, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        del path, body
        raise DaemonUnavailableError(self._message())


def _unavailable_base_url(args: Any) -> str:
    try:
        base_url, _ = requested_base_url(args)
    except ValueError, OSError:
        return DEFAULT_BASEURL
    return base_url


def build_client(args: Any = None) -> DaemonClient | _UnavailableClient:
    """The gateway's daemon client.

    Same resolution as the CLI (``--baseurl`` / config baseurl, profile from
    ``MNEMOSEED_LOCAL_PROFILE_ID`` or ``default``) but with the ``mcp`` audit
    actor (`_VALID_ACTORS` already trusts it). An endpoint that cannot be
    resolved yields a down-daemon client rather than a startup failure.
    """
    try:
        return replace(resolve_client(args), actor=ACTOR)
    except (endpoint.StaleEndpointError, DaemonUnavailableError) as exc:
        return _UnavailableClient(
            base_url=_unavailable_base_url(args),
            profile_id=os.environ.get("MNEMOSEED_LOCAL_PROFILE_ID") or DEFAULT_PROFILE_ID,
            reason=str(exc),
        )


def call_tool(client: DaemonClient, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Dispatch one ``tools/call`` to the daemon REST.

    Every failure mode (unknown tool, unreachable daemon, non-2xx answer)
    returns a structured ``isError`` result — nothing is ever raised, so the
    stdin loop survives.
    """
    try:
        if name == "recall":
            body: dict[str, Any] = {"profile_id": client.profile_id, "query": arguments.get("query", "")}
            if arguments.get("top_k") is not None:
                body["top_k"] = arguments["top_k"]
            payload = client.post("/memory/recall", body)
        elif name == "remember":
            remember_body: dict[str, Any] = {
                "profile_id": client.profile_id,
                "text": arguments.get("text", ""),
            }
            if arguments.get("rules") is not None:
                remember_body["rules"] = arguments["rules"]
            payload = client.post("/memory/remember", remember_body)
        elif name == "capture":
            text = arguments.get("text")
            if not isinstance(text, str) or not text.strip():
                return _error_result("capture requires a non-empty text")
            payload = client.post(
                "/memory/remember",
                {"profile_id": client.profile_id, "text": text, "capture": True},
            )
        elif name == "supersede":
            payload = client.post(
                "/memory/supersede",
                {
                    "profile_id": client.profile_id,
                    "superseded_node_id": arguments.get("superseded_node_id", ""),
                    "successor_node_id": arguments.get("successor_node_id", ""),
                },
            )
        elif name == "dream_once":
            payload = client.post("/memory/dream_once", {"profile_id": client.profile_id})
        elif name == "recent_sessions":
            resume_query = arguments.get("resume_query")
            if not isinstance(resume_query, str) or not resume_query.strip():
                return _error_result("recent_sessions requires a non-empty resume_query")
            recent_body: dict[str, Any] = {"profile_id": client.profile_id}
            if arguments.get("n_sessions") is not None:
                recent_body["sessions"] = arguments["n_sessions"]
            if arguments.get("n_per_session") is not None:
                recent_body["per_session"] = arguments["n_per_session"]
            recent_body["resume_query"] = resume_query
            if "self_parent_id" in arguments:
                recent_body["self_parent_id"] = arguments["self_parent_id"]
            if arguments.get("caller_cwd") is not None:
                recent_body["caller_cwd"] = arguments["caller_cwd"]
            payload = client.post("/session/recent", recent_body)
        elif name == "session_windows":
            windows_body: dict[str, Any] = {"profile_id": client.profile_id}
            if arguments.get("n_sessions") is not None:
                windows_body["sessions"] = arguments["n_sessions"]
            payload = client.post("/session/windows", windows_body)
        elif name == "recall_feedback":
            kind = arguments.get("kind")
            if kind not in RECALL_FEEDBACK_KINDS:
                return _error_result(f"recall_feedback requires a kind in {sorted(RECALL_FEEDBACK_KINDS)}")
            observed_at = arguments.get("observed_at")
            if not isinstance(observed_at, str) or not is_iso8601(observed_at):
                return _error_result("recall_feedback requires an ISO-8601 observed_at")
            payload = client.post(
                "/memory/recall_feedback",
                {"profile_id": client.profile_id, "kind": kind, "observed_at": observed_at},
            )
        else:
            return _error_result(f"unknown tool: {name!r}")
    except DaemonRestError as exc:
        if exc.status == 401:
            # A refused credential is its own failure shape: it must never
            # read as a connectivity problem.
            return entry_error_result(
                "auth_refused", DAEMON_AUTH_HINT, observed_at=_now_iso(), alternate=AUTH_ALTERNATE
            )
        return entry_error_result(
            "result_not_delivered",
            f"daemon error: {exc}",
            observed_at=_now_iso(),
            alternate=STDIO_ALTERNATE,
        )
    except DaemonUnavailableError as exc:
        return entry_error_result(
            "entry_unavailable",
            f"daemon error: {exc}",
            observed_at=_now_iso(),
            alternate=STDIO_ALTERNATE,
        )
    except Exception as exc:  # never kill the loop on a tool call
        return entry_error_result(
            "tool_error",
            f"tool {name!r} failed: {exc}",
            observed_at=_now_iso(),
            alternate=STDIO_ALTERNATE,
        )
    return {
        "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, default=str)}],
        "isError": False,
    }


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def entry_error_result(
    kind: str,
    reason: str,
    *,
    observed_at: str,
    alternate: str,
) -> dict[str, Any]:
    """An isError result that keeps ``reason`` verbatim and adds a typed,
    additive entry-failure descriptor for callers that can act on it."""
    if kind not in ENTRY_FAILURE_KINDS:
        raise ValueError(f"unknown entry failure kind: {kind!r}")
    datetime.fromisoformat(observed_at)
    return {
        "content": [{"type": "text", "text": reason}],
        "isError": True,
        "entry_failure": {
            "kind": kind,
            "observed_at": observed_at,
            "alternate": alternate,
            "retry_policy": RETRY_POLICY,
        },
    }


def _error_result(reason: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": reason}], "isError": True}


def _error_response(msg_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def _salvage_id(line: str) -> Any:
    """Best-effort ``id`` extraction from a line that failed to parse."""
    match = _ID_TOKEN_RE.search(line)
    if match is None:
        return _MISSING
    token = match.group(1)
    if token.startswith('"'):
        try:
            return json.loads(token)
        except ValueError:
            return _MISSING
    return int(token)


def _gateway_instructions() -> str | None:
    """The handshake instruction block, or None when it cannot be built: the
    field is optional on the wire, and a request carrying an id still owes its
    one response."""
    try:
        return instructions.gateway_text()
    except Exception:
        logger.exception("instruction block unavailable; answering without it")
        return None


def handle_message(client: DaemonClient, message: dict[str, Any]) -> dict[str, Any] | None:
    """One parsed JSON-RPC message -> its response, or None when the message
    is a notification (or otherwise not answerable)."""
    method = message.get("method")
    has_id = "id" in message
    msg_id = message.get("id")

    if isinstance(method, str) and method.startswith("notifications/"):
        return None

    if method == "initialize":
        result: dict[str, Any] = {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "mnemoseed-local", "version": __version__},
        }
        block = _gateway_instructions()
        if block is not None:
            result["instructions"] = block
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        params = message.get("params")
        params = params if isinstance(params, dict) else {}
        name = params.get("name")
        arguments = params.get("arguments")
        arguments = arguments if isinstance(arguments, dict) else {}
        result = call_tool(client, str(name) if name is not None else "", arguments)
    else:
        if not has_id:
            return None  # unknown notification-style message: dropped, never crash
        return _error_response(msg_id, METHOD_NOT_FOUND, f"method not found: {method!r}")

    if not has_id:
        return None  # known method sent as a notification: no response owed
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def handle_line(client: DaemonClient, line: str) -> dict[str, Any] | None:
    """One raw input line -> its JSON-RPC response, or None when dropped."""
    try:
        message = json.loads(line)
    except ValueError:
        salvaged = _salvage_id(line)
        if salvaged is _MISSING:
            logger.debug("dropping unparseable line with no salvageable id")
            return None
        return _error_response(salvaged, PARSE_ERROR, "parse error: line is not valid JSON")
    if not isinstance(message, dict):
        logger.debug("dropping non-object JSON-RPC message: %r", message)
        return None
    return handle_message(client, message)


def _force_utf8_lane(stream: TextIO, *, newline: bool) -> None:
    """Pin one stdio lane to UTF-8 JSON-RPC wire form, whatever the host locale.

    MCP frames carry non-ASCII payloads (verbatim Chinese memory text, em-dash
    punctuation in descriptions). On a host whose stdio encoding is not UTF-8
    (Windows cp936 / cp1252), a stream left at the locale default mojibake's
    every such payload — and a Windows text-mode stdout additionally rewrites
    each \\n to \\r\\n, breaking strict newline-delimited framing. Real pipes
    get reconfigured in place (encoding only on input; encoding + untranslated
    newline on output); StringIO-style streams (tests, embedders) have no
    ``reconfigure`` and pass through untouched."""
    reconfigure = getattr(stream, "reconfigure", None)
    if not callable(reconfigure):
        return
    try:
        if newline:
            reconfigure(encoding="utf-8", newline="")
        else:
            reconfigure(encoding="utf-8")
    except OSError, ValueError:  # a hostile stream never kills the gateway
        pass


def serve(
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    client: DaemonClient | _UnavailableClient | None = None,
) -> int:
    """Run the gateway loop until EOF (or KeyboardInterrupt); returns 0.

    A down daemon is NOT a startup error: the MCP handshake works regardless;
    only ``tools/call`` surfaces connectivity as structured ``isError``.
    """
    in_stream = stdin if stdin is not None else sys.stdin
    out_stream = stdout if stdout is not None else sys.stdout
    _force_utf8_lane(in_stream, newline=False)
    _force_utf8_lane(out_stream, newline=True)
    client = client if client is not None else build_client()
    disabled = daemon_state.is_disabled()
    down_hint = DAEMON_DISABLED_HINT if disabled else None
    daemon: Any = GatewayClient.wrap(client, down_hint=down_hint)
    try:
        for raw in in_stream:
            line = raw.strip()
            if not line:
                continue
            try:
                response = handle_line(daemon, line)
            except Exception:
                logger.exception("unhandled error on an input line; dropping it")
                continue
            if response is None:
                continue
            out_stream.write(json.dumps(response, ensure_ascii=False) + "\n")
            out_stream.flush()
    except KeyboardInterrupt:
        logger.info("interrupted; shutting down")
    return 0


def main() -> int:
    """Entry hook for the CLI verb (blocking stdio loop)."""
    return serve()
