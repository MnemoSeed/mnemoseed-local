"""mnemoseed-local CLI entry point (A2 MVP).

Verbs: init / up / on / off / status / doctor / recall / remember / import /
dream (--once, status) / forget / profile (create | list | archive | unarchive) /
config (get | set | rollback | repair-dream-route) / credential (rotate) / uninstall (--purge) /
hook (install | uninstall | status) / host (install | uninstall | status) /
project (bind | run) / migrate / maintain (--status | --compact | --prune) /
mcp (MCP stdio gateway) / instructions (--surface).
Local loopback by default;
every state-changing verb talks to the daemon REST (FR-7.12); no
identity/accounts in the local MVP.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib
import json
import os
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

import mnemoseed_local.config as config_module
from mnemoseed_local import __version__, endpoint
from mnemoseed_local.config import (
    ROLE_ROUTE_REQUIRED_MESSAGE,
    Config,
    ConfigError,
    RoleLLMConfig,
    default_config_toml,
    load_config,
)
from mnemoseed_local.daemon.observability import (
    ANCHOR_STATUS_REVERIFIED,
    CAPTURE_EVIDENCE_NONE,
    CAPTURE_EVIDENCE_REVERIFIED,
    CAPTURE_EVIDENCE_STALE,
    CAPTURE_EVIDENCE_UNKNOWN,
    MEMORY_DIAGNOSIS_CAPTURE_STALE,
    MEMORY_DIAGNOSIS_DAEMON_DOWN,
    MEMORY_DIAGNOSIS_INDEX_UNAVAILABLE,
    MEMORY_DIAGNOSIS_RESULT_NOT_DELIVERED,
    OBSERVATION_OBSERVED,
    CaptureEvidenceStatus,
    MemoryEntryDiagnosis,
    SinceBootObservation,
    capture_evidence_status,
    memory_entry_diagnosis,
    since_boot_observation,
    unreadable_capture_evidence,
)
from mnemoseed_local.dream.readiness import OLLAMA_DEFAULT_BASE_URL, models_contain
from mnemoseed_local.hosts.common.config import ConfigParseError
from mnemoseed_local.hosts.install import (
    ADAPTER_MODULES,
    detect_installed_hosts,
    uninstall_command,
)
from mnemoseed_local.mcp_gateway import instructions
from mnemoseed_local.mcp_gateway.reliable_client import DAEMON_AUTH_HINT, DAEMON_DOWN_HINT
from mnemoseed_local.rest_client import DaemonClient, DaemonRestError, DaemonUnavailableError

if TYPE_CHECKING:
    from mnemoseed_local.daemon.observability import RefinementStatus
    from mnemoseed_local.storage.maintenance import (
        MaintenanceMeasure,
        MaintenanceResult,
        MaintenanceState,
    )
    from mnemoseed_local.storage.migrate import MigrationPlan, MigrationReport

#: The status the daemon answers a caller without a valid credential.
_HTTP_UNAUTHORIZED = 401

#: Default profile at the application boundary (no identity in the local MVP).
DEFAULT_PROFILE = "default"

#: The console settings page: the write path for a dream route (init next
#: steps, the up summary and the doctor advisories share the pointer).
CONSOLE_CONFIG_URL = "http://localhost:7788/#/config"


def _absent_route_advisory(role: str, *, dreams_deferred: bool) -> str:
    """Shared copy for a missing route: every dream surface answers the same
    way instead of inventing per-command wording."""
    consequence = "dreams deferred" if dreams_deferred else "check skipped"
    return f"no {role} route configured; {consequence} — bind a model in the console ({CONSOLE_CONFIG_URL})"


def _route_summary_line(route: RoleLLMConfig) -> str:
    """The one-line route summary for the up banner."""
    base_url = route.params.get("base_url")
    if base_url is None and route.driver == "ollama":
        base_url = OLLAMA_DEFAULT_BASE_URL
    summary = f"dream route: {route.driver}/{route.model}"
    return f"{summary} @ {base_url}" if base_url else summary


#: Host config the MCP-injection doctor check inspects (B2.12): an
#: ``mcp.mnemoseed`` entry here means opencode was told about our MCP server.
OPENCODE_CONFIG_PATH = Path.home() / ".config" / "opencode" / "opencode.json"

#: Doctor ctx-window check (design/01 §4.8): the generation margin assumed when
#: the dream route does not configure ``num_predict``.
DREAM_MARGIN_TOKENS_DEFAULT = 2048

#: Install-time setup modes: the selection maps onto the two existing config
#: keys (the legacy auto-dream switch and the auto-recall gate). No new keys,
#: no new runtime subsystem; an existing config is never rewritten.
SETUP_CAPTURE_RECALL = "capture-recall"
SETUP_REFINEMENT = "refinement"
SETUP_MODES: tuple[str, ...] = (SETUP_CAPTURE_RECALL, SETUP_REFINEMENT)

#: Appended to the default template by a mode setup: both keys already exist;
#: the block pins them explicitly so the posture survives template edits.
_SETUP_MODE_BLOCK = """

# Setup-mode posture (capture-recall or refinement): capture, local embeddings
# and recall run with the legacy dream schedule held off; refinement v2 is a
# design proposal only (docs/zh/design/11-refinement-v2.md).
[dream]
auto_trigger = false

[capture]
auto_recall = true
"""

#: The status every refinement-mode setup prints verbatim.
_REFINEMENT_STATUS = (
    "refinement v2 is not yet accepted or available "
    "(design proposal only: docs/zh/design/11-refinement-v2.md)"
)


def cmd_init(args: argparse.Namespace) -> int:
    if config_module.CONFIG_PATH.exists():
        if args.mode is None:
            if not args.force:
                print(f"config already exists: {config_module.CONFIG_PATH} (use --force to overwrite)")
                return 1
            config_module.CONFIG_PATH.write_text(default_config_toml(), encoding="utf-8")
            _print_init_done()
            _print_legacy_next_steps()
            return 0
        if args.force:
            print(
                "error: a --mode setup never overwrites an existing config; "
                "re-run without --force to report on it"
            )
            return 1
        return _init_mode_on_existing(args.mode)
    if args.mode is None:
        config_module.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        config_module.CONFIG_PATH.write_text(default_config_toml(), encoding="utf-8")
        _print_init_done()
        _print_legacy_next_steps()
        return 0
    return _init_mode_fresh(args.mode)


def _print_init_done() -> None:
    print(f"initialized {config_module.CONFIG_DIR}")
    print(f"config: {config_module.CONFIG_PATH}")


def _print_legacy_next_steps() -> None:
    # Guidance only — the CLI never pulls a model; the wizard is the bind path
    # (there is no factory dream route to pull for).
    print("next steps:")
    print("  1. mnemoseed-local doctor   (self-check incl. hardware tier)")
    print(f"  2. bind a dream model in the console: {CONSOLE_CONFIG_URL}   (dreams deferred until bound)")
    print("  3. mnemoseed-local up")


def _init_mode_fresh(mode: str) -> int:
    config_module.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    config_module.CONFIG_PATH.write_text(default_config_toml() + _SETUP_MODE_BLOCK, encoding="utf-8")
    _print_init_done()
    print(f"mode: {mode}")
    if mode == SETUP_REFINEMENT:
        print(f"  {_REFINEMENT_STATUS}")
        print("  the setup holds the capture-recall posture so the legacy auto dream stays off")
    print("  dream.auto_trigger = false   (legacy dream schedule off)")
    print("  capture.auto_recall = true   (mid-session auto recall on)")
    _print_embedder_readiness()
    print("next steps:")
    print("  1. mnemoseed-local doctor   (self-check incl. hardware tier)")
    print("  2. mnemoseed-local up")
    return 0


def _init_mode_on_existing(mode: str) -> int:
    try:
        config = load_config()
    except ValueError as exc:
        print(f"error: the existing config could not be loaded: {exc}")
        hint = _legacy_route_migration_hint(exc)
        if hint is not None:
            print(hint)
        print("the setup changed nothing; fix the file and re-run")
        return 1
    print(f"config: {config_module.CONFIG_PATH}")
    print(f"current posture: {_posture(config)}")
    if mode == SETUP_REFINEMENT:
        print(f"note: {_REFINEMENT_STATUS}")
        print("the setup never rewrites an existing config and did not change the legacy auto dream state")
        _print_embedder_readiness()
        return 0
    print("mode capture-recall requests: dream.auto_trigger = false, capture.auto_recall = true")
    conflicts = _capture_recall_conflicts(config)
    if not conflicts:
        print("the capture-recall posture is already in effect; nothing was changed")
        _print_embedder_readiness()
        return 0
    print("conflicts (the setup never rewrites an existing config; convert by hand):")
    for conflict in conflicts:
        print(f"  {conflict}")
    print(
        "if you intended the legacy auto dream, keep it - "
        "refinement v2 (its successor) is design-only and not yet available"
    )
    _print_embedder_readiness()
    return 1


def _is_explicit(config: Config, table: str, key: str) -> bool:
    entry = config.raw.get(table)
    return isinstance(entry, dict) and key in entry


def _posture(config: Config) -> str:
    dream_prov = "explicit" if _is_explicit(config, "dream", "auto_trigger") else "default"
    capture_prov = "explicit" if _is_explicit(config, "capture", "auto_recall") else "default"
    return (
        f"dream.auto_trigger = {str(config.dream.auto_trigger).lower()} ({dream_prov}), "
        f"capture.auto_recall = {str(config.capture.auto_recall).lower()} ({capture_prov})"
    )


def _capture_recall_conflicts(config: Config) -> list[str]:
    conflicts: list[str] = []
    if config.dream.auto_trigger:
        provenance = (
            "explicit" if _is_explicit(config, "dream", "auto_trigger") else "not set; the runtime default"
        )
        conflicts.append(
            f"dream.auto_trigger = true ({provenance}) - "
            "to convert: mnemoseed-local config set dream.auto_trigger false"
        )
    if not config.capture.auto_recall:
        conflicts.append(
            "capture.auto_recall = false (explicit) - "
            "to convert: mnemoseed-local config set capture.auto_recall true"
        )
    return conflicts


def _legacy_route_migration_hint(exc: ValueError) -> str | None:
    """The explicit repair line for a legacy incomplete role, or None."""
    if not isinstance(exc, ConfigError):
        return None
    if not exc.key.startswith("dream.llm.") or ROLE_ROUTE_REQUIRED_MESSAGE not in str(exc):
        return None
    return (
        f"{exc} (an incomplete dream route from an older install)\n"
        "repair it with one command (no daemon needed):\n"
        "  mnemoseed-local config repair-dream-route --driver YOUR_DRIVER --model YOUR_MODEL_ID\n"
        "pick values from the provider catalog; the command writes both keys and re-checks boot"
    )


def _print_embedder_readiness() -> None:
    try:
        config = load_config()
    except ValueError as exc:
        print(f"embedding readiness: failed - the config could not be loaded: {exc}")
        hint = _legacy_route_migration_hint(exc)
        if hint is not None:
            print(hint)
        return
    state, detail = _embedder_readiness(config)
    print(f"embedding readiness: {state} - {detail}")


def _embedder_readiness(config: Config) -> tuple[str, str]:
    """Probe the configured embed layer's local resources without downloading.

    The bge-m3 driver owns the artifact paths and the resume-marker semantics,
    so the probe reads both from the driver instance and can never drift from
    what the first daemon boot will fetch. One probe failure fails the report.
    """
    from mnemoseed_local.storage.drivers.bge_m3_onnx import BgeM3OnnxEmbedder

    try:
        instances = config.layer_instances("embed")
    except ConfigError as exc:
        return "failed", _legacy_route_migration_hint(exc) or str(exc)
    state = "ready"
    details: list[str] = []
    for instance in instances.values():
        if instance.driver != "bge_m3_onnx":
            state = "failed"
            details.append(
                f"embed instance {instance.name!r} runs driver {instance.driver!r}; "
                "its local resource state cannot be probed here"
            )
            continue
        try:
            embedder = BgeM3OnnxEmbedder(**instance.params)
            artifacts = (embedder._model_file, embedder._tokenizer_file, embedder._sparse_file)
            missing = [path.name for path in artifacts if not embedder._is_complete(path)]
        except (OSError, TypeError, ValueError) as exc:
            state = "failed"
            details.append(f"embed instance {instance.name!r} could not be probed: {exc}")
            continue
        target = str(embedder.model_path.parent)
        if missing:
            if state != "failed":
                state = "needs download"
            details.append(
                f"embed instance {instance.name!r}: the first `mnemoseed-local up` fetches "
                f"{', '.join(missing)} into {target}"
            )
        else:
            details.append(f"embed instance {instance.name!r}: bge-m3 onnx artifacts cached in {target}")
    return state, "; ".join(details)


def _up_locked(args: argparse.Namespace, ready_callback: Any = None) -> int:
    """Boot while the caller owns the short-lived coordination lock."""
    import inspect

    from mnemoseed_local.daemon.runner import run_server
    from mnemoseed_local.daemon_state import is_disabled
    from mnemoseed_local.storage.factory import build_stores
    from mnemoseed_local.storage.ports import StorageError

    if is_disabled():
        print(
            "error: memory service is disabled (run 'mnemoseed-local on' to re-enable)",
            file=sys.stderr,
        )
        return 1
    host, port = args.host, args.port
    try:
        config = load_config()
    except ConfigError as exc:
        print(_legacy_route_migration_hint(exc) or f"error: {exc}", file=sys.stderr)
        return 1
    print(f"preset: {config.preset}")
    if config.preset == "embedded":
        print("embedded single-process daemon - all drivers in-process, zero external services")

    try:
        stores = build_stores(config)
    except StorageError as exc:
        print(f"error: storage stack failed to build: {exc}", file=sys.stderr)
        return 1
    try:
        from mnemoseed_local.configwrite.service import ConfigWriteService

        # The settings DB is primary: the route summary must describe the
        # effective config (DB wins over the file), not the pre-reconcile
        # file view. Idempotent — the daemon's own boot reconciles again.
        ConfigWriteService(config, getattr(stores, "meta", None)).reconcile_boot()
    finally:
        asyncio.run(stores.close())

    dream_route = config.llm.get("dream")
    if dream_route is None:
        print("dream route: not configured (dreams deferred)")
    else:
        print(_route_summary_line(dream_route))
        if dream_route.driver == "ollama":
            print(
                "note: Ollama readiness does not gate the memory daemon; "
                "dream work defers until the configured model is available"
            )

    config_module.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    print(f"daemon on http://{host}:{port}")
    if ready_callback is not None and "ready_callback" in inspect.signature(run_server).parameters:
        return run_server(host, port, ready_callback=ready_callback)
    result = run_server(host, port)
    if ready_callback is not None:
        ready_callback()
    return result


def cmd_up(args: argparse.Namespace) -> int:
    from mnemoseed_local.daemon_state import (
        CoordinationTimeout,
        acquire_daemon_coordination,
        is_disabled,
    )

    if is_disabled():
        print(
            "error: memory service is disabled (run 'mnemoseed-local on' to re-enable)",
            file=sys.stderr,
        )
        return 1
    try:
        lock = acquire_daemon_coordination()
    except CoordinationTimeout as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    try:
        if is_disabled():
            print(
                "error: memory service is disabled (run 'mnemoseed-local on' to re-enable)",
                file=sys.stderr,
            )
            return 1
        return _up_locked(args, lock.release)
    finally:
        lock.release()


#: The off poll waits this long for the listener to disappear; a longer drain
#: is reported honestly instead of being blocked on.
_OFF_POLL_TIMEOUT_S = 15.0
_OFF_POLL_INTERVAL_S = 0.5
#: Per-call cap for liveness probes: a half-dead daemon (accepts but never
#: answers) must not park the poll for the client's 30s timeout.
_OFF_PROBE_TIMEOUT_S = 1.0

#: What `off` reports when nothing is serving: the marker it wrote is what makes
#: the next verb admissible, so the state is reached and the verb says so. Both
#: shapes of "not running" — an absent record and an unreachable listener —
#: report this one line, because they are the same answer to the operator.
_OFF_NO_DAEMON_LINE = "daemon not running; memory service disabled"


def _probe_client(client: DaemonClient) -> DaemonClient:
    """A short-timeout copy of the client for liveness probes. Test fakes are
    plain objects that control their own timing — only real clients carry a
    settable timeout."""
    if not isinstance(client, DaemonClient):
        return client
    return replace(client, timeout=_OFF_PROBE_TIMEOUT_S)


def _daemon_reachable(client: DaemonClient) -> bool:
    """True when the daemon answers /healthz — the running signal."""
    try:
        client.get("/healthz")
        return True
    except Exception:
        return False


def _wait_for_daemon_gone(client: DaemonClient, timeout_s: float) -> bool:
    """Poll until the daemon stops answering /healthz; False on timeout."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if not _daemon_reachable(client):
            return True
        time.sleep(_OFF_POLL_INTERVAL_S)
    return False


