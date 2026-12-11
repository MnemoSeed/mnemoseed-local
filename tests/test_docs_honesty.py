"""Docs honesty invariants.

The public overview, linked guide, and Chinese MVP docs make product claims;
these tests pin the claims that drifted from shipped reality, so a stale claim
cannot silently return. They assert documented surface, not editorial wording.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
README = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
GUIDE_PATH = REPO_ROOT / "docs" / "guide.md"
GUIDE = GUIDE_PATH.read_text(encoding="utf-8")
PUBLIC_TEXT = "\n".join((README, GUIDE))
ZH_README = (REPO_ROOT / "docs" / "zh" / "README.md").read_text(encoding="utf-8")
ZH_MVP = (REPO_ROOT / "docs" / "zh" / "MVP.md").read_text(encoding="utf-8")
ZH_DESIGN_07 = (REPO_ROOT / "docs" / "zh" / "design" / "07-durability-and-reliability.md").read_text(
    encoding="utf-8"
)


def test_readme_does_not_teach_the_removed_supervisor_chain() -> None:
    for gone in (
        "## Daemon supervision (optional)",
        "supervise.ps1",
        'Register-ScheduledTask -TaskName "MnemoSeedLocalDaemon"',
    ):
        assert gone not in PUBLIC_TEXT, f"Public docs still teach the removed supervisor chain: {gone!r}"


def test_readme_documents_manual_restart_recovery() -> None:
    assert "does not auto-restart" in GUIDE
    assert "mnemoseed-local up" in GUIDE


def test_readme_does_not_claim_opus_class_local_inference() -> None:
    assert "Opus-class" not in PUBLIC_TEXT


def test_readme_does_not_claim_no_model_runs_at_ingest() -> None:
    lowered = PUBLIC_TEXT.lower()
    for gone in (
        "no model at ingest",
        "no model runs at ingest",
        "no model runs on ingest",
    ):
        assert gone not in lowered, f"Public docs still claim no model runs at ingest: {gone!r}"


def test_readme_does_not_claim_memory_plaintext_never_leaves_local_storage() -> None:
    lowered = PUBLIC_TEXT.lower()
    for gone in ("never leaves the machine", "never leaves the disk"):
        assert gone not in lowered, f"Public docs still claim plaintext {gone}: {gone!r}"


def test_readme_does_not_attribute_prev_version_id_to_corrections_or_supersedes() -> None:
    lowered = PUBLIC_TEXT.lower()
    sentences = [
        sentence
        for sentence in re.split(r"[.!?]", " ".join(lowered.split()))
        if "prev_version_id" in sentence
    ]
    assert "prev_version_id" in GUIDE, "The linked guide must document the version-history field"
    assert sentences, "Public docs must document prev_version_id for this rule to hold"
    for sentence in sentences:
        assert "correction" not in sentence, (
            f"Public docs credit prev_version_id to a correction: {sentence!r}"
        )
        assert "supersed" not in sentence, f"Public docs credit prev_version_id to a supersede: {sentence!r}"


def test_readme_names_the_not_yet_surface() -> None:
    assert "What it does NOT do yet" in README
    lowered = PUBLIC_TEXT.lower()
    assert "learns from mistakes" not in lowered


def test_zh_readme_acknowledges_the_shipped_console() -> None:
    assert "没有控制台" not in ZH_README
    assert "控制台" in ZH_README


def test_design_07_contains_no_supervisor_chain_teaching() -> None:
    for gone in (
        "## Daemon supervision (optional)",
        "supervise.ps1",
        "AtLogOn",
        "bounded wrapper",
    ):
        assert gone not in ZH_DESIGN_07, f"design/07 still teaches the removed supervisor chain: {gone!r}"


def test_readme_documents_the_daemon_credential_boundary() -> None:
    assert "## Daemon credential" in GUIDE
    assert "mnemoseed-local credential rotate" in GUIDE
    assert "uninstall --purge" in GUIDE
    assert "does **not** defend against" in GUIDE
    # naming discipline: the credential is never called a token
    lowered = PUBLIC_TEXT.lower()
    for phrase in ("bearer token", "auth token", "access token", "refresh token"):
        assert phrase not in lowered, f"Public docs still call the daemon credential a token: {phrase!r}"


def test_design_04_documents_the_credential_boundary_and_its_threat_model() -> None:
    design_04 = (REPO_ROOT / "docs" / "zh" / "design" / "04-trust-boundary-and-config.md").read_text(
        encoding="utf-8"
    )
    for anchor in (
        "3.1.1 daemon 凭据边界",
        "3.1.2 威胁模型诚实边界",
        "daemon.credential.key",
        "credential rotate",
        "auth_support.py",
        "通配符 bind + 无 TLS = 凭据局域网裸奔",
    ):
        assert anchor in design_04, f"design/04 must document {anchor!r}"


def test_design_05_replaces_the_no_token_claim() -> None:
    design_05 = (REPO_ROOT / "docs" / "zh" / "design" / "05-host-integration.md").read_text(encoding="utf-8")
    assert "本地 daemon 凭据" in design_05
    assert "没有账号体系、也没有 OAuth 流程" in design_05


def test_package_docstring_does_not_claim_no_console() -> None:
    from mnemoseed_local import __doc__ as pkg_doc

    assert pkg_doc is not None
    assert "no console" not in pkg_doc


def test_readme_tools_line_matches_the_gateway_tool_schemas() -> None:
    """The documented verbs line is the tool surface's contract: every tool the
    gateway serves appears with its required parameters unmarked and its
    optional ones marked, exactly as its inputSchema declares."""
    from mnemoseed_local.mcp_gateway.server import TOOLS

    documented = {
        name: [part.strip() for part in params.split(",") if part.strip()]
        for name, params in re.findall(r"`(\w+)\(([^)]*)\)`", GUIDE)
    }
    assert documented, "The linked guide must spell out the gateway tools"

    for tool in TOOLS:
        schema = tool["inputSchema"]
        required = schema.get("required", [])
        optional = [name for name in schema["properties"] if name not in required]
        expected = [*required, *(f"{name}?" for name in optional)]
        assert documented.get(tool["name"]) == expected, tool["name"]


def test_zh_readme_uses_the_manual_dream_subcommand() -> None:
    assert "mnemoseed-local dream once" in ZH_README
    assert "dream --once" not in ZH_README


def test_documented_manual_dream_command_matches_cli_parser() -> None:
    from mnemoseed_local.cli import build_parser

    parser = build_parser()
    args = parser.parse_args(["dream", "once"])
    assert (args.command, args.dream_command) == ("dream", "once")

    with pytest.raises(SystemExit) as error:
        parser.parse_args(["dream", "--once"])
    assert error.value.code == 2


def test_documented_migration_commands_match_the_cli_parser() -> None:
    from mnemoseed_local.cli import build_parser

    parser = build_parser()
    for argv in (["migrate"], ["migrate", "--dry-run"], ["migrate", "--replace-snapshot"]):
        assert parser.parse_args(argv).command == "migrate"

    assert "mnemoseed-local migrate --dry-run" in README
    assert "mnemoseed-local migrate`" in README
    assert "--replace-snapshot" in README
    assert "migration-snapshot" in README


def test_readme_states_the_two_consequences_of_migrating() -> None:
    """One read path, the migration it requires first, and the store's recency."""
    assert "`[recall] path` defaults to `split`" in README
    assert "must be migrated" in README
    assert "direct scan" in README and "no longer exists" in README
    assert "intentionally left newer" in README


