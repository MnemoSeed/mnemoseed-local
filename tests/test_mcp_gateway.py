"""MCP gateway skeleton (A3 T3, design/01 §4.5): newline-delimited JSON-RPC
2.0 handshake, tools/list + tools/call against a stubbed daemon client,
structured isError on daemon failures, and garbage-line robustness — the
stdin loop never dies.
"""

from __future__ import annotations

import io
import json
import logging
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from mnemoseed_local import __version__, cli, endpoint
from mnemoseed_local import config as config_mod
from mnemoseed_local.mcp_gateway import server
from mnemoseed_local.mcp_gateway.reliable_client import DAEMON_AUTH_HINT
from mnemoseed_local.rest_client import DaemonRestError, DaemonUnavailableError


class StubClient:
    """DaemonClient double: records posts, returns a canned payload or raises."""

    def __init__(self, payload: dict[str, Any] | None = None, error: Exception | None = None) -> None:
        self.profile_id = "default"
        self.payload = payload if payload is not None else {"ok": True}
        self.error = error
        self.calls: list[tuple[str, dict[str, Any] | None]] = []

    def post(self, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        self.calls.append((path, body))
        if self.error is not None:
            raise self.error
        return self.payload


def _request(msg_id: int, method: str, params: dict[str, Any] | None = None) -> str:
    message: dict[str, Any] = {"jsonrpc": "2.0", "id": msg_id, "method": method}
    if params is not None:
        message["params"] = params
    return json.dumps(message)


def _notification(method: str, params: dict[str, Any] | None = None) -> str:
    message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
    if params is not None:
        message["params"] = params
    return json.dumps(message)


def run_gateway(lines: list[str], client: StubClient) -> tuple[int, list[dict[str, Any]]]:
    """Feed ``lines`` through serve() over StringIO; return (exit code, decoded responses)."""
    stdin = io.StringIO("".join(line + "\n" for line in lines))
    stdout = io.StringIO()
    code = server.serve(stdin=stdin, stdout=stdout, client=client)  # type: ignore[arg-type]
    return code, [json.loads(raw) for raw in stdout.getvalue().splitlines() if raw.strip()]


# ---------------------------------------------------------------- handshake


def test_initialize_result_shape() -> None:
    _, responses = run_gateway(
        [
            _request(
                1,
                "initialize",
                {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "opencode", "version": "0"},
                },
            )
        ],
        StubClient(),
    )
    assert len(responses) == 1
    response = responses[0]
    assert response["jsonrpc"] == "2.0"
    assert response["id"] == 1
    result = response["result"]
    assert result["protocolVersion"] == "2024-11-05"
    assert result["serverInfo"]["name"] == "mnemoseed-local"
    assert result["serverInfo"]["version"] == __version__
    assert "tools" in result["capabilities"]


def test_initialize_accepts_any_client_protocol_version_and_reports_ours() -> None:
    _, responses = run_gateway(
        [_request(1, "initialize", {"protocolVersion": "9999-01-01", "capabilities": {}})],
        StubClient(),
    )
    assert responses[0]["result"]["protocolVersion"] == server.PROTOCOL_VERSION


def test_initialized_notification_emits_nothing() -> None:
    _, responses = run_gateway(
        [_request(1, "initialize"), _notification("notifications/initialized")],
        StubClient(),
    )
    assert len(responses) == 1
    assert responses[0]["id"] == 1