def cmd_off(args: argparse.Namespace) -> int:
    """Stop the daemon and persist the disabled state.

    The marker is written before coordination or shutdown. The coordination
    lock then makes the final marker check and stop/start transition atomic; it
    is released after the listener is confirmed gone (or after a truthful
    timeout while the marker remains).

    The exit status is the state, not the protocol: a home with nothing
    recorded as running exits 0 with the marker written, because that is what
    `off` is asked to reach and what makes `migrate` admissible.
    """
    from mnemoseed_local.daemon_state import (
        CoordinationTimeout,
        acquire_daemon_coordination,
        is_disabled,
        set_disabled,
    )
    from mnemoseed_local.rest_client import DaemonRestError, DaemonUnavailableError, resolve_client

    already_disabled = is_disabled()
    try:
        set_disabled()
    except OSError as exc:
        print(f"error: could not write the disabled marker: {exc}", file=sys.stderr)
        return 1
    was_disabled = already_disabled
    try:
        lock = acquire_daemon_coordination()
    except CoordinationTimeout as exc:
        print(f"error: {exc}; marker remains disabled and the daemon may still be running", file=sys.stderr)
        return 1
    try:
        if was_disabled:
            print("already off: memory service is disabled")
        try:
            client = resolve_client(args)
        except endpoint.NoEndpointRecordError:
            # The home carries no record at all, so nothing is recorded as
            # running: the disabled marker is written and the daemon is not,
            # which is the state this verb exists to reach. A record that does
            # exist is a different answer — its process may read as gone, or an
            # unverifiable record may still be a daemon — so that one keeps the
            # non-zero exit.
            if not was_disabled:
                print(_OFF_NO_DAEMON_LINE)
            return 0
        except Exception as exc:
            return _client_error(exc)
        probe = _probe_client(client)
        if not is_disabled():
            # ``on`` may have acquired the transition lock after off wrote
            # the marker. Re-assert the marker while holding the lock so the
            # marker-first stop still wins this race.
            try:
                set_disabled()
            except OSError as exc:
                print(f"error: could not restore the disabled marker: {exc}", file=sys.stderr)
                return 1
        if was_disabled:
            if _daemon_reachable(probe):
                print(
                    "note: a daemon is currently running but the memory service is disabled; "
                    "it will not be restarted by 'up' (stop it manually or run 'mnemoseed-local on')"
                )
                return 1
            return 0
        try:
            try:
                client.post("/daemon/shutdown")
            except DaemonUnavailableError:
                print(_OFF_NO_DAEMON_LINE)
                return 0
            except DaemonRestError as exc:
                if exc.status == _HTTP_UNAUTHORIZED:
                    # A refused credential is not "did not accept": the daemon
                    # is reachable and simply will not take the request.
                    print(f"error: {DAEMON_AUTH_HINT}", file=sys.stderr)
                    return 1
                if _daemon_reachable(probe):
                    print(
                        "daemon is still running and did not accept the shutdown request; "
                        "stop it manually (Ctrl+C in its console, or Task Manager); "
                        "memory service disabled and stays off (run 'mnemoseed-local on' to re-enable)"
                    )
                    return 1
                print("daemon did not accept the shutdown request; memory service disabled")
                return 0
            if _wait_for_daemon_gone(probe, _OFF_POLL_TIMEOUT_S):
                print("daemon stopped; memory service disabled")
                return 0
            if _daemon_reachable(probe):
                print(
                    "daemon is still running; memory service disabled "
                    "(stop it manually, or run 'mnemoseed-local on' to re-enable)"
                )
                return 1
            print("daemon may still be shutting down; memory service disabled")
            return 1
        except Exception as exc:
            print(
                f"error: shutdown request failed: {exc}; memory service is disabled — "
                "if the daemon is still running, stop it manually",
                file=sys.stderr,
            )
            return 1
    finally:
        lock.release()


def cmd_on(args: argparse.Namespace) -> int:
    """Re-enable and start atomically with ``off``'s transition window."""
    from mnemoseed_local.daemon_state import (
        CoordinationTimeout,
        acquire_daemon_coordination,
        set_enabled,
    )
    from mnemoseed_local.rest_client import resolve_client

    try:
        lock = acquire_daemon_coordination()
    except CoordinationTimeout as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    try:
        set_enabled()
        client = None
        try:
            client = resolve_client(args)
        except endpoint.StaleEndpointError:
            pass
        except Exception as exc:
            from mnemoseed_local.daemon_state import set_disabled

            try:
                set_disabled()
            except OSError:
                pass
            return _client_error(exc)
        if client is not None and _daemon_reachable(client):
            print("already on: memory service is running")
            return 0
        result = _up_locked(args, lock.release)
        if result != 0:
            from mnemoseed_local.daemon_state import set_disabled

            set_disabled()
        return result
    finally:
        lock.release()


def _refinement_state() -> RefinementStatus | None:
    """The shared computed refinement state from the file config, or None when
    the config is unreadable. The daemon observability module owns the
    computation; one bounded live route probe decides the enabled verdict."""
    from mnemoseed_local.daemon.observability import refinement_status

    try:
        config = load_config()
    except ValueError:
        return None
    return refinement_status(
        auto_trigger=config.dream.auto_trigger,
        auto_recall=config.capture.auto_recall,
        routes=config.llm,
    )


def _capability_lines(caps: dict[str, Any]) -> list[str]:
    def is_ready(value: object) -> bool:
        return isinstance(value, dict) and bool(value.get("ready"))

    dream_value = caps.get("dream")
    dream: dict[str, Any] = dream_value if isinstance(dream_value, dict) else {}
    lines = [
        "capabilities: capture={}, recall={}, dream={}".format(
            "ready" if is_ready(caps.get("capture")) else "unavailable",
            "ready" if is_ready(caps.get("recall")) else "unavailable",
            "ready" if is_ready(dream) else "unavailable",
        )
    ]
    if not is_ready(dream) and dream.get("detail"):
        lines.append(f"dream unavailable: {dream['detail']}")
    return lines


def cmd_migrate(args: argparse.Namespace) -> int:
    """Rebuild the vector table without its five score columns (daemon off).

    Its own verb on purpose: the daemon's stop poll has a 15 s budget and a
    multi-gigabyte table rewrite does not fit in it. Nothing waits on this.

    The gate is the service's own off state, not a liveness probe: `off` writes
    the disabled marker and `up`/`on` refuse to start while it is set, so a
    daemon cannot come up underneath a rewrite. The coordination lock is held
    for the whole run so an `on` cannot start one either.
    """
    from mnemoseed_local.daemon_state import (
        CoordinationTimeout,
        acquire_daemon_coordination,
        is_disabled,
    )

    try:
        lock = acquire_daemon_coordination()
    except CoordinationTimeout as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    try:
        if not is_disabled():
            print(
                "error: the memory service is on; run 'mnemoseed-local off' first"
                " (the migration rebuilds the dataset and needs the daemon stopped)",
                file=sys.stderr,
            )
            return 1
        return _migrate_offline(args)
    finally:
        lock.release()


def _migrate_offline(args: argparse.Namespace) -> int:
    """The migration itself, with the service off and the transition locked."""
    from mnemoseed_local.config import DEFAULT_INSTANCE
    from mnemoseed_local.storage.factory import score_db_path
    from mnemoseed_local.storage.migrate import (
        SNAPSHOT_DIR_NAME,
        MigrationError,
        MigrationTargets,
        plan_migration,
        run_migration,
    )
    from mnemoseed_local.storage.ports import StorageError
    from mnemoseed_local.storage.registry import DRIVER_REGISTRIES

    try:
        config = load_config()
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    spec = config.layer_instances("vector").get(DEFAULT_INSTANCE)
    if spec is None:
        print("error: the config declares no vector instance named 'main'", file=sys.stderr)
        return 1
    try:
        vector = DRIVER_REGISTRIES["vector"].build(spec.driver, spec.params)
    except StorageError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    targets = MigrationTargets(
        vector=vector,
        score_db=score_db_path(config),
        snapshot_dir=Path(vector.uri).parent / SNAPSHOT_DIR_NAME,
    )
    try:
        plan = plan_migration(targets)
    except MigrationError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if plan.already_migrated:
        print(
            f"already migrated: {plan.vector_uri} has no score columns"
            f" (vector schema {plan.vector_schema_version}, {plan.rows} rows)"
        )
        return 0
    _print_migration_plan(plan, dry_run=args.dry_run)
    if args.dry_run:
        return 0
    try:
        report = run_migration(targets, replace_snapshot=args.replace_snapshot)
    except MigrationError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    _print_migration_report(report)
    return 0


def _print_migration_plan(plan: MigrationPlan, *, dry_run: bool) -> None:
    print(
        "migration plan (dry run; nothing was written)"
        if dry_run
        else "migration plan (the service is off; the snapshot is taken before any change)"
    )
    score_rows = "unknown" if plan.score_rows is None else f"{plan.score_rows:,}"
    snapshot_state = (
        "absent: this run takes one"
        if not plan.snapshot_present
        else (
            f"present, {plan.snapshot_rows:,} rows: replaced only with --replace-snapshot"
            if plan.snapshot_rows is not None
            else "present, row count unreadable: replaced only with --replace-snapshot"
        )
    )
    _print_migration_fields(
        (
            ("dataset:", f"{plan.vector_uri}  ({plan.rows:,} rows)"),
            ("score store:", f"{plan.score_db}  ({score_rows} rows, seed {plan.seed_state or 'none'})"),
            ("snapshot:", f"{plan.snapshot_dir}  ({snapshot_state})"),
            ("drop columns:", ", ".join(plan.drop_columns)),
            ("reclaim:", f"{plan.reclaim_bytes:,} B ({plan.rows:,} rows x 36 B)"),
            (
                "disk needed:",
                f"snapshot {plan.snapshot_bytes:,} B + rewrite {plan.rewrite_bytes:,} B"
                f" = {plan.peak_bytes:,} B worst case (about 3x the {plan.dataset_bytes:,} B dataset)",
            ),
        )
    )


def _print_migration_report(report: MigrationReport) -> None:
    from mnemoseed_local.storage.migrate import restore_instruction

    print(f"migrated: {report.vector_uri}")
    _print_migration_fields(
        (
            ("rows:", f"{report.rows:,} (unchanged)"),
            ("seeded now:", f"{report.seeded_now:,}"),
            ("carried forward:", f"{report.carried_forward:,} (already advanced in the score store)"),
            ("orphan scores:", f"{report.orphan_scores:,}"),
            ("dropped:", ", ".join(report.drop_columns)),
            ("reclaimed:", f"{report.reclaim_bytes:,} B"),
            ("dataset id:", report.dataset_id),
            ("snapshot:", str(report.snapshot_dir)),
            ("roll back:", restore_instruction(report.vector_uri, report.snapshot_dir)),
        )
    )


def _print_migration_fields(fields: tuple[tuple[str, str], ...]) -> None:
    for label, value in fields:
        print(f"  {label:<17}{value}")


# ----------------------------------------------------------- the compaction verb

#: How long the attended compaction waits for a store another writer holds.
#: Long enough to outlast a capture drain, short enough to stay a foreground verb.
_MAINTAIN_LOCK_TIMEOUT_S = 5.0


def cmd_maintain(args: argparse.Namespace) -> int:
    """Report or rewrite the dataset's physical shape.

    ``--status`` refreshes the cached snapshot from the dataset and prints it: a
    measurement is a read, so it needs neither the daemon nor a lock.
    ``--compact`` and ``--prune`` rewrite the dataset, so both take the gate
    ``migrate`` takes — the service must be off, and a liveness probe that
    cannot rule a daemon out refuses too — and each holds the daemon transition
    lock for the whole run. The two permissions differ: ``--compact`` rewrites
    fragments and keeps every version, ``--prune`` also reclaims the versions
    behind the latest one.
    """
    if args.status:
        return _maintain_status()
    return _maintain_rewrite(args, prune=bool(getattr(args, "prune", False)))


def _maintenance_target() -> tuple[Any, str] | None:
    """The vector instance's config and the dataset directory it resolves to."""
    from mnemoseed_local.config import DEFAULT_INSTANCE
    from mnemoseed_local.storage.drivers.lancedb_embedded import dataset_uri

    try:
        config = load_config()
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return None
    spec = config.layer_instances("vector").get(DEFAULT_INSTANCE)
    if spec is None:
        print("error: the config declares no vector instance named 'main'", file=sys.stderr)
        return None
    uri = spec.params.get("uri")
    return spec, dataset_uri(uri if isinstance(uri, str) else None)


def _maintenance_store(spec: Any) -> Any | None:
    """The vector driver this home is configured with, opened for maintenance."""
    from mnemoseed_local.storage.ports import StorageError
    from mnemoseed_local.storage.registry import DRIVER_REGISTRIES

    try:
        return DRIVER_REGISTRIES["vector"].build(spec.driver, spec.params)
    except StorageError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return None


def _maintain_status() -> int:
    """Print the snapshot, refreshing it from the dataset first.

    A home that has never written a chunk has nothing to measure — and asking
    the store would create the dataset it was asked about — so it says so and
    leaves the home alone.
    """
    target = _maintenance_target()
    if target is None:
        return 1
    spec, uri = target
    if not Path(uri).exists():
        print(f"maintenance state: {uri}")
        print(f"  no dataset yet: nothing has been written to {uri}")
        return 0
    store = _maintenance_store(spec)
    if store is None:
        return 1
    refresh = getattr(store, "refresh_maintenance_state", None)
    if not callable(refresh):
        print(
            f"error: the vector driver {store.info.name!r} keeps no maintenance state",
            file=sys.stderr,
        )
        return 1
    state: MaintenanceState = refresh()
    print(f"maintenance state: {store.uri}")
    _print_migration_fields(_maintenance_fields(state))
    return 0