def test_guide_documents_the_score_coverage_troubleshooting_entry() -> None:
    """The entry carries the whole recovery, not only the rollback.

    Copying a snapshot back restores the dataset; it restores no weight on its
    own, because the score store the migration left behind still claims a
    complete seed. The entry has to carry the deletion that makes the seed run
    again and the rebuild that verifies it.
    """
    assert "### Score coverage" in GUIDE
    section = GUIDE.split("### Score coverage", 1)[1].split("\n### ", 1)[0]
    assert "mnemoseed-local status" in section
    assert "mnemoseed-local doctor" in section
    assert "migration-snapshot" in section
    assert "scores.db" in section
    assert "scores.db-wal" in section
    assert "mnemoseed-local migrate --replace-snapshot" in section
    assert "discard" in section.lower()
    assert "report no coverage" in section
    assert "restore the weights" not in section


def test_guide_documents_the_dataset_identity_section() -> None:
    """The mismatch sentence points here, so the recovery has to be written here."""
    assert "### Dataset identity" in GUIDE
    section = GUIDE.split("### Dataset identity", 1)[1].split("\n### ", 1)[0]
    for state in ("match", "replaced", "unknown"):
        assert state in section
    assert "mnemoseed-local status" in section
    assert "mnemoseed-local doctor" in section
    assert "/healthz" in section
    assert "scores.db" in section
    assert "mnemoseed-local migrate" in section
    assert "Nothing in the product re-pairs this" in section, "the mismatch has no automatic remedy"
    # The store that no longer matches its dataset is not repaired by the
    # migration, which refuses an already-rebuilt dataset.
    assert "restoring the paired `scores.db`" in section
    # A self-check builds the stack, so it can perform the startup adoption.
    assert "self-check that can pair an unpaired home" in section


def test_zh_mvp_does_not_claim_manual_only_dream() -> None:
    assert "dream --once（手动）" not in ZH_MVP


def test_zh_mvp_does_not_defer_installation() -> None:
    assert "一键安装属后续阶段" not in ZH_MVP


def test_overview_links_to_the_complete_guide_and_valid_sections() -> None:
    """Entry navigation must keep relocated details reachable from the overview."""
    links = re.findall(r"\]\((docs/guide\.md(?:#[^)]+)?)\)", README)
    assert "docs/guide.md" in links, "The overview must link directly to the complete guide"
    assert GUIDE_PATH.is_file()
    anchors = {
        re.sub(r"[^\w -]", "", heading.lower()).replace(" ", "-")
        for heading in re.findall(r"^#{1,6} +(.+)$", GUIDE, flags=re.MULTILINE)
    }
    for link in links:
        if "#" in link:
            assert link.split("#", 1)[1] in anchors, f"Broken guide entry point: {link}"
    for anchor in ("host-setup", "dream-model-setup", "mcp-gateway", "daemon-credential", "daemon-lifecycle"):
        assert f"docs/guide.md#{anchor}" in links, f"The overview must expose {anchor}"
    assert "](../README.md)" in GUIDE, "The guide must link back to the overview"


def test_public_docs_use_the_source_install_route_and_correct_manual_dream_command() -> None:
    for document in (README, GUIDE):
        assert "uv tool install --python 3.14 --force --with zstandard ." in document
        assert "uv tool install --with zstandard ." in document
        assert "init --mode capture-recall" in document
        assert "not yet published" in document and "PyPI" in document
        assert "mnemoseed-local dream once" in document
        assert "dream --once" not in document
    assert GUIDE.index("## Install from source") < GUIDE.index("## Package-index installers")


def test_public_docs_explain_the_local_path_extra_form() -> None:
    assert 'uv tool install --from <path> "mnemoseed-local[codex]"' in GUIDE
    assert "not-installed (missing extra)" in GUIDE