def test_initialize_still_answers_when_the_instruction_block_cannot_be_built(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The instruction block is optional on the wire: when it cannot be built
    the handshake still answers the id it was asked with, minus that field."""

    def boom(*args: object, **kwargs: object) -> str:
        raise ValueError("over the ceiling")

    monkeypatch.setattr(server.instructions, "gateway_text", boom)

    code, responses = run_gateway([_request(1, "initialize")], StubClient())

    assert code == 0
    assert len(responses) == 1
    response = responses[0]
    assert response["jsonrpc"] == "2.0"
    assert response["id"] == 1
    result = response["result"]
    assert result["protocolVersion"] == server.PROTOCOL_VERSION
    assert "tools" in result["capabilities"]
    assert result["serverInfo"] == {"name": "mnemoseed-local", "version": __version__}
    assert "instructions" not in result

    failures = [
        record
        for record in caplog.records
        if record.name == "mnemoseed_local.mcp_gateway.server" and record.levelno >= logging.ERROR
    ]
    assert any("instruction block unavailable" in record.getMessage() for record in failures)


def test_ping_returns_empty_result() -> None:
    _, responses = run_gateway([_request(9, "ping")], StubClient())
    assert responses == [{"jsonrpc": "2.0", "id": 9, "result": {}}]


def test_tools_list_has_exactly_the_eight_tools_with_valid_schemas() -> None:
    _, responses = run_gateway([_request(2, "tools/list")], StubClient())
    tools = responses[0]["result"]["tools"]
    assert {tool["name"] for tool in tools} == {
        "recall",
        "remember",
        "capture",
        "supersede",
        "dream_once",
        "recent_sessions",
        "session_windows",
        "recall_feedback",
    }
    for tool in tools:
        assert tool["description"]
        schema = tool["inputSchema"]
        assert isinstance(schema, dict)
        assert schema["type"] == "object"
        assert isinstance(schema["properties"], dict)
    recall = next(tool for tool in tools if tool["name"] == "recall")
    assert recall["inputSchema"]["required"] == ["query"]
    assert recall["inputSchema"]["properties"]["query"]["type"] == "string"
    assert recall["inputSchema"]["properties"]["top_k"]["type"] == "integer"
    remember = next(tool for tool in tools if tool["name"] == "remember")
    assert remember["inputSchema"]["required"] == ["text"]
    # the hook-less write arm: the same one required text, its own verb
    capture = next(tool for tool in tools if tool["name"] == "capture")
    assert capture["inputSchema"]["required"] == ["text"]
    assert capture["inputSchema"]["properties"]["text"]["type"] == "string"
    supersede = next(tool for tool in tools if tool["name"] == "supersede")
    assert supersede["inputSchema"]["required"] == ["superseded_node_id", "successor_node_id"]
    # #187: scoped resume requires the raw current prompt for anchor matching
    recent = next(tool for tool in tools if tool["name"] == "recent_sessions")
    assert recent["inputSchema"]["required"] == ["resume_query"]
    assert recent["inputSchema"]["properties"]["n_sessions"]["type"] == "integer"
    assert recent["inputSchema"]["properties"]["n_per_session"]["type"] == "integer"
    assert recent["inputSchema"]["properties"]["resume_query"]["type"] == "string"
    # the caller's workspace directory rides as its own optional input
    assert recent["inputSchema"]["properties"]["caller_cwd"]["type"] == "string"
    # the session time-window surface takes no required arguments
    windows = next(tool for tool in tools if tool["name"] == "session_windows")
    assert "required" not in windows["inputSchema"]
    assert windows["inputSchema"]["properties"]["n_sessions"]["type"] == "integer"


def test_recent_sessions_input_contract_names_the_anchor_producing_field() -> None:
    """The tool contract must say which inputs actually produce anchors and that an
    unresolved resolution is not the same as 'no relevant history'."""
    _, responses = run_gateway([_request(2, "tools/list")], StubClient())
    recent = next(tool for tool in responses[0]["result"]["tools"] if tool["name"] == "recent_sessions")
    description = recent["description"]
    assert "Only resume_query produces anchors" in description
    assert "never produce anchors" in description
    for field in ("n_sessions", "n_per_session", "self_parent_id", "caller_cwd"):
        assert field in description
    assert "no relevant history" in description
    assert "project bind" in description

    properties = recent["inputSchema"]["properties"]
    assert "ONLY field" in properties["resume_query"]["description"]
    assert "never an anchor" in properties["caller_cwd"]["description"]
    assert "never produces anchors" in properties["self_parent_id"]["description"]


# ---------------------------------------------------------------- tools/call


def test_call_recall_passes_arguments_and_returns_payload_json() -> None:
    payload = {"memory": {"entries": [{"kind": "fact", "text": "x", "score": 0.9}], "coverage": {}}}
    client = StubClient(payload=payload)
    _, responses = run_gateway(
        [_request(3, "tools/call", {"name": "recall", "arguments": {"query": "x", "top_k": 3}})],
        client,
    )
    result = responses[0]["result"]
    assert result["isError"] is False
    content = result["content"]
    assert content[0]["type"] == "text"
    assert json.loads(content[0]["text"]) == payload
    assert client.calls == [("/memory/recall", {"profile_id": "default", "query": "x", "top_k": 3})]


def test_call_recall_serializes_empty_result_without_crashing() -> None:
    payload = {
        "memory": {
            "entries": [],
            "dropped_count": 0,
            "tokens_used": 0,
            "budget_tokens": 800,
            "coverage": {"vector_hits": 0, "graph_hits": 0, "floor_dropped": 3},
        }
    }
    client = StubClient(payload=payload)
    _, responses = run_gateway(
        [_request(3, "tools/call", {"name": "recall", "arguments": {"query": "x"}})],
        client,
    )
    result = responses[0]["result"]
    assert result["isError"] is False
    body = json.loads(result["content"][0]["text"])
    assert body == payload
    assert body["memory"]["entries"] == []
    assert body["memory"]["coverage"]["floor_dropped"] == 3


def test_call_recall_omits_top_k_when_absent() -> None:
    client = StubClient(payload={"memory": {"entries": []}})
    run_gateway(
        [_request(3, "tools/call", {"name": "recall", "arguments": {"query": "x"}})],
        client,
    )
    assert client.calls == [("/memory/recall", {"profile_id": "default", "query": "x"})]


def test_call_remember_positive() -> None:
    payload = {"outcome": "stored", "chunk_id": "c-1"}
    client = StubClient(payload=payload)
    _, responses = run_gateway(
        [_request(4, "tools/call", {"name": "remember", "arguments": {"text": "prefers uv"}})],
        client,
    )
    assert responses[0]["result"]["isError"] is False
    assert json.loads(responses[0]["result"]["content"][0]["text"]) == payload
    assert client.calls == [("/memory/remember", {"profile_id": "default", "text": "prefers uv"})]


def test_call_supersede_proxies_to_the_daemon_verb() -> None:
    payload = {"superseded": "old", "successor": "new", "closed_at": "2026-08-26T00:00:00.000Z"}
    client = StubClient(payload=payload)
    _, responses = run_gateway(
        [
            _request(
                4,
                "tools/call",
                {
                    "name": "supersede",
                    "arguments": {"superseded_node_id": "old", "successor_node_id": "new"},
                },
            )
        ],
        client,
    )
    assert responses[0]["result"]["isError"] is False
    assert json.loads(responses[0]["result"]["content"][0]["text"]) == payload
    assert client.calls == [
        (
            "/memory/supersede",
            {
                "profile_id": "default",
                "superseded_node_id": "old",
                "successor_node_id": "new",
            },
        )
    ]


def test_call_dream_once_positive() -> None:
    payload = {"launched": True, "state": "running"}
    client = StubClient(payload=payload)
    _, responses = run_gateway(
        [_request(5, "tools/call", {"name": "dream_once", "arguments": {}})],
        client,
    )
    assert responses[0]["result"]["isError"] is False
    assert json.loads(responses[0]["result"]["content"][0]["text"]) == payload
    assert client.calls == [("/memory/dream_once", {"profile_id": "default"})]


def test_call_dream_once_without_arguments_key() -> None:
    client = StubClient(payload={"launched": False, "state": "idle"})
    code, responses = run_gateway(
        [_request(5, "tools/call", {"name": "dream_once"})],
        client,
    )
    assert code == 0
    assert responses[0]["result"]["isError"] is False
    assert client.calls == [("/memory/dream_once", {"profile_id": "default"})]


def test_call_recent_sessions_maps_arguments_to_the_daemon_endpoint() -> None:
    """B2/#187: recent_sessions proxies to POST /session/recent with the wire key
    names (n_sessions -> sessions, n_per_session -> per_session) and a valid
    resume_query, preserving the optional self_parent_id."""
    payload = {"profile_id": "default", "sessions": [{"session_id": "s1", "latest_at": 2.0, "chunks": []}]}
    client = StubClient(payload=payload)
    _, responses = run_gateway(
        [
            _request(
                8,
                "tools/call",
                {
                    "name": "recent_sessions",
                    "arguments": {
                        "n_sessions": 3,
                        "n_per_session": 5,
                        "resume_query": "continue mnemoseed-local development",
                        "self_parent_id": None,
                    },
                },
            )
        ],
        client,
    )
    assert responses[0]["result"]["isError"] is False
    assert json.loads(responses[0]["result"]["content"][0]["text"]) == payload
    assert client.calls == [
        (
            "/session/recent",
            {
                "profile_id": "default",
                "sessions": 3,
                "per_session": 5,
                "resume_query": "continue mnemoseed-local development",
                "self_parent_id": None,
            },
        )
    ]


def test_call_recent_sessions_forwards_caller_cwd() -> None:
    """#321: the caller's workspace directory is forwarded verbatim as its own
    input — the daemon's recovery contract decides with it, the gateway never
    derives or rewrites it."""
    payload = {"profile_id": "default", "sessions": [], "selection": "matched"}
    client = StubClient(payload=payload)
    _, responses = run_gateway(
        [
            _request(
                9,
                "tools/call",
                {
                    "name": "recent_sessions",
                    "arguments": {
                        "resume_query": "continue",
                        "caller_cwd": "G:/dev/some-project",
                    },
                },
            )
        ],
        client,
    )
    assert responses[0]["result"]["isError"] is False
    assert client.calls == [
        (
            "/session/recent",
            {
                "profile_id": "default",
                "resume_query": "continue",
                "caller_cwd": "G:/dev/some-project",
            },
        )
    ]


def test_call_recent_sessions_omits_caller_cwd_when_absent() -> None:
    """A caller that sends no workspace keeps the legacy body exactly."""
    client = StubClient(payload={"profile_id": "default", "sessions": []})
    _, responses = run_gateway(
        [_request(9, "tools/call", {"name": "recent_sessions", "arguments": {"resume_query": "continue"}})],
        client,
    )
    assert responses[0]["result"]["isError"] is False
    assert client.calls == [("/session/recent", {"profile_id": "default", "resume_query": "continue"})]


def test_call_recent_sessions_missing_resume_query_is_rejected() -> None:
    """#187: no runtime unscoped fallback — a recent_sessions call without a
    resume_query must be rejected rather than POSTing /session/recent."""
    client = StubClient(payload={"profile_id": "default", "sessions": []})
    _, responses = run_gateway(
        [_request(8, "tools/call", {"name": "recent_sessions"})],
        client,
    )
    assert responses[0]["result"]["isError"] is True
    assert client.calls == []
    assert responses[0]["result"]["content"][0]["text"]


def test_call_recent_sessions_null_resume_query_is_rejected() -> None:
    """#187: an explicit null resume_query is still absent and must be rejected."""
    client = StubClient(payload={"profile_id": "default", "sessions": []})
    _, responses = run_gateway(
        [
            _request(
                8,
                "tools/call",
                {"name": "recent_sessions", "arguments": {"resume_query": None}},
            )
        ],
        client,
    )
    assert responses[0]["result"]["isError"] is True
    assert client.calls == []


def test_call_recent_sessions_empty_resume_query_is_rejected() -> None:
    """#187: a blank resume_query cannot anchor a scoped match and must be rejected."""
    client = StubClient(payload={"profile_id": "default", "sessions": []})
    _, responses = run_gateway(
        [
            _request(
                8,
                "tools/call",
                {"name": "recent_sessions", "arguments": {"resume_query": "   "}},
            )
        ],
        client,
    )
    assert responses[0]["result"]["isError"] is True
    assert client.calls == []


def test_call_recent_sessions_non_string_resume_query_is_rejected() -> None:
    """#187: only a genuine non-empty string may be forwarded — a non-string
    value must be rejected, never coerced to a query."""
    client = StubClient(payload={"profile_id": "default", "sessions": []})
    _, responses = run_gateway(
        [
            _request(
                8,
                "tools/call",
                {"name": "recent_sessions", "arguments": {"resume_query": 12345}},
            )
        ],
        client,
    )
    assert responses[0]["result"]["isError"] is True
    assert client.calls == []


def test_call_session_windows_maps_arguments_to_the_daemon_endpoint() -> None:
    """session_windows proxies to POST /session/windows with the wire key
    name (n_sessions -> sessions) and passes the payload through untouched."""
    payload = {
        "profile_id": "default",
        "sessions": [
            {
                "session_id": "s1",
                "window": {"first": "2026-08-20T00:00:00Z", "latest": "2026-08-20T00:01:00Z"},
                "chunk_count": 2,
                "active": True,
                "window_truncated": False,
            }
        ],
    }
    client = StubClient(payload=payload)
    _, responses = run_gateway(
        [
            _request(
                8,
                "tools/call",
                {"name": "session_windows", "arguments": {"n_sessions": 7}},
            )
        ],
        client,
    )
    assert responses[0]["result"]["isError"] is False
    text = responses[0]["result"]["content"][0]["text"]
    assert text == json.dumps(payload, ensure_ascii=False, default=str)
    assert json.loads(text) == payload
    assert client.calls == [("/session/windows", {"profile_id": "default", "sessions": 7})]


def test_call_session_windows_without_arguments_sends_profile_only() -> None:
    client = StubClient(payload={"profile_id": "default", "sessions": []})
    _, responses = run_gateway(
        [_request(8, "tools/call", {"name": "session_windows"})],
        client,
    )
    assert responses[0]["result"]["isError"] is False
    assert json.loads(responses[0]["result"]["content"][0]["text"]) == {
        "profile_id": "default",
        "sessions": [],
    }
    assert client.calls == [("/session/windows", {"profile_id": "default"})]


def test_call_session_windows_daemon_unreachable_is_structured_error() -> None:
    client = StubClient(error=DaemonUnavailableError("cannot reach http://localhost:7788"))
    _, responses = run_gateway(
        [_request(6, "tools/call", {"name": "session_windows", "arguments": {}}), _request(7, "ping")],
        client,
    )
    assert len(responses) == 2
    result = responses[0]["result"]
    assert result["isError"] is True
    assert "cannot reach" in result["content"][0]["text"]
    assert responses[1]["id"] == 7


def test_unknown_tool_is_structured_error_and_loop_survives() -> None:
    _, responses = run_gateway(
        [_request(6, "tools/call", {"name": "bogus", "arguments": {}}), _request(7, "ping")],
        StubClient(),
    )
    assert len(responses) == 2
    result = responses[0]["result"]
    assert result["isError"] is True
    assert "unknown tool" in result["content"][0]["text"]
    assert responses[1]["result"] == {}


def test_daemon_unreachable_is_structured_error_and_loop_survives() -> None:
    client = StubClient(error=DaemonUnavailableError("cannot reach http://localhost:7788"))
    _, responses = run_gateway(
        [_request(6, "tools/call", {"name": "recall", "arguments": {"query": "x"}}), _request(7, "ping")],
        client,
    )
    assert len(responses) == 2
    result = responses[0]["result"]
    assert result["isError"] is True
    assert "cannot reach" in result["content"][0]["text"]
    assert responses[1]["id"] == 7


def test_daemon_rest_error_is_structured_error() -> None:
    client = StubClient(error=DaemonRestError(422, "query too long"))
    _, responses = run_gateway(
        [_request(6, "tools/call", {"name": "remember", "arguments": {"text": "x"}})],
        client,
    )
    result = responses[0]["result"]
    assert result["isError"] is True
    assert "422" in result["content"][0]["text"]


# ---------------------------------------------------------------- robustness


def test_garbage_line_without_id_is_dropped_and_loop_survives() -> None:
    code, responses = run_gateway(
        ["this is not json", _request(8, "ping")],
        StubClient(),
    )
    assert code == 0
    assert responses == [{"jsonrpc": "2.0", "id": 8, "result": {}}]


def test_non_dict_json_line_is_dropped_without_crash() -> None:
    code, responses = run_gateway(["[1, 2, 3]", _request(8, "ping")], StubClient())
    assert code == 0
    assert responses == [{"jsonrpc": "2.0", "id": 8, "result": {}}]


def test_garbage_line_with_salvageable_id_gets_parse_error() -> None:
    _, responses = run_gateway(
        ['{"jsonrpc": "2.0", "id": 7, "method": '],
        StubClient(),
    )
    assert len(responses) == 1
    response = responses[0]
    assert response["id"] == 7
    assert response["error"]["code"] == -32700
    assert "result" not in response


def test_unknown_method_with_id_gets_method_not_found() -> None:
    _, responses = run_gateway([_request(8, "resources/list")], StubClient())
    assert responses[0]["error"]["code"] == -32601
    assert responses[0]["id"] == 8


def test_unknown_method_without_id_is_dropped_and_loop_survives() -> None:
    code, responses = run_gateway(
        [_notification("resources/list"), _request(8, "ping")],
        StubClient(),
    )
    assert code == 0
    assert responses == [{"jsonrpc": "2.0", "id": 8, "result": {}}]


def test_notifications_cancelled_is_ignored() -> None:
    code, responses = run_gateway(
        [
            _notification("notifications/cancelled", {"requestId": 1, "reason": "user"}),
            _request(8, "ping"),
        ],
        StubClient(),
    )
    assert code == 0
    assert responses == [{"jsonrpc": "2.0", "id": 8, "result": {}}]


def test_empty_lines_are_skipped() -> None:
    code, responses = run_gateway(["", "   ", _request(8, "ping")], StubClient())
    assert code == 0
    assert responses == [{"jsonrpc": "2.0", "id": 8, "result": {}}]


def test_eof_exits_cleanly() -> None:
    code, responses = run_gateway([], StubClient())
    assert code == 0
    assert responses == []


# ---------------------------------------------------------------- client seam


def test_build_client_marks_actor_mcp(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MNEMOSEED_LOCAL_BASEURL", "http://localhost:7788")
    client = server.build_client()
    assert client.actor == "mcp"
    assert client.profile_id


_DEAD_PID = 2**31 - 1


def _unwired_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, stale_record: bool) -> None:
    """A config home whose daemon endpoint cannot resolve: a record naming a
    dead pid, or no record at all."""
    monkeypatch.setattr(config_mod, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(config_mod, "CONFIG_PATH", tmp_path / "config.toml")
    monkeypatch.delenv("MNEMOSEED_LOCAL_BASEURL", raising=False)
    monkeypatch.delenv("MNEMOSEED_LOCAL_PROFILE_ID", raising=False)
    (tmp_path / "config.toml").write_text(
        'preset = "embedded"\nbaseurl = "http://127.0.0.1:8899"\n', encoding="utf-8"
    )
    if stale_record:
        endpoint.write_endpoint(
            endpoint.EndpointRecord(
                pid=_DEAD_PID,
                instance_id="gone",
                base_url="http://127.0.0.1:8899",
                started_at=1_700_000_000.0,
            )
        )


_UNWIRED_HOMES = [
    pytest.param(True, id="stale-record"),
    pytest.param(False, id="no-record"),
]


@pytest.mark.parametrize("stale_record", _UNWIRED_HOMES)
def test_build_client_with_unresolvable_endpoint_returns_a_down_client(
    stale_record: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _unwired_home(tmp_path, monkeypatch, stale_record=stale_record)
    client = server.build_client()
    assert client.actor == "mcp"
    assert client.profile_id == "default"
    assert client.base_url == "http://127.0.0.1:8899"
    with pytest.raises(DaemonUnavailableError) as excinfo:
        client.post("/memory/recall", {"query": "x"})
    message = str(excinfo.value)
    assert "mnemoseed-local up" in message
    assert "endpoint" in message
    with pytest.raises(DaemonUnavailableError) as got:
        client.get("/healthz")
    assert "mnemoseed-local up" in str(got.value)


def _mcp_cli_roundtrip(monkeypatch: pytest.MonkeyPatch) -> tuple[int, list[dict[str, Any]]]:
    lines = [
        _request(1, "initialize", {"protocolVersion": "2024-11-05", "capabilities": {}}),
        _request(2, "tools/list"),
        _request(3, "tools/call", {"name": "recall", "arguments": {"query": "x"}}),
    ]
    stdin = io.StringIO("".join(line + "\n" for line in lines))
    stdout = io.StringIO()
    monkeypatch.setattr(sys, "stdin", stdin)
    monkeypatch.setattr(sys, "stdout", stdout)
    code = cli.main(["mcp"])
    return code, [json.loads(raw) for raw in stdout.getvalue().splitlines() if raw.strip()]


def _assert_unavailable_handshake(code: int, responses: list[dict[str, Any]]) -> None:
    assert code == 0
    assert [response["id"] for response in responses] == [1, 2, 3]
    assert responses[0]["result"]["serverInfo"]["name"] == "mnemoseed-local"
    assert len(responses[1]["result"]["tools"]) == len(server.TOOLS)
    failure = responses[2]["result"]
    assert failure["isError"] is True
    assert failure["entry_failure"]["kind"] == "entry_unavailable"
    assert "mnemoseed-local up" in failure["content"][0]["text"]


def _write_stale_record(tmp_path: Path, kind: str) -> None:
    if kind == "corrupt-json":
        (tmp_path / "endpoint.json").write_text("{not-json", encoding="utf-8")
        return
    if kind == "not-a-record":
        (tmp_path / "endpoint.json").write_text("{}", encoding="utf-8")
        return
    from _ports import LOOPBACK_HOST, unused_loopback_port

    endpoint.write_endpoint(
        endpoint.EndpointRecord(
            pid=os.getpid(),
            instance_id="nothing-serves-this",
            base_url=f"http://{LOOPBACK_HOST}:{unused_loopback_port()}",
            started_at=1_700_000_000.0,
        )
    )


@pytest.mark.parametrize("stale_record", _UNWIRED_HOMES)
def test_cli_mcp_serves_the_handshake_and_reports_calls_unavailable(
    stale_record: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _unwired_home(tmp_path, monkeypatch, stale_record=stale_record)
    code, responses = _mcp_cli_roundtrip(monkeypatch)
    _assert_unavailable_handshake(code, responses)


@pytest.mark.parametrize(
    "kind",
    [
        pytest.param("corrupt-json", id="corrupt-json"),
        pytest.param("not-a-record", id="not-a-record"),
        pytest.param("verification-failure", id="verification-failure"),
    ],
)
def test_cli_mcp_serves_the_handshake_when_the_record_fails_beyond_liveness(
    kind: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _unwired_home(tmp_path, monkeypatch, stale_record=False)
    _write_stale_record(tmp_path, kind)
    code, responses = _mcp_cli_roundtrip(monkeypatch)
    _assert_unavailable_handshake(code, responses)


def test_cli_mcp_survives_a_plain_stale_endpoint_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _unwired_home(tmp_path, monkeypatch, stale_record=False)

    def _mismatch(requested: str, **kwargs: Any) -> str:
        raise endpoint.StaleEndpointError(
            "endpoint instance mismatch at http://127.0.0.1:8899/healthz: record 'a', served 'b'"
        )

    monkeypatch.setattr(endpoint, "resolve", _mismatch)
    code, responses = _mcp_cli_roundtrip(monkeypatch)
    _assert_unavailable_handshake(code, responses)
    assert "instance mismatch" in responses[2]["result"]["content"][0]["text"]


def test_build_client_unavailable_honours_the_profile_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _unwired_home(tmp_path, monkeypatch, stale_record=True)
    monkeypatch.setenv("MNEMOSEED_LOCAL_PROFILE_ID", "work")
    client = server.build_client()
    assert client.profile_id == "work"


def test_gateway_call_with_the_disabled_marker_points_at_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _unwired_home(tmp_path, monkeypatch, stale_record=True)
    (tmp_path / "daemon.off").write_text("", encoding="utf-8")
    stdin = io.StringIO(_request(1, "tools/call", {"name": "recall", "arguments": {"query": "x"}}) + "\n")
    stdout = io.StringIO()
    code = server.serve(stdin=stdin, stdout=stdout)
    assert code == 0
    responses = [json.loads(raw) for raw in stdout.getvalue().splitlines() if raw.strip()]
    failure = responses[0]["result"]
    assert failure["isError"] is True
    assert failure["entry_failure"]["kind"] == "entry_unavailable"
    text = failure["content"][0]["text"]
    assert "mnemoseed-local on" in text
    assert "mnemoseed-local up" not in text


# ---------------------------------------------------------------- CLI wiring


def test_cli_mcp_verb_runs_the_stdio_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    client = StubClient(payload={"memory": {"entries": []}})
    monkeypatch.setattr(server, "build_client", lambda args=None: client)
    stdin = io.StringIO(_request(1, "initialize") + "\n")
    stdout = io.StringIO()
    monkeypatch.setattr(sys, "stdin", stdin)
    monkeypatch.setattr(sys, "stdout", stdout)
    code = cli.main(["mcp"])
    assert code == 0
    responses = [json.loads(line) for line in stdout.getvalue().splitlines()]
    assert len(responses) == 1
    assert responses[0]["result"]["serverInfo"]["name"] == "mnemoseed-local"


# ---------------------------------------------------------------- stdio lane encoding (live finding)


def test_serve_forces_utf8_and_untranslated_newlines_on_stdio_lanes() -> None:
    """Live finding (2026-08-18 go-live smoke): on a host whose stdio locale is
    not UTF-8 (Windows cp936), the gateway wrote responses in the host
    codepage — any non-ASCII payload (Chinese memory text, em-dash in a
    description) arrived MOJIBAKE'd, and the tools/list handshake itself broke
    the client's UTF-8 decode. The gateway must force UTF-8 + untranslated \\n
    on BOTH lanes regardless of the host locale."""
    raw_in = io.BytesIO((_request(1, "tools/list") + "\n").encode("utf-8"))
    raw_out = io.BytesIO()
    # stand-ins for host-locale pipe streams (cp936: the zh-CN Windows trap)
    stdin = io.TextIOWrapper(raw_in, encoding="cp936")
    stdout = io.TextIOWrapper(raw_out, encoding="cp936", newline="")
    code = server.serve(stdin=stdin, stdout=stdout, client=StubClient())
    assert code == 0
    stdout.flush()
    wire = raw_out.getvalue()
    assert b"\r\n" not in wire  # no CRLF translation on the wire
    text = wire.decode("utf-8")  # the whole frame decodes as UTF-8
    assert "—" in text  # the B2 em-dash survives (mojibake would have died on decode)


# ---------------------------------------------------------------- typed entry failure


def _call_result(
    client: StubClient, name: str = "recall", arguments: dict[str, Any] | None = None
) -> dict[str, Any]:
    _, responses = run_gateway(
        [_request(1, "tools/call", {"name": name, "arguments": arguments or {"query": "x"}})],
        client,
    )
    return responses[0]["result"]


def test_entry_failure_vocabulary_is_immutable_and_complete() -> None:
    assert isinstance(server.ENTRY_FAILURE_KINDS, frozenset)
    assert server.ENTRY_FAILURE_KINDS == frozenset(
        {"entry_unavailable", "auth_refused", "result_not_delivered", "tool_error"}
    )
    assert "capability_absent" not in server.ENTRY_FAILURE_KINDS
    assert "index_unavailable" not in server.ENTRY_FAILURE_KINDS
    with pytest.raises(AttributeError):
        server.ENTRY_FAILURE_KINDS.add("capability_absent")  # type: ignore[attr-defined]


def test_entry_error_result_is_additive_verbatim_and_json_serializable() -> None:
    observed = "2026-11-18T10:11:12.000Z"
    result = server.entry_error_result(
        "result_not_delivered",
        "daemon error: HTTP 422",
        observed_at=observed,
        alternate=server.STDIO_ALTERNATE,
    )
    assert result["isError"] is True
    assert result["content"] == [{"type": "text", "text": "daemon error: HTTP 422"}]
    failure = result["entry_failure"]
    assert failure["kind"] == "result_not_delivered"
    assert failure["observed_at"] == observed
    assert failure["alternate"] == server.STDIO_ALTERNATE
    assert failure["retry_policy"]
    assert json.loads(json.dumps(result)) == result


def test_entry_error_result_rejects_an_unknown_kind() -> None:
    with pytest.raises(ValueError):
        server.entry_error_result("capability_absent", "x", observed_at="2026-11-18T10:11:12Z", alternate="y")


def test_entry_error_result_rejects_a_non_iso_observed_at() -> None:
    with pytest.raises(ValueError):
        server.entry_error_result("entry_unavailable", "x", observed_at="not-a-date", alternate="y")


@pytest.mark.parametrize(
    ("error", "name", "arguments", "kind", "reason"),
    [
        (
            DaemonUnavailableError("cannot reach http://localhost:7788"),
            "recall",
            {"query": "x"},
            "entry_unavailable",
            "daemon error: cannot reach http://localhost:7788",
        ),
        (
            DaemonRestError(401, "daemon credential required"),
            "recall",
            {"query": "x"},
            "auth_refused",
            DAEMON_AUTH_HINT,
        ),
        (
            DaemonRestError(422, "query too long"),
            "remember",
            {"text": "x"},
            "result_not_delivered",
            "daemon error: HTTP 422: query too long",
        ),
        (
            RuntimeError("boom"),
            "recall",
            {"query": "x"},
            "tool_error",
            "tool 'recall' failed: boom",
        ),
    ],
)
def test_each_failure_shape_maps_to_exactly_one_kind(
    error: Exception, name: str, arguments: dict[str, Any], kind: str, reason: str
) -> None:
    result = _call_result(StubClient(error=error), name, arguments)
    assert result["isError"] is True
    assert result["content"][0]["text"] == reason
    failure = result["entry_failure"]
    assert failure["kind"] == kind
    datetime.fromisoformat(failure["observed_at"])
    if kind == "entry_unavailable":
        assert failure["alternate"] == "stdio gateway: mnemoseed-local mcp"
    if kind == "auth_refused":
        assert "credential" in failure["alternate"] and "MNEMOSEED_LOCAL_HOME" in failure["alternate"]


@pytest.mark.parametrize(
    ("name", "arguments", "prefix"),
    [
        ("capture", {}, "capture requires"),
        ("recent_sessions", {}, "recent_sessions requires"),
        ("bogus", {}, "unknown tool:"),
    ],
)
def test_validation_errors_keep_verbatim_reason_without_entry_failure(
    name: str, arguments: dict[str, Any], prefix: str
) -> None:
    result = _call_result(StubClient(), name, arguments)
    assert result["isError"] is True
    assert result["content"][0]["text"].startswith(prefix)
    assert "entry_failure" not in result


def test_entry_failure_reason_never_uses_a_validation_prefix() -> None:
    prefixes = ("capture requires", "recent_sessions requires", "unknown tool:")
    errors = [
        DaemonUnavailableError("cannot reach x"),
        DaemonRestError(401, "refused"),
        DaemonRestError(422, "bad"),
        RuntimeError("boom"),
    ]
    for error in errors:
        result = _call_result(StubClient(error=error))
        assert result["entry_failure"]["kind"] in server.ENTRY_FAILURE_KINDS
        assert not result["content"][0]["text"].startswith(prefixes)