def _maintain_rewrite(args: argparse.Namespace, *, prune: bool) -> int:
    """Rewrite the dataset, with the compaction or with the reclaim too."""
    from mnemoseed_local.daemon_state import CoordinationTimeout, acquire_daemon_coordination
    from mnemoseed_local.storage.maintenance import MaintenanceMeasure

    try:
        lock = acquire_daemon_coordination()
    except CoordinationTimeout as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    try:
        refusal = _refusal(args, prune=prune)
        if refusal is not None:
            print(f"error: {refusal}", file=sys.stderr)
            return 1
        target = _maintenance_target()
        if target is None:
            return 1
        spec, _ = target
        store = _maintenance_store(spec)
        if store is None:
            return 1
        rewrite = getattr(store, "maintain", None)
        if not callable(rewrite):
            print(
                f"error: the vector driver {store.info.name!r} cannot rewrite its dataset",
                file=sys.stderr,
            )
            return 1
        if prune:
            _print_prune_estimate(store)
        result: MaintenanceResult = rewrite(prune=prune, lock_timeout_s=_MAINTAIN_LOCK_TIMEOUT_S)
        if result.state.blocked_reason is not None:
            verb = "pruned" if prune else "compacted"
            print(
                f"error: the dataset was not {verb} ({result.state.blocked_reason})",
                file=sys.stderr,
            )
            return 1
        print(f"{'pruned' if prune else 'compacted'}: {store.uri}")
        measured = result.before or MaintenanceMeasure()
        left = result.after or MaintenanceMeasure()
        _print_migration_fields(
            (
                ("sides:", "before = the dataset as found, after = the same dataset rewritten"),
                ("fragments:", _changed(measured.live_fragments, left.live_fragments, _count)),
                ("live bytes:", _changed(measured.live_bytes, left.live_bytes, _bytes)),
                ("tombstones:", _tombstone_pair(measured, left)),
                ("versions:", _versions_line(result.state, prune=prune)),
                ("wall time:", f"{result.state.last_compact_s:.3f} s"),
            )
        )
        if not result.cached:
            print(
                "note: the maintenance snapshot could not be written, so /healthz keeps the"
                f" previous one; the {'prune' if prune else 'compaction'} itself is done",
                file=sys.stderr,
            )
        return 0
    finally:
        lock.release()


def _print_prune_estimate(store: Any) -> None:
    """What the reclaim would free, measured before anything is removed."""
    measured = store.measure_maintenance(shape_only=True)
    depth = measured.retained_versions
    reclaimable = None if depth is None else max(depth - 1, 0)
    print(f"prune: {store.uri}")
    _print_migration_fields(
        (
            ("fragments:", _count(measured.live_fragments)),
            ("live bytes:", _bytes(measured.live_bytes)),
            ("versions:", f"{_count(depth)} retained, {_count(reclaimable)} reclaimable"),
        )
    )


def _versions_line(state: MaintenanceState, *, prune: bool) -> str:
    """What happened to the version history, whichever verb ran."""
    if not prune:
        return f"{_count(state.retained_versions)} retained, none pruned"
    return (
        f"{_count(state.versions_before)} -> {_count(state.versions_after)}"
        f" ({_count(state.reclaimed_versions)} reclaimed)"
    )


def _refusal(args: argparse.Namespace, *, prune: bool) -> str | None:
    """Why the attended rewrite may not run now, or ``None`` when it may.

    Both halves fail closed. The service's own off state is the operator's
    statement that nothing is serving the dataset — the same gate ``migrate``
    takes — and the liveness probe may only ever refuse: a probe that answers,
    or one that cannot rule a daemon out, leaves the dataset untouched. Reading
    an unknown state as "no daemon" is how a rewrite lands under a live writer.
    """
    from mnemoseed_local.daemon_state import is_disabled

    verb = "prune" if prune else "compaction"
    if not is_disabled():
        return (
            "the memory service is on; run 'mnemoseed-local off' first"
            f" (the {verb} rewrites the dataset under the daemon's own writer)"
        )
    answering = _daemon_probe(args)
    if answering is True:
        return (
            "the daemon is still running; run 'mnemoseed-local off' and wait for it to stop"
            f" (the {verb} rewrites the dataset under the daemon's own writer)"
        )
    if answering is None:
        return (
            "the daemon's state could not be read, so it cannot be ruled out;"
            " run 'mnemoseed-local off' and retry"
        )
    return None


def _daemon_probe(args: argparse.Namespace) -> bool | None:
    """Whether a daemon answers ``/healthz``: ``None`` when that is unknown.

    The decision comes from the endpoint record, not from dialing: on this
    platform a closed loopback port is silently dropped and reads exactly like a
    hung daemon, so a socket cannot distinguish "nothing is there" from "it is
    too busy to answer". The record can — it is written at boot and removed on
    shutdown, and it carries the daemon's pid — which is why "nothing is
    recorded as running here" is a definite answer while a record that will not
    verify is not.
    """
    from mnemoseed_local.endpoint import NoLiveEndpointError, StaleEndpointError
    from mnemoseed_local.rest_client import resolve_client

    try:
        client = resolve_client(args)
    except NoLiveEndpointError:
        return False
    except StaleEndpointError:
        # A record exists and does not verify: the daemon may be busy, or
        # something else may be serving the address.
        return None
    except Exception:
        return None
    try:
        _probe_client(client).get("/healthz")
    except Exception:
        return None
    return True


def _changed(start: int | None, after: int | None, render: Callable[[int | None], str]) -> str:
    """One before/after pair: what the call started from, and what it left."""
    return f"{render(start)} -> {render(after)}"


def _tombstone_text(served: int | None, all_files: int | None) -> str:
    """A tombstone figure with the scope it counted, and the wider one beside it.

    The two are different questions: the served scope is what a read walks, the
    all-files scope is what the directory holds. When they differ both are
    published, because one number without its scope reads as a contradiction
    between two records of the same store.
    """
    if served is None and all_files is None:
        return "unknown"
    text = f"{_count(served)} in served fragments"
    if all_files is not None and all_files != served:
        text += f" ({_count(all_files)} in all deletion files on disk)"
    return text


def _tombstone_pair(before: MaintenanceMeasure, after: MaintenanceMeasure) -> str:
    """The served count across a rewrite, with the on-disk count beside it.

    The wider pair is only published when this run read every one of its
    figures: a side nobody could measure would otherwise render as a change.
    """
    served = (before.live_deleted_rows, after.live_deleted_rows)
    all_files = (before.deleted_rows_all_files, after.deleted_rows_all_files)
    text = f"{_count(served[0])} -> {_count(served[1])} in served fragments"
    if None not in all_files and all_files != served:
        text += f" ({_count(all_files[0])} -> {_count(all_files[1])} in all deletion files on disk)"
    return text


def _maintenance_fields(state: MaintenanceState) -> tuple[tuple[str, str], ...]:
    return (
        ("fragments:", _count(state.live_fragments)),
        ("versions:", _count(state.retained_versions)),
        ("live bytes:", _bytes(state.live_bytes)),
        ("tombstones:", _tombstone_text(state.live_deleted_rows, state.deleted_rows_all_files)),
        ("last compact:", _compact_line(state)),
        ("last prune:", _prune_line(state)),
        ("blocked:", state.blocked_reason or "none"),
        ("measured:", _utc(state.updated_at)),
    )


def _compact_line(state: MaintenanceState) -> str:
    if state.last_compact_at is None:
        return "never"
    seconds = "unknown" if state.last_compact_s is None else f"{state.last_compact_s:.3f} s"
    return f"{_utc(state.last_compact_at)} in {seconds}"


def _prune_line(state: MaintenanceState) -> str:
    if state.pruned_at is None:
        return "never"
    depth = f"{_count(state.versions_before)} -> {_count(state.versions_after)}"
    return f"{_utc(state.pruned_at)} ({depth}, {_count(state.reclaimed_versions)} reclaimed)"


def _count(value: int | None) -> str:
    return "unknown" if value is None else f"{value:,}"


def _bytes(value: int | None) -> str:
    if value is None:
        return "unknown"
    return f"{value:,} B ({value / (1024.0 * 1024.0):.1f} MiB)"


def _utc(value: float | None) -> str:
    return "never" if value is None else time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(value))


def cmd_status(args: argparse.Namespace) -> int:
    from mnemoseed_local.rest_client import resolve_client
    from mnemoseed_local.storage.dataset_identity import (
        DATASET_IDENTITY_MATCH,
        identity_line,
        measured_identity,
    )
    from mnemoseed_local.storage.score_coverage import gap_sentence, measured_coverage

    client = resolve_client(args)
    try:
        health = client.get("/healthz")
        config = client.get("/api/v1/config")["config"]
    except Exception as exc:
        return _client_error(exc)
    refinement = _refinement_state()
    if args.json:
        return _emit_json(
            {
                "health": health,
                "config": config,
                "refinement": asdict(refinement) if refinement is not None else None,
            }
        )
    gate = health.get("gate", {})
    gate_state = "ok" if gate.get("ok") else "FAIL"
    print(f"daemon: mnemoseed-local {__version__} (preset {health.get('preset', '?')}, gate {gate_state})")
    print(f"dream auto_trigger: {config['dream']['auto_trigger']}")
    dream_driver = config.get("dream", {}).get("llm", {}).get("dream", {}).get("driver")
    print(f"dream llm driver:  {dream_driver if dream_driver else 'not configured'}")
    dream_route = health.get("dream_route")
    if (
        isinstance(dream_route, dict)
        and dream_route.get("driver")
        and dream_route.get("ready") is False
        and dream_route.get("checked_at") is not None
    ):
        print("dream: paused (provider unreachable)")
    for line in _capability_lines(health.get("capabilities", {})):
        print(line)
    print(f"profile: {client.profile_id}")
    recall_path = health.get("recall", {}).get("path")
    if recall_path:
        print(f"recall: {recall_path}")
    coverage = measured_coverage(health.get("score_coverage"))
    if coverage is not None and coverage["missing"] > 0:
        print(f"score coverage: {gap_sentence(coverage)}")
    identity = measured_identity(health.get("index"))
    if identity is not None and identity != DATASET_IDENTITY_MATCH:
        print(identity_line(identity))
    if refinement is None:
        print("refinement: unknown (the config could not be loaded)")
    else:
        print(refinement.line())
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    checks: list[tuple[str, bool, str]] = []
    warnings: list[tuple[str, str]] = []
    try:
        config = load_config()
        checks.append(("config", True, f"loaded from {config.source}"))
    except ConfigError as exc:
        checks.append(("config", False, _legacy_route_migration_hint(exc) or str(exc)))
        return _doctor_report(checks)

    from mnemoseed_local.rest_client import is_loopback

    loopback = is_loopback(config.baseurl)
    checks.append(("loopback-only", loopback, config.baseurl))
    if not loopback:
        checks.append(("daemon", False, "the local MVP refuses a non-loopback baseurl at boot"))
        return _doctor_report(checks)

    checks.append(_dream_ctx_window_check(config))

    # T3b (design/01 §4.8): the isolated graph instance is mandatory. Checked
    # on the config's declared graph instances (before store resolution), so a
    # config that would boot the daemon but strand tier-3 output is reported
    # here with a fix hint, never silently.
    graph_instances = config.layer_instances("graph")
    has_isolated = "isolated" in graph_instances
    isolated_detail = (
        "isolated graph instance present"
        if has_isolated
        else "missing; add a [storage.graph.instances.isolated] table "
        "(driver = \"sqlite_graph\") or run 'mnemoseed init'"
    )
    checks.append(("isolated graph", has_isolated, isolated_detail))

    # A3 T5 (design/01 §4.8 decision 8): informational tier recommendation.
    # Config-only, so it always reports — even when the storage stack or the
    # dream llm probe would fail later in the checklist.
    checks.append(_hardware_tier_check(config))

    from mnemoseed_local.llm import LLMError, RoleRouter
    from mnemoseed_local.storage.dataset_identity import measured_identity
    from mnemoseed_local.storage.factory import build_stores
    from mnemoseed_local.storage.ports import StorageError
    from mnemoseed_local.storage.score_coverage import measured_coverage

    unregistered_profiles: list[str] = []
    coverage: dict[str, int] | None = None
    coverage_error: str | None = None
    identity: str | None = None
    try:
        stores = build_stores(config)
        checks.append(("storage", True, "all layers resolved; capability gate passed"))
        unregistered_profiles = _unregistered_profile_ids(stores)
        try:
            coverage = measured_coverage(getattr(stores, "score_coverage", None))
        except Exception as exc:
            coverage_error = str(exc) or type(exc).__name__
        identity = measured_identity(_index_block(stores))
    except StorageError as exc:
        checks.append(("storage", False, str(exc)))
        return _doctor_report(checks)
    finally:
        try:
            if "stores" in locals():
                asyncio.run(stores.close())
        except Exception:
            pass

    if coverage_error is not None:
        checks.append(("score coverage", False, f"could not be read: {coverage_error}"))
    elif coverage is not None:
        checks.append(_score_coverage_check(coverage))
    if identity is not None:
        checks.append(_dataset_identity_check(identity))

    router = RoleRouter(routes=config.llm, audit=None)
    dream_route = config.llm.get("dream")
    if dream_route is None:
        checks.append(("dream llm", True, _absent_route_advisory("dream", dreams_deferred=True)))
    else:
        try:
            llm = router.resolve("dream")
            report = llm.check()
            checks.append(("dream llm", report.ok, f"{dream_route.driver} {report.detail}"))
        except LLMError as exc:
            checks.append(("dream llm", False, str(exc)))

    # A3 T5 model-missing UX: the ollama dream route's model must be pulled.
    model_ok, model_detail = _dream_model_check(config)
    checks.append(("dream model", model_ok, model_detail))

    # B1 T3: same model-missing honesty for the verify judging seat when the
    # user opted into ensemble=verify.
    checks.append(_ensemble_verifier_check(config))

    # B1.1 (live finding Q7): the verify seat's context window must fit its
    # judging load — the check that would have caught the 16384-vs-18287 gap.
    checks.append(_verifier_ctx_window_check(config))

    stale_plugin = _stale_installed_plugin_warning()
    if stale_plugin is not None:
        warnings.append(stale_plugin)

    stale_stdio_mcp = _stale_stdio_mcp_warning(OPENCODE_CONFIG_PATH)
    if stale_stdio_mcp is not None:
        warnings.append(stale_stdio_mcp)

    # The connected signal is authenticated gateway traffic since boot: the
    # credential gate admits every request the counter sees, and the gateway is
    # the only production surface that calls as the mcp actor. A gateway that
    # called nothing while the capture hooks clearly work is the silent
    # missing-tools state, so surface it. The since-boot qualifier keeps a
    # daemon restart from crying wolf over a healthy setup whose gateway has
    # not called a tool yet.
    if _opencode_mcp_registered(OPENCODE_CONFIG_PATH):
        activity = _daemon_activity(config)
        if activity is not None:
            gateway_calls = activity.get("authenticated_actor_counts", {}).get("mcp", 0)
            if activity.get("capture_ingest_count", 0) > 0 and not gateway_calls:
                warnings.append(
                    (
                        "mcp injection",
                        "MCP server registered but the gateway has made no authenticated "
                        "call since the daemon booted - tools likely not injected into "
                        "sessions; restart opencode or re-register the 'mnemoseed' MCP server",
                    )
                )

    # B2.12 (#110): captured namespaces with no profiles-table row are how a
    # typo'd profile_id presents (an empty namespace, "fake amnesia"). The
    # implicit "default" id is exempt (#109): the conventional single-user
    # namespace needs no profiles-table row.
    if unregistered_profiles:
        warnings.append(
            (
                "unknown profiles",
                f"captured profile_ids with no profiles-table row: "
                f"{', '.join(unregistered_profiles)} - non-default namespaces may be "
                "intentional (MNEMOSEED_LOCAL_PROFILE_ID); register them with "
                "'mnemoseed-local profile create <id>'; typo'd ids present as empty memory",
            )
        )
    storage_ok = next((ok for name, ok, _ in checks if name == "storage"), False)
    dream_ready, dream_detail = next(
        ((ok, detail) for name, ok, detail in checks if name == "dream llm"),
        (False, "not configured"),
    )
    for line in _capability_lines(
        {
            "capture": {"ready": storage_ok},
            "recall": {"ready": storage_ok},
            "dream": {"ready": dream_ready, "detail": dream_detail},
        }
    ):
        print(line)
    return _doctor_report(checks, warnings)


def _index_block(stores: object) -> object:
    """The index block a storage stack reports, or ``None`` when it reports none.

    A stack that does not publish one measured nothing about its dataset, and a
    verb that fails on a read an observability surface could not answer would
    report a fault the daemon itself does not have.
    """
    try:
        return getattr(stores, "index_state", None)
    except Exception:
        return None


def _dataset_identity_check(identity: str) -> tuple[str, bool, str]:
    """The checklist row for the pairing between scores.db and the dataset.

    Anything but a match fails: an unpaired or mismatched store is a state the
    operator closes, not one the service closes on its own.
    """
    from mnemoseed_local.storage.dataset_identity import (
        DATASET_IDENTITY_MATCH,
        identity_sentence,
    )

    if identity != DATASET_IDENTITY_MATCH:
        return ("dataset identity", False, identity_sentence(identity))
    return ("dataset identity", True, "scores.db records this dataset's id")


def _score_coverage_check(coverage: dict[str, int]) -> tuple[str, bool, str]:
    """The checklist row for vector rows that have no score row.

    A gap is a failed check, not a warning: those rows rank at their decay-curve
    default instead of their recorded weight, and the recovery is an operator
    step no restart performs.
    """
    from mnemoseed_local.storage.score_coverage import gap_sentence

    if coverage["missing"] > 0:
        return ("score coverage", False, gap_sentence(coverage))
    return (
        "score coverage",
        True,
        f"{coverage['rows']} vector rows and {coverage['score_rows']} score rows, none missing",
    )


def _doctor_report(checks: list[tuple[str, bool, str]], warnings: list[tuple[str, str]] | None = None) -> int:
    failed = 0
    for name, ok, detail in checks:
        state_char = "ok" if ok else "FAIL"
        print(f"[{state_char:>4}] {name}: {detail}")
        if not ok:
            failed += 1
    for name, detail in warnings or []:
        print(f"[warn] {name}: {detail}")
    if failed:
        print(f"doctor: {failed} check(s) failed")
    else:
        print("doctor: all checks passed")
    return 1 if failed else 0


def _opencode_mcp_registered(path: Path) -> bool:
    """True when the host config registers an enabled ``mcp.mnemoseed`` entry.

    A missing/corrupt file (or a malformed entry) means the check cannot say
    anything — quiet False, never an error."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return False
    mcp = data.get("mcp") if isinstance(data, dict) else None
    entry = mcp.get("mnemoseed") if isinstance(mcp, dict) else None
    if not isinstance(entry, dict):
        return False
    return entry.get("enabled") is not False


def _stale_installed_plugin_warning() -> tuple[str, str] | None:
    """An installed plugin whose bytes differ from the shipped ones.

    A stale plugin does not error — it keeps calling the daemon the old way,
    which the credential boundary refuses. The result is silent stopped capture,
    so the doctor names it: reinstalling restores the shipped bytes (and the
    credential header they carry).
    """
    from mnemoseed_local.hosts import install as hook

    try:
        info = hook.hook_status()
    except Exception:  # noqa: BLE001 - a probe failure says nothing about the plugin
        return None
    if info.state != "differs":
        return None
    return (
        "stale plugin",
        f"the installed plugin at {info.path} differs from the shipped one; "
        "run 'mnemoseed-local hook install opencode' to reinstall it "
        "(a stale plugin's daemon calls are refused and its capture stops silently)",
    )


def _mnemoseed_mcp_entry(path: Path) -> object | None:
    """The host config's ``mnemoseed`` MCP entry, under either map shape.

    A missing, unreadable or malformed file says nothing, so it answers None
    rather than an error.
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None
    mcp = data.get("mcp") if isinstance(data, dict) else None
    if not isinstance(mcp, dict):
        return None
    entry = mcp.get("mnemoseed")
    if entry is None:
        servers = mcp.get("servers")
        entry = servers.get("mnemoseed") if isinstance(servers, dict) else None
    return entry


def _stale_stdio_mcp_warning(path: Path) -> tuple[str, str] | None:
    """An ``mnemoseed`` entry still on the factory stdio shape.

    The daemon serves the MCP tools over loopback HTTP on POST /mcp, so a
    stdio entry spawns a long-lived gateway process per host and reaches the
    same tools the slow way. The config hook rewrites the factory entry on the
    next host start; the doctor names it so a host that never reloads its
    plugins still hears about it.
    """
    entry = _mnemoseed_mcp_entry(path)
    if not isinstance(entry, dict):
        return None
    if entry.get("command") != ["mnemoseed-local", "mcp"]:
        return None
    return (
        "legacy stdio mcp entry",
        "the 'mnemoseed' MCP entry is the factory stdio shape (command "
        "['mnemoseed-local','mcp']); the daemon serves the same tools over "
        "loopback HTTP on POST /mcp - restart the host (or move the entry to "
        "the remote shape) to stop spawning a long-lived gateway process",
    )


def _observability_counters(client: DaemonClient) -> dict[str, Any] | None:
    """The daemon's since-boot observability counters; None when unobservable
    (any transport failure means unknown, never zero)."""
    try:
        return client.get("/api/v1/observability")
    except Exception:  # noqa: BLE001 - any transport failure means "unknown"
        return None


def _daemon_activity(config: Config) -> dict[str, Any] | None:
    """The daemon's since-boot observability counters; None when unreachable
    (a down daemon says nothing about MCP injection)."""
    from mnemoseed_local.credential import read_credential_or_none

    return _observability_counters(DaemonClient(base_url=config.baseurl, token=read_credential_or_none()))


def _unregistered_profile_ids(stores: Any) -> list[str]:
    """Captured profile_ids with no row in the profiles table (#110).

    The implicit "default" id is the conventionally-known namespace and is
    never reported (#109).
    """
    try:
        distinct = getattr(stores.vector, "distinct_profile_ids", None)
        if not callable(distinct):
            return []
        known = {profile.profile_id for profile in stores.meta.list_profiles()}
        known.add(DEFAULT_PROFILE)
        return sorted(set(distinct()) - known)
    except Exception:  # noqa: BLE001 - purely observational check
        return []


def _delta_budget_ceiling_tokens(config: Config) -> int:
    """Single-point read of the dream delta ceiling for the doctor check.

    The check's delta component reads the ``dream.delta_budget_ceiling_tokens``
    config key (T3a), so lowering the ceiling via configwrite makes a tight
    window pass without touching num_ctx.
    """
    return config.dream.delta_budget_ceiling_tokens


def _dream_ctx_window_check(config: Config) -> tuple[str, bool, str]:
    """Design/01 §4.8: the dream route's context window must fit the cached
    prefix, the packed delta ceiling, and the generation margin.

    An unconfigured ``num_ctx`` is only a hint; a configured one is checked
    against ``estimate_tokens(cache_prefix) + delta ceiling + margin`` and
    fails with a fix hint when the window is exceeded.
    """
    from mnemoseed_local.dream.delta import estimate_tokens
    from mnemoseed_local.dream.prompts import build_cache_prefix

    route = config.llm.get("dream")
    if route is None:
        return (
            "dream ctx window",
            True,
            _absent_route_advisory("dream", dreams_deferred=True),
        )
    # AC5 (T3a): the ctx-window check (and its num_ctx / num_predict hints) is
    # ollama-specific — num_ctx is an ollama server knob. A non-ollama route is
    # skipped: the provider's own context window is out of doctor's reach, so a
    # failure here would be a false alarm on a healthy route.
    if route.driver != "ollama":
        return (
            "dream ctx window",
            True,
            f"route driver {route.driver!r} is not ollama; ctx-window check skipped",
        )
    params = route.params
    num_ctx_raw = params.get("num_ctx")
    if num_ctx_raw is None:
        return (
            "dream ctx window",
            True,
            "num_ctx is not configured; set num_ctx under [dream.llm.dream] "
            "so doctor can verify the window fits",
        )
    try:
        num_ctx = int(num_ctx_raw)
    except TypeError, ValueError:
        return (
            "dream ctx window",
            False,
            f"num_ctx must be an integer, got {num_ctx_raw!r}",
        )
    num_predict_raw = params.get("num_predict", DREAM_MARGIN_TOKENS_DEFAULT)
    try:
        margin = int(num_predict_raw)
    except TypeError, ValueError:
        return (
            "dream ctx window",
            False,
            f"num_predict must be an integer, got {num_predict_raw!r}",
        )
    prefix_tokens = estimate_tokens(build_cache_prefix())
    ceiling = _delta_budget_ceiling_tokens(config)
    needed = prefix_tokens + ceiling + margin
    if needed <= num_ctx:
        return (
            "dream ctx window",
            True,
            f"prefix+delta+margin={needed} <= num_ctx={num_ctx}",
        )
    return (
        "dream ctx window",
        False,
        f"prefix+delta+margin={needed} > num_ctx={num_ctx}; lower the delta ceiling or raise num_ctx",
    )


def _role_model_check(config: Config, role: str) -> tuple[bool, str]:
    """The model check for one LLM role, reused by every seat.

    An ollama route compares the configured ``route.model`` against the
    server's ``GET /api/tags`` inventory (name comparison through
    ``models_contain``): a missing model fails with the pull hint and an
    unreachable server fails with a start-ollama hint — never a silent pull.
    A cloud route is probed through the driver's ``check()`` (which never
    raises): ok passes with the route surfaced, a failed probe fails with the
    provider's error. An absent route reports the advisory without probing.
    Single wording source for the dream-model and ensemble-verifier checks.
    """
    route = config.llm.get(role)
    if route is None:
        return True, _absent_route_advisory(role, dreams_deferred=False)
    from mnemoseed_local.llm import LLMError, RoleRouter

    try:
        llm = RoleRouter(routes=config.llm, audit=None).resolve(role)
    except LLMError as exc:
        return False, str(exc)
    report = llm.check()
    if route.driver == "ollama":
        if not report.ok:
            error = report.detail.get("error", "unknown error")
            return False, f"ollama server unreachable ({error}); start ollama first"
        models = [str(name) for name in (report.detail.get("models") or []) if isinstance(name, str)]
        if models_contain(models, route.model):
            return True, f"model {route.model!r} present"
        return False, f"model {route.model!r} not pulled; run: ollama pull {route.model}"
    if not report.ok:
        error = report.detail.get("error", "unknown error")
        return False, f"provider probe failed ({error})"
    return True, f"route driver {route.driver!r} probe ok; model {route.model!r} configured"


def _dream_model_check(config: Config) -> tuple[bool, str]:
    """A3 T5 (design/01 §6 Phase A3): the ollama dream route's model must be pulled.

    ``up`` calls the same helper as a pre-flight before booting the daemon.
    """
    return _role_model_check(config, "dream")


def _ensemble_verifier_check(config: Config) -> tuple[str, bool, str]:
    """B1 T3: the verify judging seat's model must be pulled when the user
    opted into verify mode.

    Dormant (ensemble off) skips. In vote mode seat B is an independent
    generator — ``dream_vote`` when configured, otherwise it falls back to the
    ``dream_verifier`` judging route (daemon ``_build_vote_llm`` — still a
    distinct model from the dream generator). Doctor validates the effective
    vote seat's model so the preflight stays consistent with the runtime
    fallback; a missing model FAILS with the pull hint while the runtime
    fallback remains the safety net."""
    if config.dream.ensemble == "off":
        return (
            "ensemble verifier",
            True,
            f"ensemble mode {config.dream.ensemble!r}; verifier model check skipped",
        )
    if config.dream.ensemble == "vote":
        vote_role = "dream_vote" if "dream_vote" in config.llm else "dream_verifier"
        ok, detail = _role_model_check(config, vote_role)
        dream_route = config.llm.get("dream")
        if ok and vote_role in config.llm and dream_route is not None:
            vote_model = config.llm[vote_role].model
            if vote_model == dream_route.model:
                return (
                    "ensemble verifier",
                    False,
                    f"vote seat model {vote_model!r} must be distinct from dream model {dream_route.model!r}",
                )
        return ("ensemble verifier", ok, detail)
    ok, detail = _role_model_check(config, "dream_verifier")
    return ("ensemble verifier", ok, detail)


def _verifier_ctx_window_check(config: Config) -> tuple[str, bool, str]:
    """B1.1: the verify judging seat's ctx window must fit its load.

    Static sanity with its assumption labeled: candidates repeat their evidence
    blocks per judge item (2026-08-18 live: 25 candidates over a 1.7k delta
    rendered an 18.3k verify prompt — nearly 11x the delta), so the formula
    double-covers the delta ceiling, and the TripleVerifier's per-run estimate
    guard is the exact instrument on top of it. Dormant (ensemble off) skips.
    In vote mode seat B is an independent generator — ``dream_vote`` when
    configured, otherwise the ``dream_verifier`` fallback (daemon
    ``_build_vote_llm``). Its window is validated against the same
    double-ceiling estimate as the verify seat so a too-small num_ctx is
    reported before the daemon would degrade.
    """
    if config.dream.ensemble == "off":
        return (
            "verifier ctx window",
            True,
            f"ensemble mode {config.dream.ensemble!r}; verifier ctx-window check skipped",
        )
    if config.dream.ensemble == "vote":
        vote_role = "dream_vote" if "dream_vote" in config.llm else "dream_verifier"
        route = config.llm.get(vote_role)
        if route is None:
            return (
                "verifier ctx window",
                True,
                _absent_route_advisory(vote_role, dreams_deferred=False),
            )
        if route.driver != "ollama":
            return (
                "verifier ctx window",
                True,
                f"route driver {route.driver!r} is not ollama; ctx-window check skipped",
            )
        num_ctx_raw = route.params.get("num_ctx")
        if num_ctx_raw is None:
            return (
                "verifier ctx window",
                True,
                f"num_ctx is not configured; set num_ctx under [dream.llm.{vote_role}] "
                "so doctor can verify the window fits",
            )
        try:
            num_ctx = int(num_ctx_raw)
        except TypeError, ValueError:
            return ("verifier ctx window", False, f"num_ctx must be an integer, got {num_ctx_raw!r}")
        from mnemoseed_local.dream.delta import estimate_tokens
        from mnemoseed_local.dream.verify import VERIFY_MARGIN_TOKENS, build_verify_prefix

        prefix_tokens = estimate_tokens(build_verify_prefix())
        ceiling = config.dream.delta_budget_ceiling_tokens
        needed = prefix_tokens + 2 * ceiling + VERIFY_MARGIN_TOKENS
        if needed <= num_ctx:
            return (
                "verifier ctx window",
                True,
                f"prefix+2x ceiling+margin={needed} <= num_ctx={num_ctx}",
            )
        return (
            "verifier ctx window",
            False,
            f"prefix+2x delta ceiling+margin={needed} > num_ctx={num_ctx}; raise "
            f"dream.llm.{vote_role} num_ctx or lower dream.delta_budget_ceiling_tokens "
            "(large extractions otherwise fall back unverified: window_exceeded)",
        )
    route = config.llm.get("dream_verifier")
    if route is None:
        return (
            "verifier ctx window",
            True,
            _absent_route_advisory("dream_verifier", dreams_deferred=False),
        )
    if route.driver != "ollama":
        return (
            "verifier ctx window",
            True,
            f"route driver {route.driver!r} is not ollama; ctx-window check skipped",
        )
    num_ctx_raw = route.params.get("num_ctx")
    if num_ctx_raw is None:
        return (
            "verifier ctx window",
            True,
            "num_ctx is not configured; set num_ctx under [dream.llm.dream_verifier] "
            "so doctor can verify the window fits",
        )
    try:
        num_ctx = int(num_ctx_raw)
    except TypeError, ValueError:
        return ("verifier ctx window", False, f"num_ctx must be an integer, got {num_ctx_raw!r}")
    from mnemoseed_local.dream.delta import estimate_tokens
    from mnemoseed_local.dream.verify import VERIFY_MARGIN_TOKENS, build_verify_prefix

    prefix_tokens = estimate_tokens(build_verify_prefix())
    ceiling = config.dream.delta_budget_ceiling_tokens
    needed = prefix_tokens + 2 * ceiling + VERIFY_MARGIN_TOKENS
    if needed <= num_ctx:
        return (
            "verifier ctx window",
            True,
            f"prefix+2x ceiling+margin={needed} <= num_ctx={num_ctx}",
        )
    return (
        "verifier ctx window",
        False,
        f"prefix+2x delta ceiling+margin={needed} > num_ctx={num_ctx}; raise "
        "dream.llm.dream_verifier num_ctx or lower dream.delta_budget_ceiling_tokens "
        "(large extractions otherwise fall back unverified: window_exceeded)",
    )


def _hardware_tier_check(config: Config) -> tuple[str, bool, str]:
    """A3 T5 (design/01 §4.8 decision 8): informational tier recommendation.

    Always ``ok=True``: a recommended/current tier mismatch is a hint, never a
    failure. The detail format is a pinned machine-readable contract — the
    install script extracts the recommended tier from this exact line.
    """
    from mnemoseed_local import hardware

    vram_gb = hardware.probe_max_vram_gb()
    ram_gb = hardware.probe_ram_gb()
    tier = hardware.recommended_tier(vram_gb, ram_gb)
    detail = (
        f'recommended tier "{tier}" (vram={int(vram_gb)}GB, ram={int(ram_gb or 0.0)}GB); '
        f'current tier "{config.dream.hardware_tier}"'
    )
    return ("hardware tier", True, detail)


def cmd_recall(args: argparse.Namespace) -> int:
    from mnemoseed_local.rest_client import resolve_client

    try:
        client = resolve_client(args)
        body = client.post(
            "/memory/recall",
            {
                "profile_id": client.profile_id,
                "query": args.query,
                **({"top_k": args.top_k} if args.top_k is not None else {}),
            },
        )
    except Exception as exc:
        return _client_error(exc)
    if args.json:
        return _emit_json(body)
    memory = body.get("memory", {})
    for entry in memory.get("entries", []):
        kind = entry.get("kind")
        score = entry.get("score")
        flags = ",".join(entry.get("flags", []))
        suffix = f" [{flags}]" if flags else ""
        print(f"[{kind}] ({score:.2f}) {entry.get('text')}{suffix}")
    coverage = memory.get("coverage", {})
    if coverage:
        print(
            f"coverage: vector_hits={coverage.get('vector_hits')} "
            f"graph_hits={coverage.get('graph_hits')} "
            f"profile_chunks={coverage.get('profile_chunks')}"
        )
    return 0


def cmd_remember(args: argparse.Namespace) -> int:
    from mnemoseed_local.rest_client import resolve_client

    try:
        client = resolve_client(args)
        body = client.post(
            "/memory/remember",
            {"profile_id": client.profile_id, "text": args.text},
        )
    except Exception as exc:
        return _client_error(exc)
    if args.json:
        return _emit_json(body)
    print(f"remembered: {body.get('outcome')} (chunk {body.get('chunk_id')})")
    return 0


def cmd_dream(args: argparse.Namespace) -> int:
    from mnemoseed_local.rest_client import resolve_client

    try:
        client = resolve_client(args)
        if getattr(args, "dream_command", None) == "status":
            body = client.post("/memory/dream_status", {"profile_id": client.profile_id})
        else:
            body = client.post("/memory/dream_once", {"profile_id": client.profile_id})
    except Exception as exc:
        return _client_error(exc)
    if args.json:
        return _emit_json(body)
    if getattr(args, "dream_command", None) == "status":
        print(f"state: {body.get('state')}")
        print(f"pending_queue: {body.get('pending_queue')}")
        print(f"pending_manual: {body.get('pending_manual')}")
        pool = body.get("pool") or {}
        if pool:
            print(f"pool: {pool.get('balance')} / {pool.get('threshold')} pts")
        watermark = body.get("watermark")
        if watermark:
            print(f"digested turns: {watermark.get('start')}..{watermark.get('end')}")
        elif "watermark" in body:
            print("digested turns: none yet")
        history = body.get("history") or {}
        if history:
            failures = history.get("extract_failures") or {}
            failure_text = ", ".join(f"{k}={v}" for k, v in sorted(failures.items())) or "none"
            print(f"dreams committed: {history.get('committed_runs', 0)}")
            last = history.get("last_commit_at")
            print(f"last dream: {last if last else 'never'}")
            print(f"extraction failures: {failure_text}")
    else:
        print(f"launched: {body.get('launched')}")
        if body.get("reason") is not None:
            print(f"reason: {body['reason']}")
        print(f"state: {body.get('state')}")
    return 0


def cmd_forget(args: argparse.Namespace) -> int:
    from mnemoseed_local.rest_client import resolve_client

    body: dict[str, Any] = {"profile_id": None}
    if args.kind == "chunk":
        body["chunk_id"] = args.target
    elif args.kind == "entity":
        body["entity"] = args.target
    else:
        body["node_id"] = args.target
    try:
        client = resolve_client(args)
        body["profile_id"] = client.profile_id
        payload = client.post("/memory/forget_this", body)
    except Exception as exc:
        return _client_error(exc)
    if args.json:
        return _emit_json(payload)
    removed = payload.get("removed", {})
    print(f"forgotten: {len(removed.get('chunks', []))} chunk(s), {len(removed.get('nodes', []))} node(s)")
    return 0


def _task_script_paths() -> tuple[Path, Path] | None:
    """Locate the packaged task helper and bootstrap for source and wheel installs."""
    source_root = Path(__file__).resolve().parents[2] / "scripts"
    task = source_root / "windows-logon-task.ps1"
    bootstrap = source_root / "windows-logon.ps1"
    if task.is_file() and bootstrap.is_file():
        return task, bootstrap
    try:
        from importlib.resources import files

        packaged = files("mnemoseed_local").joinpath("windows")
        task_path = Path(str(packaged / "windows-logon-task.ps1"))
        bootstrap_path = Path(str(packaged / "windows-logon.ps1"))
        if task_path.is_file() and bootstrap_path.is_file():
            return task_path, bootstrap_path
    except ImportError, OSError, TypeError:
        pass
    return None


def cmd_credential(args: argparse.Namespace) -> int:
    """Daemon-credential lifecycle (no HTTP route: the file is the authority).

    ``rotate`` writes a fresh credential into the config home. The daemon
    resolves it per request, so the new value is live immediately; a request
    that raced the write is refused once and succeeds on the next one.
    """
    from mnemoseed_local.credential import DaemonCredentialError, credential_path, rotate_credential
    from mnemoseed_local.secrets.store import SecretsError

    if args.credential_command != "rotate":
        print(f"error: unknown credential command {args.credential_command!r}", file=sys.stderr)
        return 2
    try:
        rotate_credential()
    except (DaemonCredentialError, SecretsError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"daemon credential rotated: {credential_path(config_module.CONFIG_DIR)}")
    print("every client holding the previous credential is refused until it restarts")
    return 0


#: The package removal is never performed (or claimed performed) by this CLI:
#: the exact command is the printed final step.
PACKAGE_REMOVAL_COMMAND = "uv tool uninstall mnemoseed-local"

_PACKAGE_HANDOFF = (
    "final step (not run by this command; the package is never uninstalled here):\n"
    f"  {PACKAGE_REMOVAL_COMMAND}"
)

_PURGE_PROMPT = "proceed with the removals listed above? [y/N] "


def cmd_uninstall(args: argparse.Namespace) -> int:
    """Remove the local install: the owned Windows logon task or Unix autostart
    registration always, then — only with ``--purge``, explicit and confirmed —
    the detected host adapters and the data home. Without ``--purge`` everything
    is kept and the exact per-host removal commands are printed as next steps.
    The package itself is never removed here: its exact command is the printed
    final step."""
    import subprocess

    if sys.platform == "win32":
        scripts = _task_script_paths()
        if scripts is None:
            print("error: MnemoSeed logon task helper is unavailable in this installation", file=sys.stderr)
            return 1
        task_script, bootstrap_script = scripts
        try:
            result = subprocess.run(
                [
                    "pwsh",
                    "-NoLogo",
                    "-NoProfile",
                    "-NonInteractive",
                    "-File",
                    str(task_script),
                    "-TaskName",
                    "MnemoSeedLocalDaemon",
                    "-BootstrapSource",
                    str(bootstrap_script),
                    "-Uninstall",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
        except OSError as exc:
            print(f"error: could not inspect the MnemoSeed logon task: {exc}", file=sys.stderr)
            return 1
        if result.stdout:
            print(result.stdout.rstrip())
        if result.returncode != 0:
            print(result.stderr.rstrip(), file=sys.stderr)
            return result.returncode
    elif sys.platform in ("linux", "darwin"):
        from mnemoseed_local.unix_autostart import remove_unix_autostart

        autostart_rc = remove_unix_autostart()
        if autostart_rc != 0:
            return autostart_rc
    detected = detect_installed_hosts()
    if args.purge:
        return _uninstall_purge(args, detected)
    return _uninstall_keep_data(detected)


def _uninstall_keep_data(detected: tuple[str, ...]) -> int:
    """The default path: every byte of data is kept, the detected adapters are
    reported with their exact removal commands."""
    if detected:
        print("host adapters detected - remove each with:")
        for host in detected:
            print(f"  {uninstall_command(host)}")
    else:
        print("no host adapters detected")
    if not config_module.CONFIG_DIR.exists():
        print("no mnemoseed-local data directory; nothing to uninstall")
        print(_PACKAGE_HANDOFF)
        return 0
    print(f"data dir: {config_module.CONFIG_DIR}")
    print("run `mnemoseed-local uninstall --purge` to also delete the data files")
    print(_PACKAGE_HANDOFF)
    return 0


def _uninstall_purge(args: argparse.Namespace, detected: tuple[str, ...]) -> int:
    """Confirmed removal of the detected host adapters, then the data home.
    The path is validated to live exactly under the config home before
    anything is removed."""
    resolved = _purge_target(config_module.CONFIG_DIR)
    removable, deferred = _adapters_serving_this_install(detected)
    if not removable and not deferred and not resolved.exists():
        print("no mnemoseed-local data directory; nothing to uninstall")
        return 0
    _print_purge_plan(resolved, removable, deferred)
    if not args.yes:
        try:
            answer = input(_PURGE_PROMPT).strip().lower()
        except EOFError:
            answer = ""
        if answer not in ("y", "yes"):
            print("purge cancelled")
            return 0
    failures = _remove_host_adapters(removable)
    if resolved.exists():
        _purge_home(resolved)
    else:
        print("no mnemoseed-local data directory; nothing to uninstall")
    return _uninstall_outcome(removable, deferred, failures)


def _adapters_serving_this_install(
    detected: tuple[str, ...],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Split the detected adapters into (auto-removable, deferred). The
    adapters' config roots resolve from the real user profile, so they provably
    serve THIS install only when the data home is the default one under it; any
    other data home (an isolated or MNEMOSEED_LOCAL_HOME override) gets the
    exact removal commands printed instead of a rewrite of wiring that may
    belong to a different install."""
    if config_module.CONFIG_DIR == Path.home() / ".mnemoseed-local":
        return detected, ()
    return (), detected


def _print_purge_plan(resolved: Path, removable: tuple[str, ...], deferred: tuple[str, ...]) -> None:
    if removable:
        print("purge will remove the detected host adapters:")
        for host in removable:
            print(f"  {uninstall_command(host)}")
    if deferred:
        print(
            "detected host adapters are NOT auto-removed (the data home is not the "
            "default app home, so their wiring may serve a different install) - "
            "remove each with:"
        )
        for host in deferred:
            print(f"  {uninstall_command(host)}")
    if resolved.exists():
        print("purge will delete:")
        for child in sorted(resolved.rglob("*"), key=lambda p: len(p.parts), reverse=True):
            print(f"  {child}")
        print(f"  {resolved}")


def _remove_host_adapters(hosts: tuple[str, ...]) -> list[tuple[str, str]]:
    """Run each adapter's uninstall; a failure is recorded with its adapter and
    reported at the end instead of aborting the remaining removals."""
    failures: list[tuple[str, str]] = []
    for host in hosts:
        print(f"removing host adapter {host}...")
        try:
            path, existed = _host_lifecycle(host, "uninstall")()
            print(f"  {'removed' if existed else 'not installed'}: {path}")
        except Exception as exc:
            failures.append((host, str(exc) or type(exc).__name__))
    return failures


def _purge_target(target: Path) -> Path:
    resolved = target.resolve()
    if not str(resolved).startswith(str(config_module.CONFIG_DIR.resolve())):
        print(f"error: refusing to delete {resolved} (outside the config home)", file=sys.stderr)
        sys.exit(1)
    return resolved


def _purge_home(resolved: Path) -> None:
    import shutil

    shutil.rmtree(resolved)
    print(f"data dir deleted: {resolved}")


def _uninstall_outcome(
    removable: tuple[str, ...], deferred: tuple[str, ...], failures: list[tuple[str, str]]
) -> int:
    """One honest ending: every host whose removal was recorded as failed
    blocks completion even when re-detection reads clean — a failed multi-write
    uninstall can leave an owned resource the structural detection cannot see —
    and each blocker is named with its exact command (exit 1). A deferred-by-
    design adapter is informational (exit 0); only a fully clean run hands off
    to the package removal."""
    remaining = set(detect_installed_hosts())
    residual = {host for host in removable if host in remaining}
    blockers = sorted(residual | {host for host, _ in failures})
    if blockers:
        print("error: mnemoseed-local owns resources that remain:", file=sys.stderr)
        for host in blockers:
            failure = next((detail for name, detail in failures if name == host), None)
            detail = failure or "removal reported success but the adapter is still present"
            print(f"  {host}: {detail}", file=sys.stderr)
            print(f"    finish by hand: {uninstall_command(host)}", file=sys.stderr)
        return 1
    if not deferred:
        print(_PACKAGE_HANDOFF)
    return 0


# ------------------------------------------------------------ config ops


def _parse_config_value(raw: str) -> Any:
    """Parse a CLI value: JSON scalars win, otherwise keep the raw string."""
    try:
        return json.loads(raw)
    except ValueError:
        return raw


def _remove_role_table(text: str, role: str) -> str:
    """Drop a role's whole table from a config text without touching other bytes."""
    prefix = f"dream.llm.{role}"
    kept: list[str] = []
    skipping = False
    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        if stripped.startswith("["):
            name = stripped.split("]", 1)[0].lstrip("[")
            in_role = name == prefix or name.startswith(prefix + ".")
            if skipping and not in_role:
                skipping = False
            if in_role:
                skipping = True
                continue
        if not skipping:
            kept.append(line)
    return "".join(kept)


def cmd_repair_dream_route(args: argparse.Namespace) -> int:
    """Repair incomplete legacy dream routes in-process, without a daemon."""
    from mnemoseed_local.configwrite.service import ConfigWriteService
    from mnemoseed_local.storage.factory import build_stores
    from mnemoseed_local.storage.ports import StorageError

    real_path = config_module.CONFIG_PATH
    try:
        text = real_path.read_text(encoding="utf-8")
    except OSError as exc:
        print(f"error: cannot read config {real_path}: {exc}", file=sys.stderr)
        return 1

    descriptor, temp_name = tempfile.mkstemp(prefix="mnemoseed-repair-", suffix=".toml")
    os.close(descriptor)
    temp_path = Path(temp_name)
    roles: list[str] = []
    try:
        while True:
            temp_path.write_text(text, encoding="utf-8")
            try:
                config = load_config(temp_path)
            except ConfigError as exc:
                if _legacy_route_migration_hint(exc) is None:
                    print(f"error: config could not be loaded: {exc}", file=sys.stderr)
                    return 1
                role = exc.key[len("dream.llm.") :].partition(".")[0]
                roles.append(role)
                text = _remove_role_table(text, role)
                continue
            break
    except (OSError, ValueError) as exc:
        print(f"error: config could not be prepared for repair: {exc}", file=sys.stderr)
        return 1
    finally:
        temp_path.unlink(missing_ok=True)

    if not roles:
        print("no incomplete dream route found; nothing was changed")
        return 0

    config.source = real_path
    updates = [
        (f"dream.llm.{role}.{field}", value)
        for role in roles
        for field, value in (("driver", args.driver), ("model", args.model))
    ]
    try:
        stores = build_stores(config)
    except StorageError as exc:
        print(f"error: storage stack failed to build: {exc}", file=sys.stderr)
        return 1
    write_error: Exception | None = None
    try:
        try:
            ConfigWriteService(config, getattr(stores, "meta", None)).set_many(updates, actor="migration")
        except Exception as exc:
            write_error = exc
    finally:
        asyncio.run(stores.close())

    try:
        load_config(real_path)
    except (ConfigError, ValueError) as exc:
        print(f"error: repair left the config reload-invalid: {exc}", file=sys.stderr)
        return 1
    if write_error is not None:
        print(f"error: repair write failed: {write_error}", file=sys.stderr)
        return 1
    print(f"repaired {len(roles)} dream route(s) ({', '.join(roles)}): {args.driver}/{args.model}")
    return 0


def cmd_config(args: argparse.Namespace) -> int:
    from mnemoseed_local.rest_client import (
        DaemonUnavailableError,
        is_loopback,
        resolve_client,
    )

    try:
        client = resolve_client(args)
    except Exception as exc:
        return _client_error(exc)

    def _require_loopback() -> int | None:
        if not is_loopback(client.base_url):
            print(
                f"error: config operations are loopback-only; refusing {client.base_url}",
                file=sys.stderr,
            )
            return 1
        return None

    if args.config_command == "get":
        refused = _require_loopback()
        if refused is not None:
            return refused
        try:
            body = client.get("/api/v1/config")
        except (DaemonUnavailableError, Exception) as exc:
            return _client_error(exc)
        if getattr(args, "json", False):
            return _emit_json(body)
        config = body.get("config", {})
        if args.key:
            found: Any = config
            for segment in args.key.split("."):
                if not isinstance(found, dict) or segment not in found:
                    print(f"key {args.key!r} not present in the resolved config")
                    return 1
                found = found[segment]
            print(json.dumps(found, ensure_ascii=False, default=str))
            return 0
        print(json.dumps(config, indent=2, ensure_ascii=False, default=str))
        return 0

    value = _parse_config_value(args.value)
    refused = _require_loopback()
    if refused is not None:
        return refused
    try:
        body = client.post("/api/v1/config/set", {"key_path": args.key_path, "value": value})
    except (DaemonUnavailableError, Exception) as exc:
        return _client_error(exc)
    if getattr(args, "json", False):
        return _emit_json(body)
    print(f"config set {args.key_path} = {value!r} (version {body.get('version_id')})")
    restart = body.get("restart_required")
    if restart:
        print("restart required to apply")
    return 0


def cmd_config_rollback(args: argparse.Namespace) -> int:
    from mnemoseed_local.rest_client import DaemonUnavailableError, is_loopback, resolve_client

    try:
        client = resolve_client(args)
    except Exception as exc:
        return _client_error(exc)
    if not is_loopback(client.base_url):
        print(
            f"error: config operations are loopback-only; refusing {client.base_url}",
            file=sys.stderr,
        )
        return 1
    try:
        body = client.post("/api/v1/config/rollback", {"version_id": args.version_id})
    except (DaemonUnavailableError, Exception) as exc:
        return _client_error(exc)
    if getattr(args, "json", False):
        return _emit_json(body)
    print(f"config rolled back to version {body.get('version_id')}")
    return 0


# ------------------------------------------------------------ profile ops


def cmd_profile(args: argparse.Namespace) -> int:
    """Profile lifecycle verbs (#109): create / list / archive / unarchive,
    all over the daemon REST (loopback-trusted like the memory surface)."""
    from mnemoseed_local.rest_client import resolve_client

    try:
        client = resolve_client(args)
        if args.profile_command == "create":
            body = client.post(
                "/api/v1/profiles",
                {
                    "profile_id": args.profile_id,
                    **({"display_name": args.display_name} if args.display_name else {}),
                },
            )
            if not getattr(args, "json", False):
                print(f"created profile {body.get('profile_id')}")
                return 0
        elif args.profile_command == "list":
            body = client.get("/api/v1/profiles")
            if getattr(args, "json", False):
                return _emit_json(body)
            profiles = body.get("profiles", [])
            for profile in profiles:
                archived = " [archived]" if profile.get("archived") else ""
                name = f"  {profile['display_name']}" if profile.get("display_name") else ""
                print(f"{profile['profile_id']}{archived}{name}")
            print(f"{len(profiles)} profile(s)")
            return 0
        else:  # archive | unarchive
            body = client.post(
                "/api/v1/profiles/archive",
                {"profile_id": args.profile_id, "archived": args.profile_command == "archive"},
            )
            if not getattr(args, "json", False):
                state = "archived" if body.get("archived") else "unarchived"
                print(f"profile {body.get('profile_id')} {state}")
                return 0
    except Exception as exc:
        return _client_error(exc)
    return _emit_json(body)


# ------------------------------------------------------------ project binding


def cmd_project(args: argparse.Namespace) -> int:
    """Explicit project-root -> profile binding over the shared local registry."""
    if args.project_command == "bind":
        return _project_bind(args)
    return _project_run(args)


def _project_bind(args: argparse.Namespace) -> int:
    from mnemoseed_local.hosts.common import project_binding as pb
    from mnemoseed_local.rest_client import resolve_client

    try:
        client = resolve_client(args)
        roster = client.get("/api/v1/profiles")["profiles"]
        registered = {str(profile["profile_id"]) for profile in roster if not profile.get("archived")} | {
            DEFAULT_PROFILE
        }
        result = pb.bind(
            config_module.CONFIG_DIR,
            Path(args.root),
            args.profile,
            replace=args.replace,
            known_profile_ids=registered,
        )
    except pb.BindingError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        return _client_error(exc)
    root_text = str(result.project_root)
    if result.action == "created":
        print(f"bound {root_text} -> profile {result.profile_id}")
    elif result.action == "replaced":
        print(f"rebound {root_text} -> profile {result.profile_id}")
        if result.backup_path is not None:
            print(f"previous binding backed up to {result.backup_path}")
    else:
        print(f"already bound: {root_text} -> profile {result.profile_id} (no change)")
    if result.profile_id == DEFAULT_PROFILE:
        print(
            f"note: profile {DEFAULT_PROFILE} is the machine's shared default namespace; "
            "this root is deliberately not isolated from other default-profile work"
        )
    if result.shared_roots:
        shown = ", ".join(str(path) for path in result.shared_roots)
        print(f"note: profile {result.profile_id} is shared with other project root(s): {shown}")
        print(
            "      these roots deliberately use the same memory profile; "
            "they are not isolated from each other"
        )
    return 0


def _project_run(args: argparse.Namespace) -> int:
    """Launch a host argv inside its bound project.

    The root must match a binding exactly, the bound profile is handed to the
    child process, and the host starts as an argv vector (never a shell
    string), after the parent has switched into the bound root.
    """
    import os
    import subprocess

    from mnemoseed_local.hosts.common import project_binding as pb

    argv = [str(value) for value in args.host_argv]
    if not argv:
        print(
            "error: no host command given; usage: mnemoseed-local project run --root <dir> -- <host-argv...>",
            file=sys.stderr,
        )
        return 2
    try:
        canonical = pb.canonical_root(args.root)
        bindings = pb.load_bindings(pb.bindings_path(config_module.CONFIG_DIR))
        profile = pb.resolve_profile(canonical, bindings)
        if profile is None:
            raise pb.BindingError(
                f"{canonical} is not bound to a profile; bind it first with "
                "'mnemoseed-local project bind --root <dir> --profile <existing-id>'"
            )
        pb.check_launch_profile_env(profile, os.environ)
    except pb.BindingError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    try:
        os.chdir(canonical)
    except OSError as exc:
        print(f"error: cannot enter {canonical}: {exc}", file=sys.stderr)
        return 1
    env = dict(os.environ)
    env[pb.PROFILE_ENV_VAR] = profile
    try:
        completed = subprocess.run(argv, env=env, shell=False, check=False)
    except OSError as exc:
        print(f"error: could not launch {argv[0]!r}: {exc}", file=sys.stderr)
        return 1
    return int(completed.returncode)


# ------------------------------------------------------------ host hook (A3 T2)


@dataclass(frozen=True)
class HostBinding:
    """Per-host CLI dispatch record.

    ``events`` is the stdin-transformer module and ``events_entry`` the
    raw-stdin-text -> exit-code function it must expose; ``install`` is the
    adapter module whose zero-arg install/uninstall/status functions are the
    lifecycle entries. Choices for both surfaces derive from this table's
    keys, so a host registers once.
    """

    events: str
    events_entry: str
    install: str


#: The host adapters the CLI dispatches to, derived from the shared adapter
#: registry so a host registers once. A binding's ``events`` module is the
#: stdin transformer (opencode's events ride its TypeScript plugin, so the
#: Python module is absent by design and the hidden verb fails open for it);
#: ``install`` is the adapter module whose convention-named lifecycle entries
#: the ``host`` verb group calls.
HOOK_HOSTS: dict[str, HostBinding] = {
    host: HostBinding(
        events=f"mnemoseed_local.hosts.{host}.events",
        events_entry="transform_event",
        install=module,
    )
    for host, module in ADAPTER_MODULES.items()
}

#: Hosts whose rollouts can be imported, mapped to the module exposing the
#: transcript readers. The importer resolves the module through this registry
#: and never imports a host module itself.
IMPORT_SOURCES: dict[str, str] = {
    "codex_cli": "mnemoseed_local.hosts.codex_cli.transcript",
    "claude_code": "mnemoseed_local.hosts.claude_code.transcript",
    "opencode": "mnemoseed_local.hosts.opencode.transcript",
    "zcode": "mnemoseed_local.hosts.zcode.transcript",
}


def cmd_hook(args: argparse.Namespace) -> int:
    """Host hook management (design/01 §4.5).

    ``args.host`` selects the adapter (opencode file-copy lifecycle or
    claude_code settings.json merge). Local filesystem operations only — the
    daemon REST write path is never touched. ``status`` adds a read-only
    /healthz reachability probe.
    """
    if args.host == "claude_code":
        return _cmd_hook_claude_code(args)
    return _cmd_hook_opencode(args)


def _cmd_hook_opencode(args: argparse.Namespace) -> int:
    from mnemoseed_local.hosts import install as hook

    if args.hook_command == "install":
        path, changed = hook.install_plugin()
        if changed:
            print(f"installed hook: {path}")
        else:
            print(f"hook already up to date: {path}")
        # OpenCode auto-discovers plugin files at startup, so a running host
        # only picks the hook up on its next boot.
        print("restart opencode to pick up the hook (plugin files load at startup)")
        return 0
    if args.hook_command == "uninstall":
        path, existed = hook.uninstall_plugin()
        if existed:
            print(f"uninstalled hook: {path}")
        else:
            print(f"hook not installed: {path}")
        print("restart opencode for the removal to take effect")
        return 0
    if args.hook_command == "disable":
        path, changed = hook.disable_plugin()
        if changed:
            print(f"disabled hook: {path}")
        else:
            print(f"hook not installed or already disabled: {path}")
        print("restart opencode for the switch to take effect (plugin files load at startup)")
        return 0
    if args.hook_command == "enable":
        path, changed = hook.enable_plugin()
        if changed:
            print(f"enabled hook: {path}")
        else:
            print(f"hook not disabled or not installed: {path}")
        print("restart opencode for the switch to take effect (plugin files load at startup)")
        return 0
    info = hook.hook_status()
    state_label = {
        "not-installed": "not installed",
        "match": "installed (matches shipped plugin)",
        "differs": "installed (differs from shipped plugin)",
        "disabled": "installed (disabled)",
    }[info.state]
    print(f"hook: {state_label}")
    print(f"path: {info.path}")
    reach = "reachable" if info.daemon_reachable else "unreachable"
    print(f"daemon: {reach} ({info.base_url})")
    return 0


def _cmd_hook_claude_code(args: argparse.Namespace) -> int:
    from mnemoseed_local.hosts.claude_code import install as hook

    command = args.hook_command
    try:
        if command == "install":
            path, changed = hook.install()
            print(f"{'installed hook' if changed else 'hook already up to date'}: {path}")
        elif command == "uninstall":
            path, existed = hook.uninstall()
            print(f"{'uninstalled hook' if existed else 'hook not installed'}: {path}")
        elif command == "disable":
            path, changed = hook.disable()
            print(f"{'disabled hook' if changed else 'hook not installed or already disabled'}: {path}")
        elif command == "enable":
            path, changed = hook.enable()
            print(f"{'enabled hook' if changed else 'hook not disabled or not installed'}: {path}")
        else:
            info = hook.status()
            state_label = {
                "not-installed": "not installed",
                "installed": "installed",
                "disabled": "installed (disabled)",
                "partial": "partially installed",
                "differs": "present (settings not strict JSON — fix manually)",
            }[info.state]
            print(f"hook: {state_label}")
            print(f"path: {info.path}")
            reach = "reachable" if info.daemon_reachable else "unreachable"
            print(f"daemon: {reach} ({info.base_url})")
    except hook.SettingsParseError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


def _read_stdin_text() -> str:
    """UTF-8 decode of the raw stdin bytes.

    The host pipes UTF-8 regardless of the process locale, so the stdin TEXT
    layer (locale-decoded, e.g. GBK on zh-CN Windows) must be bypassed: read
    ``stdin.buffer`` and decode as UTF-8 ourselves.
    """
    raw = getattr(sys.stdin, "buffer", None)
    if raw is not None:
        data: bytes = raw.read()
        return data.decode("utf-8", errors="replace")
    return sys.stdin.read()


def cmd_hook_event(args: argparse.Namespace) -> int:
    """Hidden transformer dispatcher: host hook stdin JSON -> daemon POST.

    The per-host transformer owns the stdout discipline (see its module).
    Dispatch-time import or entry-lookup failures fail open — an honest
    stderr note and exit 0; a hook must never block its host.
    """
    binding = HOOK_HOSTS[args.host]
    try:
        module = importlib.import_module(binding.events)
        entry: Callable[[str], int] = getattr(module, binding.events_entry)
    except (ModuleNotFoundError, AttributeError) as exc:
        print(
            f"mnemoseed-local: {args.host} transformer unavailable ({exc}); event dropped",
            file=sys.stderr,
        )
        return 0
    return entry(_read_stdin_text())


def _host_lifecycle(host: str, verb: str) -> Callable[[], Any]:
    """The adapter's zero-arg lifecycle function. A missing adapter module or
    entry fails loud (ModuleNotFoundError / LookupError), unlike the
    transformer dispatch's fail-open."""
    module = importlib.import_module(HOOK_HOSTS[host].install)
    entry: Callable[[], Any] | None = getattr(module, verb, None)
    if entry is None:
        raise LookupError(f"not implemented yet for host {host}")
    return entry


def _host_write_guidance(host: str, exc: OSError | ConfigParseError) -> str | None:
    """The adapter's guidance for a config file the running app holds open, or
    None for any other failure. The hint fits only a permission refusal that
    carries this adapter's config path; a refusal carrying no path is the
    config write itself."""
    if not isinstance(exc, PermissionError):
        return None
    module = importlib.import_module(HOOK_HOSTS[host].install)
    hint: str | None = getattr(module, "FILE_LOCK_HINT", None)
    if not hint:
        return None
    carried = [value for value in (exc.filename, getattr(exc, "filename2", None)) if value]
    if not carried:
        return hint
    config_path = getattr(module, "config_path", None)
    if not callable(config_path):
        return None
    try:
        target = config_path().resolve()
        on_config = any(Path(value).resolve() == target for value in carried)
    except OSError, ValueError, ConfigParseError:
        return None
    return hint if on_config else None


def cmd_host(args: argparse.Namespace) -> int:
    """Host adapter lifecycle: install | uninstall | status.

    Routes to the adapter module named in HOOK_HOSTS and its convention-named
    zero-arg lifecycle functions. A missing adapter is a user-facing error
    (fail loud), unlike the hook transformer's fail-open dispatch. A refused or
    unwritable surface — a malformed config, or one the running app holds open —
    is an error line with the adapter's guidance, never a traceback.
    """
    try:
        entry = _host_lifecycle(args.host, args.host_command)
    except ModuleNotFoundError, LookupError:
        print(f"mnemoseed-local: not implemented yet for host {args.host}", file=sys.stderr)
        return 1
    try:
        result = entry()
    except (ConfigParseError, OSError) as exc:
        # a refused or unwritable surface is a user-facing error with manual
        # guidance, never a traceback: the adapter wrote nothing.
        print(f"mnemoseed-local: {exc}", file=sys.stderr)
        guidance = _host_write_guidance(args.host, exc)
        if guidance:
            print(f"mnemoseed-local: {guidance}", file=sys.stderr)
        return 1
    if args.host_command == "status":
        observations = _host_status_observations(args.host, result)
        structure_state = _structure_state_for_display(result.state, observations.trust)
        if args.json:
            return _emit_json(
                {
                    "host": args.host,
                    "profile_id": observations.profile_id,
                    "structure": {
                        "state": structure_state,
                        "path": str(result.path),
                        "daemon_reachable": result.daemon_reachable,
                        "base_url": result.base_url,
                    },
                    "ingest_ack": {
                        "state": observations.ingest_ack.state,
                        "count": observations.ingest_ack.count,
                        "detail": observations.ingest_ack.detail,
                    },
                    "capture_evidence": {
                        "state": observations.capture.state,
                        "last_persisted_at": observations.capture.last_persisted_at,
                        "window_s": observations.capture.window_s,
                        "observed_at": observations.capture.observed_at,
                        "verified_at": observations.capture.verified_at,
                        "detail": observations.capture.detail,
                    },
                    "replay_evidence": {
                        "state": observations.replay.state,
                        "count": observations.replay.count,
                        "detail": observations.replay.detail,
                    },
                    "trust": {"state": observations.trust.state, "detail": observations.trust.detail},
                    "entry_diagnosis": asdict(observations.entry_diagnosis)
                    if observations.entry_diagnosis is not None
                    else None,
                }
            )
        print(f"host: {structure_state}")
        print(f"path: {result.path}")
        print(f"daemon: {'reachable' if result.daemon_reachable else 'unreachable'} ({result.base_url})")
        for line in observations.lines():
            print(line)
        return 0
    path, applied = result
    print(f"{args.host_command}: {path} ({'applied' if applied else 'no change'})")
    return 0


#: The manual-trust vocabulary of the host status surface: a known manual
#: step whose verification the tool never performs, positive evidence from
#: observed hook traffic, a host whose install design asks no manual trust
#: step, and a structure the trust state cannot be assessed from. Never
#: guessed, never automated.
TRUST_UNVERIFIED = "unverified"
TRUST_VERIFIED = "verified"
TRUST_NOT_REQUIRED = "not_required"
TRUST_UNKNOWN = "unknown"

#: The structural state no trust requirement can attach to: nothing of ours
#: is registered for the host to trust.
_STRUCTURE_NOT_INSTALLED = "not-installed"


@dataclass(frozen=True)
class TrustStatus:
    """One computed manual-trust state for the host status surface."""

    state: str
    detail: str

    def line(self) -> str:
        return f"trust: {self.state} ({self.detail})"


def _structure_state_for_display(structure_state: str, trust: TrustStatus) -> str:
    """Render the structure state with the resolved trust observation. Once
    observed hook traffic verifies the manual step, its stale review advice is
    replaced rather than repeated; the rest of the structure is left intact."""
    if trust.state == TRUST_VERIFIED and ", trust" in structure_state:
        return f"{structure_state.split(', trust', 1)[0]}, trust verified (hook ingests observed)"
    return structure_state


def _trust_status(host: str, structure_state: str, hook_ingests_observed: bool = False) -> TrustStatus:
    """The manual-trust observation: a known requirement with its standing
    state, or an honest unknown. An adapter declares its manual step with
    ``MANUAL_TRUST_STATE`` / ``MANUAL_TRUST_STEP``; a partial or unreadable
    structure stays unknown rather than guessing a verdict. Observed hook
    ingests are positive evidence: unapproved hooks cannot post them, so a
    config with hook traffic reads verified instead of pending review."""
    if structure_state == _STRUCTURE_NOT_INSTALLED:
        return TrustStatus(TRUST_NOT_REQUIRED, "no mnemoseed hooks registered for this host")
    module = importlib.import_module(HOOK_HOSTS[host].install)
    pending = getattr(module, "MANUAL_TRUST_STATE", None)
    if pending is None:
        return TrustStatus(TRUST_NOT_REQUIRED, "no manual trust step in this host's install flow")
    if structure_state == pending:
        if hook_ingests_observed:
            return TrustStatus(
                TRUST_VERIFIED, "hook ingests observed since boot; approved hooks are executing"
            )
        return TrustStatus(TRUST_UNVERIFIED, str(getattr(module, "MANUAL_TRUST_STEP", pending)))
    return TrustStatus(
        TRUST_UNKNOWN,
        f"the install structure is {structure_state!r}; the trust state cannot be assessed",
    )


@dataclass(frozen=True)
class HostStatusObservations:
    """The status observations beyond structure, gathered once for the human
    lines and the JSON payload. None of them alone proves another: a written
    hook config is not an acknowledged ingest, an acknowledged ingest is not
    a persisted capture, and a persisted capture is not a replay."""

    profile_id: str
    ingest_ack: SinceBootObservation
    capture: CaptureEvidenceStatus
    replay: SinceBootObservation
    trust: TrustStatus
    entry_diagnosis: MemoryEntryDiagnosis | None = None

    def lines(self) -> list[str]:
        return [self.ingest_ack.line(), self.capture.line(), self.replay.line(), self.trust.line()]


def _counter(activity: dict[str, Any] | None, key: str) -> int | None:
    """One since-boot counter as an int, or None when unobservable."""
    if not isinstance(activity, dict):
        return None
    value = activity.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _capture_window() -> float:
    """The capture freshness window: the daemon's own idle-flush threshold,
    falling back to its default when the config is unreadable."""
    from mnemoseed_local.config import DEFAULT_CAPTURE_IDLE_FLUSH_SEC

    try:
        return load_config().capture.idle_flush_sec
    except ConfigError, ValueError:
        return DEFAULT_CAPTURE_IDLE_FLUSH_SEC


def _capture_evidence(
    client: DaemonClient, host: str, window_s: float, activity: dict[str, Any] | None
) -> CaptureEvidenceStatus:
    """The persisted-capture observation for one host+profile: the daemon
    reads its own store, and every failure mode lands on the honest unknown.
    ``activity`` is the daemon's additive re-anchor observation read over REST;
    a stale capture with a fresh hook-ingest verification becomes reverified
    with that daemon-reported time as verified_at."""
    try:
        reply = client.post("/api/v1/host/capture-evidence", {"profile_id": client.profile_id, "host": host})
    except Exception as exc:  # noqa: BLE001 - any transport failure means "unknown"
        return unreadable_capture_evidence(f"the persisted-capture read failed: {exc}", window_s=window_s)
    if not isinstance(reply, dict):
        return unreadable_capture_evidence("the persisted-capture reply was unreadable", window_s=window_s)
    last = reply.get("last_persisted_at")
    if last is not None and (not isinstance(last, (float, int)) or isinstance(last, bool)):
        return unreadable_capture_evidence("the persisted-capture reply was unreadable", window_s=window_s)
    evidence = capture_evidence_status(
        last_persisted_at=float(last) if last is not None else None, window_s=window_s
    )
    profile_last = reply.get("profile_last_persisted_at")
    if evidence.state == CAPTURE_EVIDENCE_NONE and isinstance(profile_last, (float, int)):
        evidence = replace(
            evidence, detail=f"{evidence.detail}; the profile holds captures from other sources"
        )
    if isinstance(activity, dict) and evidence.state == CAPTURE_EVIDENCE_STALE:
        anchor_status = activity.get("anchor_status")
        last_anchored = activity.get("last_anchored_at")
        if anchor_status == ANCHOR_STATUS_REVERIFIED and isinstance(last_anchored, str) and last_anchored:
            evidence = replace(
                evidence,
                state=CAPTURE_EVIDENCE_REVERIFIED,
                verified_at=last_anchored,
                detail=f"{evidence.detail}; re-anchored at {last_anchored}",
            )
    return evidence


def _entry_diagnosis(
    *, daemon_reachable: bool, activity: dict[str, Any] | None, capture: CaptureEvidenceStatus
) -> MemoryEntryDiagnosis | None:
    """One typed memory-entry diagnosis from the status observations. Each
    kind has exactly one trigger; a healthy/recent capture is not a failure."""
    if not daemon_reachable or activity is None:
        return memory_entry_diagnosis(MEMORY_DIAGNOSIS_DAEMON_DOWN, observed_at=capture.observed_at)
    if capture.state == CAPTURE_EVIDENCE_REVERIFIED:
        return memory_entry_diagnosis(MEMORY_DIAGNOSIS_RESULT_NOT_DELIVERED, observed_at=capture.observed_at)
    if capture.state == CAPTURE_EVIDENCE_STALE:
        return memory_entry_diagnosis(MEMORY_DIAGNOSIS_CAPTURE_STALE, observed_at=capture.observed_at)
    if capture.state == CAPTURE_EVIDENCE_UNKNOWN:
        return memory_entry_diagnosis(MEMORY_DIAGNOSIS_INDEX_UNAVAILABLE, observed_at=capture.observed_at)
    return None


def _host_status_observations(host: str, result: Any) -> HostStatusObservations:
    """Gather the status observations once: structure is already in hand; the
    since-boot counters and the persisted-capture read come from the daemon
    the host's hooks post to, each degrading to an honest unknown."""
    from mnemoseed_local.rest_client import resolve_client

    client = resolve_client(argparse.Namespace(baseurl=result.base_url))
    activity = _observability_counters(client)
    window_s = _capture_window()

    ack_count = _counter(activity, "capture_ingest_count")
    ingest_ack = since_boot_observation(
        label="ingest ack",
        count=ack_count,
        observed=f"{ack_count} hook ingests acknowledged since boot",
        not_observed="no hook ingest acknowledged since boot",
        unknown="the since-boot counters were unreadable",
    )
    replay_count = _counter(activity, "recall_injection_count")
    replay = since_boot_observation(
        label="replay",
        count=replay_count,
        observed=f"{replay_count} replay serves observed since boot (not attributed to this host)",
        not_observed="no replay serve observed since boot",
        unknown="the since-boot counters were unreadable",
    )
    capture = _capture_evidence(client, host, window_s, activity)
    return HostStatusObservations(
        profile_id=client.profile_id,
        ingest_ack=ingest_ack,
        capture=capture,
        replay=replay,
        trust=_trust_status(host, result.state, ingest_ack.state == OBSERVATION_OBSERVED),
        entry_diagnosis=_entry_diagnosis(
            daemon_reachable=result.daemon_reachable, activity=activity, capture=capture
        ),
    )


# ------------------------------------------------------------ MCP gateway (A3 T3)


def cmd_mcp(args: argparse.Namespace) -> int:
    """MCP stdio gateway (design/01 §4.5, ingestion channel ③).

    Blocking JSON-RPC loop over stdin/stdout. A down daemon is NOT a startup
    error: the handshake works regardless; only tools/call surfaces the
    connectivity failure as a structured isError result.
    """
    from mnemoseed_local.mcp_gateway import server as mcp_server

    return mcp_server.serve(client=mcp_server.build_client(args))


def cmd_instructions(args: argparse.Namespace) -> int:
    """Print the paste-ready memory protocol block for one surface.

    Local text only: the verb never dials the daemon, so it works on a machine
    where nothing is running yet.
    """
    print(instructions.gateway_text(args.surface))
    return 0


# ------------------------------------------------------------ plumbing


def _emit_json(payload: Any) -> int:
    print(json.dumps(payload, indent=2, ensure_ascii=False, default=str))
    return 0


def _client_error(exc: Exception) -> int:
    """One honest failure line. A refused credential names its real causes
    instead of being reported as a connectivity problem; a down daemon carries
    the start command instead of a bare connection refusal."""
    if isinstance(exc, DaemonRestError) and exc.status == _HTTP_UNAUTHORIZED:
        print(f"error: {DAEMON_AUTH_HINT}", file=sys.stderr)
        return 1
    if isinstance(exc, DaemonUnavailableError):
        base_url = getattr(exc, "base_url", "the daemon")
        print(f"error: {DAEMON_DOWN_HINT.format(base_url=base_url)} ({exc})", file=sys.stderr)
        return 1
    if isinstance(exc, endpoint.StaleEndpointError):
        print(f"error: {exc}; {DAEMON_DOWN_HINT.format(base_url='the daemon')}", file=sys.stderr)
        return 1
    print(f"error: {exc}", file=sys.stderr)
    return 1


def _import_progress(line: str) -> None:
    print(line, file=sys.stderr)


def _print_import_report(report: Any) -> None:
    print(f"sessions_scanned: {report.sessions_scanned}")
    print(f"sessions_imported: {report.sessions_imported}")
    for reason in sorted(report.skipped):
        print(f"skipped.{reason}: {report.skipped[reason]}")
    print(f"turns_ingested: {report.turns_ingested}")
    print(f"turns_deduped: {report.turns_deduped}")
    print(f"new_chunk: {report.new_chunk}")
    print(f"reinforced: {report.reinforced}")
    print(f"needs_reconcile: {report.needs_reconcile}")
    print(f"pool_points_suppressed: {report.pool_points_suppressed}")
    print(f"elapsed_s: {report.elapsed_s:.2f}")


def _import_base_url() -> str:
    override = (os.environ.get("MNEMOSEED_LOCAL_BASEURL") or "").strip().rstrip("/")
    if override:
        return endpoint.resolve(override, override=True)
    try:
        config_base = load_config().baseurl.rstrip("/")
    except ValueError, ConfigError:
        config_base = "http://localhost:7788"
    return endpoint.resolve(config_base)


def cmd_import(args: argparse.Namespace) -> int:
    """Import historical rollouts into the configured profile."""
    from mnemoseed_local.importer import runner
    from mnemoseed_local.importer.ledger import ImportLedger

    host = args.host
    if host not in IMPORT_SOURCES:
        print(f"error: unknown import host {host!r}", file=sys.stderr)
        return 2
    client: DaemonClient | None = None
    try:
        source = runner.load_source(host, IMPORT_SOURCES[host])
        root = Path(args.source).expanduser() if args.source else Path(source.default_source).expanduser()
        if not root.is_dir():
            print(f"error: source directory does not exist: {root}", file=sys.stderr)
            return 1
        if not args.dry_run and not args.yes and not sys.stdin.isatty():
            print(
                "error: a long import needs confirmation in a non-interactive session (use --yes)",
                file=sys.stderr,
            )
            return 1
        if not args.dry_run and not args.yes:
            answer = input(f"Import rollouts from {root} into profile {args.profile}? [y/N] ")
            if answer.strip().lower() not in ("y", "yes"):
                return 1
        if source.supports_create_stubs:
            discovered = source.iter_rollouts(root, create_stubs=not args.dry_run)
        else:
            discovered = source.iter_rollouts(root)
        if args.dry_run:
            runner.preflight_zstandard(discovered)
        else:
            client = runner.build_client(_import_base_url(), args.profile)
            runner.preflight(client, discovered)
        report = runner.run_import(
            source=source,
            root=root,
            profile_id=args.profile,
            client=client,
            ledger=ImportLedger(host, args.profile),
            limit=args.limit,
            dry_run=args.dry_run,
            progress=_import_progress,
        )
    except runner.ImportPreflightError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        return _client_error(exc)
    if args.json:
        return _emit_json(asdict(report))
    _print_import_report(report)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mnemoseed-local",
        description="MnemoSeed Local - local single-user AI memory layer",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="create ~/.mnemoseed-local with a default config")
    p_init.add_argument("--force", action="store_true", help="overwrite an existing config")
    p_init.add_argument(
        "--mode",
        choices=SETUP_MODES,
        help="setup mode mapped onto the existing dream.auto_trigger / capture.auto_recall keys: "
        "capture-recall holds the legacy auto dream off and auto recall on; refinement reports "
        "that v2 is design-only; an existing config is never rewritten",
    )

    p_up = sub.add_parser("up", help="start the daemon (embedded single-process)")
    p_up.add_argument("--host", default="127.0.0.1")
    p_up.add_argument("--port", type=int, default=7788)
    p_up.add_argument("--baseurl", default=None, help="daemon base URL override")

    p_on = sub.add_parser("on", help="re-enable the memory service and start the daemon")
    p_on.add_argument("--host", default="127.0.0.1")
    p_on.add_argument("--port", type=int, default=7788)
    p_on.add_argument("--baseurl", default=None, help="daemon base URL override")

    p_off = sub.add_parser(
        "off",
        help="stop the daemon and disable the memory service (exit 0 when nothing is running)",
    )
    p_off.add_argument("--baseurl", default=None, help="daemon base URL override")

    p_status = sub.add_parser("status", help="daemon health + resolved config")
    p_status.add_argument("--baseurl", default=None)
    p_status.add_argument("--json", action="store_true")

    p_doctor = sub.add_parser("doctor", help="run the self-check checklist")
    p_doctor.add_argument("--baseurl", default=None)

    p_migrate = sub.add_parser(
        "migrate",
        help="rebuild the vector table without its score columns (daemon off; irreversible"
        " except for the snapshot)",
    )
    p_migrate.add_argument("--dry-run", action="store_true", help="report the work without writing")
    p_migrate.add_argument(
        "--replace-snapshot",
        action="store_true",
        help="replace an existing pre-migration snapshot (it is the only way back, so this is"
        " never implicit)",
    )

    p_maintain = sub.add_parser(
        "maintain",
        help="maintenance: report the dataset's shape, or rewrite it with the daemon off",
    )
    maintain_verbs = p_maintain.add_mutually_exclusive_group(required=True)
    maintain_verbs.add_argument(
        "--status",
        action="store_true",
        help="print the cached shape, refreshed from the dataset (no daemon needed)",
    )
    maintain_verbs.add_argument(
        "--compact",
        action="store_true",
        help="merge the dataset's fragments in place (daemon off; keeps every version a"
        " reader could be pinned to)",
    )
    maintain_verbs.add_argument(
        "--prune",
        action="store_true",
        help="merge the fragments and reclaim every version but the latest (daemon off;"
        " destructive: a reader pinned to a reclaimed version re-pins or is told the"
        " snapshot is unavailable — same gate as --compact)",
    )
    p_maintain.add_argument("--baseurl", default=None)

    p_recall = sub.add_parser("recall", help='recall memories: mnemoseed-local recall "<query>"')
    p_recall.add_argument("query")
    p_recall.add_argument("--top-k", type=int, default=None)
    p_recall.add_argument("--baseurl", default=None)
    p_recall.add_argument("--json", action="store_true")

    p_remember = sub.add_parser("remember", help='pin a fact: mnemoseed-local remember "<fact>"')
    p_remember.add_argument("text")
    p_remember.add_argument("--baseurl", default=None)
    p_remember.add_argument("--json", action="store_true")

    p_import = sub.add_parser("import", help="import a host's historical sessions into a profile")
    p_import.add_argument("--host", required=True, choices=tuple(IMPORT_SOURCES), help="host to import from")
    p_import.add_argument("--source", default=None, help="rollout root (default: the host's own location)")
    p_import.add_argument("--profile", default=DEFAULT_PROFILE, help="profile namespace to write")
    p_import.add_argument("--limit", type=int, default=None, help="import at most this many rollouts")
    p_import.add_argument("--dry-run", action="store_true", help="enumerate and count turns without any POST")
    p_import.add_argument("--json", action="store_true", help="emit the final report as JSON")
    p_import.add_argument("--yes", action="store_true", help="skip the confirmation prompt")

    p_dream = sub.add_parser("dream", help="manual consolidation: dream --once or dream status")
    dream_sub = p_dream.add_subparsers(dest="dream_command")
    p_dream_once = dream_sub.add_parser("once", help="run exactly one dream cycle")
    p_dream_once.add_argument("--baseurl", default=None)
    p_dream_once.add_argument("--json", action="store_true")
    p_dream_status = dream_sub.add_parser("status", help="read the trigger state / pending queue")
    p_dream_status.add_argument("--baseurl", default=None)
    p_dream_status.add_argument("--json", action="store_true")

    p_forget = sub.add_parser("forget", help='delete a memory: mnemoseed-local forget "<target>"')
    p_forget.add_argument("target")
    p_forget.add_argument(
        "--kind",
        choices=("node", "chunk", "entity"),
        default="node",
        help="what the target names (default: node)",
    )
    p_forget.add_argument("--baseurl", default=None)
    p_forget.add_argument("--json", action="store_true")

    p_config = sub.add_parser("config", help="config get | set | rollback (loopback-only)")
    config_sub = p_config.add_subparsers(dest="config_command")
    p_config_get = config_sub.add_parser("get", help="show the resolved config (or one dotted key)")
    p_config_get.add_argument("key", nargs="?")
    p_config_get.add_argument("--baseurl", default=None)
    p_config_get.add_argument("--json", action="store_true")
    p_config_set = config_sub.add_parser("set", help="write one config key")
    p_config_set.add_argument("key_path")
    p_config_set.add_argument("value")
    p_config_set.add_argument("--baseurl", default=None)
    p_config_set.add_argument("--json", action="store_true")
    p_config_rollback = config_sub.add_parser("rollback", help="revert the config to a prior version")
    p_config_rollback.add_argument("version_id")
    p_config_rollback.add_argument("--baseurl", default=None)
    p_config_rollback.add_argument("--json", action="store_true")
    p_config_repair = config_sub.add_parser(
        "repair-dream-route", help="repair an incomplete legacy dream route without a daemon"
    )
    p_config_repair.add_argument("--driver", required=True)
    p_config_repair.add_argument("--model", required=True)

    p_credential = sub.add_parser("credential", help="daemon credential lifecycle: rotate")
    credential_sub = p_credential.add_subparsers(dest="credential_command", required=True)
    credential_sub.add_parser(
        "rotate",
        help="write a fresh daemon credential into the config home (the daemon and "
        "every client pick it up on the next request)",
    )

    p_uninstall = sub.add_parser("uninstall", help="remove the local daemon / data directory")
    p_uninstall.add_argument("--purge", action="store_true", help="delete the data files too")
    p_uninstall.add_argument("--yes", action="store_true", help="skip the purge confirmation")

    p_profile = sub.add_parser("profile", help="manage memory profiles: create | list | archive | unarchive")
    profile_sub = p_profile.add_subparsers(dest="profile_command", required=True)
    p_profile_create = profile_sub.add_parser("create", help="register a profile namespace")
    p_profile_create.add_argument("profile_id")
    p_profile_create.add_argument("--display-name", default="")
    p_profile_create.add_argument("--baseurl", default=None)
    p_profile_create.add_argument("--json", action="store_true")
    p_profile_list = profile_sub.add_parser("list", help="list the registered profiles")
    p_profile_list.add_argument("--baseurl", default=None)
    p_profile_list.add_argument("--json", action="store_true")
    p_profile_archive = profile_sub.add_parser("archive", help="archive a profile")
    p_profile_archive.add_argument("profile_id")
    p_profile_archive.add_argument("--baseurl", default=None)
    p_profile_archive.add_argument("--json", action="store_true")
    p_profile_unarchive = profile_sub.add_parser("unarchive", help="unarchive a profile")
    p_profile_unarchive.add_argument("profile_id")
    p_profile_unarchive.add_argument("--baseurl", default=None)
    p_profile_unarchive.add_argument("--json", action="store_true")

    p_project = sub.add_parser("project", help="bind a project root to a memory profile: bind | run")
    project_sub = p_project.add_subparsers(dest="project_command", required=True)
    p_project_bind = project_sub.add_parser(
        "bind",
        help="bind a project root to an existing profile in the app home's project-bindings.json",
    )
    p_project_bind.add_argument(
        "--root",
        required=True,
        help="the absolute project directory to bind (realpath-canonicalized; symlinks/junctions refused)",
    )
    p_project_bind.add_argument("--profile", required=True, help="an existing profile id to bind the root to")
    p_project_bind.add_argument(
        "--replace",
        action="store_true",
        help="rebind a root that is already bound to a different profile (previous value backed up)",
    )
    p_project_bind.add_argument("--baseurl", default=None)
    p_project_run = project_sub.add_parser(
        "run",
        help="launch a host command inside a bound project with the bound profile",
    )
    p_project_run.add_argument(
        "--root",
        required=True,
        help="the bound project directory (must match a binding exactly)",
    )
    p_project_run.add_argument("host_argv", nargs="*", help="the host command and its arguments, after '--'")

    p_hook = sub.add_parser("hook", help="manage a host hook (host adapter plugin lifecycle)")
    p_hook.add_argument(
        "hook_command",
        choices=("install", "uninstall", "status", "disable", "enable"),
        help="install writes the plugin into the host config root; "
        "uninstall removes it; disable/enable rename it to the non-loading "
        "*.ts.disabled suffix (the bundle switch); status reports the "
        "install state and daemon reachability",
    )
    p_hook.add_argument(
        "host",
        choices=("opencode", "claude_code"),
        help="the host whose hook to manage (no default — installing a hook "
        "writes into that host's config directory/files, so the choice is "
        "always explicit)",
    )

    p_hook_event = sub.add_parser("_hook-event", help=argparse.SUPPRESS)
    p_hook_event.add_argument("--host", required=True, choices=tuple(HOOK_HOSTS))

    p_host = sub.add_parser("host", help="manage a host adapter (install | uninstall | status)")
    host_common = argparse.ArgumentParser(add_help=False)
    host_common.add_argument(
        "--host",
        required=True,
        choices=tuple(HOOK_HOSTS),
        help="the host adapter to operate on",
    )
    host_verbs = p_host.add_subparsers(dest="host_command", required=True)
    host_verbs.add_parser("install", parents=[host_common], help="install the host adapter's hook")
    host_verbs.add_parser("uninstall", parents=[host_common], help="remove the host adapter's hook")
    p_host_status = host_verbs.add_parser(
        "status", parents=[host_common], help="report the host adapter's install state"
    )
    p_host_status.add_argument(
        "--json",
        action="store_true",
        help="emit the full status payload as JSON (structure, capture "
        "evidence observations and the manual trust step)",
    )

    p_mcp = sub.add_parser("mcp", help="run the MCP stdio gateway (JSON-RPC over stdin/stdout)")
    p_mcp.add_argument("--baseurl", default=None, help="daemon base URL override")

    p_instructions = sub.add_parser(
        "instructions",
        help="print the paste-ready memory protocol block for a surface without a hook",
    )
    p_instructions.add_argument(
        "--surface",
        required=True,
        choices=instructions.SURFACES,
        help="the surface the block is pasted into: claude_chat / chatgpt read it "
        "from account-level preference fields this tool cannot write, claude_code "
        "keeps it with the session without one, generic is the block the MCP "
        "handshake itself serves",
    )
    return parser


def _configure_stdio() -> None:
    """Render stored text as UTF-8 on any console code page or redirect."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except OSError, ValueError:
            pass


def main(argv: list[str] | None = None) -> int:
    _configure_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "init":
        return cmd_init(args)
    if args.command == "up":
        return cmd_up(args)
    if args.command == "on":
        return cmd_on(args)
    if args.command == "off":
        return cmd_off(args)
    if args.command == "status":
        return cmd_status(args)
    if args.command == "doctor":
        return cmd_doctor(args)
    if args.command == "migrate":
        return cmd_migrate(args)
    if args.command == "maintain":
        return cmd_maintain(args)
    if args.command == "recall":
        return cmd_recall(args)
    if args.command == "remember":
        return cmd_remember(args)
    if args.command == "import":
        return cmd_import(args)
    if args.command == "dream":
        return cmd_dream(args)
    if args.command == "forget":
        return cmd_forget(args)
    if args.command == "config":
        if args.config_command == "repair-dream-route":
            return cmd_repair_dream_route(args)
        return cmd_config(args) if args.config_command != "rollback" else cmd_config_rollback(args)
    if args.command == "profile":
        return cmd_profile(args)
    if args.command == "credential":
        return cmd_credential(args)
    if args.command == "project":
        return cmd_project(args)
    if args.command == "uninstall":
        return cmd_uninstall(args)
    if args.command == "hook":
        return cmd_hook(args)
    if args.command == "host":
        return cmd_host(args)
    if args.command == "_hook-event":
        return cmd_hook_event(args)
    if args.command == "mcp":
        return cmd_mcp(args)
    if args.command == "instructions":
        return cmd_instructions(args)
    parser.print_help(file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
