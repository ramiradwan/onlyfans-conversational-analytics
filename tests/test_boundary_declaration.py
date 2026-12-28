"""Permanent controls for the protected-impact pull-request declaration gate."""

from __future__ import annotations

import copy
import datetime as dt
import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from tools import check_boundary_declaration
from tools.check_boundary_declaration import (
    BoundaryDeclarationError,
    DEFAULT_MANIFEST_PATH,
    classify_architecture_impact,
    load_manifest,
    validate_gate,
)

pytestmark = [pytest.mark.ci_tier('fast')]


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "boundary_declaration"
MANIFEST = load_manifest(DEFAULT_MANIFEST_PATH)
TEMPLATE_BODY = (ROOT / ".github" / "pull_request_template.md").read_text(encoding="utf-8")


def _body(
    dispositions: str = "N/A",
    *,
    rationale: str = "N/A",
    actual: str = "N/A",
    evidence: str = "N/A",
) -> str:
    return f"""# Pull request

## Architecture impact

Architecture rationale:
{rationale}

Potentially affected invariant dispositions:
{dispositions}

Invariant / boundary actually affected:
{actual}

Safety evidence:
{evidence}
"""


def _with_exception() -> dict:
    manifest = copy.deepcopy(MANIFEST)
    path = FIXTURES.parent / "architecture_boundaries" / "valid_exception.json"
    manifest["exceptions"].append(json.loads(path.read_text(encoding="utf-8")))
    return manifest


def _manifest_for_fixture(fixture: dict[str, object]) -> dict[str, object]:
    manifest = copy.deepcopy(MANIFEST)
    if fixture.get("expired_temporary_exception"):
        manifest["exceptions"].append(
            {
                "source": "app/persistence/factory.py",
                "target": "app.analytics",
                "rule": "rule-persistence-factory-no-analytics",
                "reason": "Permanent protected-impact fixture for an expired exception.",
                "status": "temporary_exception",
                "introduced_by": "test fixture",
                "tracking_issue": "TEST-PROTECTED-IMPACT-EXPIRED",
                "expires": "2020-01-01",
                "removal_task": "TEST-PROTECTED-IMPACT-EXPIRED",
            }
        )
    if fixture.get("duplicate_exception_identity"):
        manifest = _with_exception()
        manifest["exceptions"].append(copy.deepcopy(manifest["exceptions"][-1]))
    return manifest


def _fixture(name: str) -> dict[str, object]:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


def test_template_is_the_exact_stable_architecture_impact_section() -> None:
    assert TEMPLATE_BODY == _body()


def test_presentation_only_frontend_change_reports_context_without_evidence() -> None:
    impact, errors = validate_gate(
        ["frontend/src/components/ConversationCard.tsx"], TEMPLATE_BODY, MANIFEST
    )
    assert impact.as_dict() == {
        "maximum_zone": "green",
        "affected_modules": ["bridge-presentation"],
        "potentially_affected_invariants": [],
        "affected_rules": [],
        "exceptions_changed": [],
        "unclassified_paths": [],
    }
    assert not errors


def test_frontend_store_maintenance_is_yellow_context_without_evidence() -> None:
    impact, errors = validate_gate(
        ["frontend/src/store/session.ts"], TEMPLATE_BODY, MANIFEST
    )
    assert impact.maximum_zone == "yellow"
    assert impact.affected_modules == ("bridge-orchestration",)
    assert not impact.potentially_affected_invariants
    assert not errors


def test_red_extension_asset_alone_is_context_not_protected_impact() -> None:
    impact, errors = validate_gate(["extension/icons/icon.svg"], TEMPLATE_BODY, MANIFEST)
    assert impact.maximum_zone == "red"
    assert impact.affected_modules == ("agent-runtime",)
    assert not impact.potentially_affected_invariants
    assert not errors


def test_dot_prefixed_ci_path_keeps_its_manifest_classification() -> None:
    impact, errors = validate_gate(["./.github/workflows/ci.yml"], _body(
        "release-integrity:\nnot affected\nrationale: This test only proves path normalization."
    ), MANIFEST)
    assert impact.maximum_zone == "red"
    assert impact.affected_modules == ("ci-workflows",)
    assert impact.potentially_affected_invariants == ("release-integrity",)
    assert not errors


def test_graph_identity_mapping_requires_an_explicit_disposition() -> None:
    impact, errors = validate_gate(["app/analytics/identity.py"], TEMPLATE_BODY, MANIFEST)
    assert impact.maximum_zone == "orange"
    assert impact.potentially_affected_invariants == ("graph-identity",)
    assert any("N/A is not a valid disposition" in error for error in errors)


def test_not_affected_graph_identity_with_rationale_does_not_need_evidence() -> None:
    body = _body(
        "graph-identity:\nnot affected\nrationale: Comment-only clarification; graph identifiers and executable code are unchanged."
    )
    _, errors = validate_gate(["app/analytics/identity.py"], body, MANIFEST)
    assert not errors


def test_affected_graph_identity_requires_rationale_declaration_and_evidence() -> None:
    body = _body(
        "graph-identity:\naffected",
        rationale="The identifier derivation changes while retaining canonical-ID determinism.",
        actual="graph-identity",
        evidence="python -m pytest tests/stateful/test_analytics_determinism.py",
    )
    _, errors = validate_gate(["app/analytics/identity.py"], body, MANIFEST)
    assert not errors


def test_affected_invariant_identifier_spoof_is_not_a_boundary_declaration() -> None:
    body = _body(
        "graph-identity:\naffected",
        rationale="The identifier derivation changes while retaining canonical-ID determinism.",
        actual="foo_graph-identity_bar",
        evidence="python -m pytest tests/stateful/test_analytics_determinism.py",
    )
    _, errors = validate_gate(["app/analytics/identity.py"], body, MANIFEST)
    assert any("must name affected invariant 'graph-identity'" in error for error in errors)


def test_enforced_rule_definition_change_requires_evidence() -> None:
    previous = copy.deepcopy(MANIFEST)
    current = copy.deepcopy(MANIFEST)
    rule = next(
        rule
        for rule in current["rules"]
        if rule["id"] == "rule-canonical-persistence-no-upward"
    )
    rule["description"] += " Changed boundary definition."

    impact, errors = validate_gate(
        ["docs/architecture-boundaries.json"], TEMPLATE_BODY, current, base_manifest=previous
    )
    assert impact.affected_rules == ("rule-canonical-persistence-no-upward",)
    assert any("Safety evidence" in error for error in errors)


def test_enforced_rule_identifier_spoof_is_not_a_boundary_declaration() -> None:
    previous = copy.deepcopy(MANIFEST)
    current = copy.deepcopy(MANIFEST)
    rule_id = "rule-canonical-persistence-no-upward"
    rule = next(rule for rule in current["rules"] if rule["id"] == rule_id)
    rule["description"] += " Changed boundary definition."
    body = _body(
        rationale="The dependency boundary definition changes with an explicit review.",
        actual=f"foo_{rule_id}_bar",
        evidence="python -m pytest tests/test_architecture_contracts.py",
    )

    _, errors = validate_gate(
        ["docs/architecture-boundaries.json"], body, current, base_manifest=previous
    )
    assert any(f"must name affected rule '{rule_id}'" in error for error in errors)


def test_exception_ledger_change_requires_evidence() -> None:
    previous = _with_exception()
    current = copy.deepcopy(previous)
    current["exceptions"][-1]["reason"] += " Updated rationale."

    impact, errors = validate_gate(
        ["docs/architecture-boundaries.json"], TEMPLATE_BODY, current, base_manifest=previous
    )
    assert impact.exceptions_changed == (
        "rule-persistence-factory-no-analytics: app/persistence/factory.py -> app.analytics",
    )
    assert any("Safety evidence" in error for error in errors)


def test_exception_addition_and_removal_each_require_evidence() -> None:
    added = _with_exception()
    for previous, current in ((MANIFEST, added), (added, MANIFEST)):
        impact, errors = validate_gate(
            ["docs/architecture-boundaries.json"], TEMPLATE_BODY, current, base_manifest=previous
        )
        assert impact.exceptions_changed
        assert any("Safety evidence" in error for error in errors)


@pytest.mark.parametrize(
    ("opener", "inner_fence", "closer"),
    [
        ("````markdown", "```", "````"),
        ("~~~~markdown", "~~~", "~~~~"),
        ("````markdown", "~~~~", "````"),
        ("~~~~markdown", "```", "~~~~"),
    ],
)
def test_declaration_inside_long_or_mismatched_fence_is_invisible(
    opener: str, inner_fence: str, closer: str
) -> None:
    body = f"{opener}\n{inner_fence}\n{_body()}\n{inner_fence}\n{closer}\n"
    _, errors = validate_gate(["frontend/src/components/ConversationCard.tsx"], body, MANIFEST)
    assert any("missing the exact '## Architecture impact' section" in error for error in errors)


def test_whole_architecture_impact_section_indented_as_code_is_invisible() -> None:
    body = "\n".join(
        f"    {line}" if line else line for line in _body().splitlines()
    )
    _, errors = validate_gate(["frontend/src/components/ConversationCard.tsx"], body, MANIFEST)
    assert any("missing the exact '## Architecture impact' section" in error for error in errors)


def test_real_declaration_after_an_indented_code_example_is_recognized() -> None:
    indented_example = "\n".join(
        f"    {line}" if line else line for line in _body().splitlines()
    )
    body = f"{indented_example}\n\n{_body()}"
    _, errors = validate_gate(["frontend/src/components/ConversationCard.tsx"], body, MANIFEST)
    assert not errors


def test_indented_disposition_continuation_under_a_real_field_is_preserved() -> None:
    body = _body(
        "    graph-identity:\n    not affected\n    rationale: Comment-only clarification; graph identifiers and executable code are unchanged."
    )
    _, errors = validate_gate(["app/analytics/identity.py"], body, MANIFEST)
    assert not errors


@pytest.mark.parametrize(
    "fixture_name",
    [
        "protected_impact_na_evidence",
        "matched_invariant_na_disposition",
        "matched_invariant_not_affected_without_rationale",
        "unclassified_production_path",
        "expired_temporary_exception",
        "duplicate_disposition",
        "unknown_disposition",
        "template_boilerplate",
        "duplicate_section",
        "duplicate_field",
        "duplicate_exception_identity",
    ],
)
def test_permanent_invalid_declaration_fixtures_are_rejected(fixture_name: str) -> None:
    fixture = _fixture(fixture_name)
    manifest = _manifest_for_fixture(fixture)
    _, errors = validate_gate(
        fixture["changed_files"],
        fixture["body"],
        manifest,
        reference_date=dt.date(2026, 9, 10),
    )
    assert any(fixture["expected_diagnostic"].lower() in error.lower() for error in errors), errors


@pytest.mark.parametrize(
    "path",
    [
        "app/analytics/message_analysis/follow.py",
        "app/analytics/message_analysis/read.py",
        "app/analytics/sql/0053_message_analysis.sql",
        "app/persistence/sql/0045_change_location_history.sql",
        "app/analytics/graph_export.py",
    ],
)
def test_analysis_changes_require_review_of_source_and_result_consistency(path: str) -> None:
    impact = classify_architecture_impact([path], MANIFEST)
    assert {
        "deletion-closure",
        "derived-referential-closure",
        "derived-state-determinism",
        "projection-publication-revision",
        "projection-reproducibility",
        "provenance-integrity",
    } <= set(impact.potentially_affected_invariants)


def test_deleted_module_keeps_previous_ownership_without_excusing_a_surviving_file() -> None:
    path = "app/analytics/source_snapshot.py"
    previous = classify_architecture_impact([path], MANIFEST)
    current = copy.deepcopy(MANIFEST)
    owner = next(module for module in current["modules"] if path in module["path_patterns"])
    owner["path_patterns"].remove(path)
    impact = classify_architecture_impact([path], current, base_manifest=MANIFEST, deleted=frozenset({path}))
    assert impact == previous
    assert impact.affected_modules == ("analytics-semantic-foundation",)
    assert "derived-state-determinism" in impact.potentially_affected_invariants
    assert classify_architecture_impact([path], current, base_manifest=MANIFEST).unclassified_paths == (path,)


def test_unclassified_path_is_reported_deterministically_even_with_other_paths() -> None:
    impact = classify_architecture_impact(
        ["frontend/src/components/ConversationCard.tsx", "app/new_runtime/worker.py"], MANIFEST
    )
    assert impact.maximum_zone == "green"
    assert impact.unclassified_paths == ("app/new_runtime/worker.py",)


def test_cli_accepts_explicit_changed_file_and_body_file_without_network(tmp_path: Path) -> None:
    body_file = tmp_path / "pr-body.md"
    body_file.write_text(TEMPLATE_BODY, encoding="utf-8")
    result = subprocess.run(
        [
            sys.executable,
            "tools/check_boundary_declaration.py",
            "--changed-file",
            "frontend/src/components/ConversationCard.tsx",
            "--pr-body-file",
            str(body_file),
        ],
        cwd=ROOT,
        text=True,
        capture_output=True,
    )
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout.split("Architecture impact declaration passed.")[0])
    assert report["architecture_impact"]["maximum_zone"] == "green"


@pytest.fixture
def base_repository(tmp_path: Path) -> Path:
    subprocess.run(["git", "init", str(tmp_path)], check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-c", "user.name=Boundary test",
            "-c", "user.email=boundary@example.invalid",
            "-c", "commit.gpgsign=false",
            "commit", "--allow-empty", "-m", "Before architecture baseline",
        ],
        cwd=tmp_path,
        check=True,
        capture_output=True,
    )
    return tmp_path


def test_git_diff_classifies_both_sides_of_a_rename(
    base_repository: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(check_boundary_declaration, "ROOT", base_repository)
    old = base_repository / "old.py"
    old.write_text("value = 1", encoding="utf-8")
    subprocess.run(["git", "add", "old.py"], cwd=base_repository, check=True)
    subprocess.run(
        ["git", "-c", "user.name=Boundary test", "-c", "user.email=boundary@example.invalid",
         "-c", "commit.gpgsign=false", "commit", "-m", "Original module"],
        cwd=base_repository, check=True, capture_output=True,
    )
    subprocess.run(["git", "mv", "old.py", "new module.py"], cwd=base_repository, check=True)
    assert check_boundary_declaration._git_changed_files("HEAD", None) == {"old.py": "D", "new module.py": "A"}
    assert check_boundary_declaration._git_changed_files("HEAD", "HEAD") == {}


def test_first_manifest_introduction_requires_all_governance_disclosures(
    base_repository: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as context:
        context.setattr(check_boundary_declaration, "ROOT", base_repository)
        previous = check_boundary_declaration._git_manifest_at("HEAD")
    assert previous == {}

    changed_paths = ["docs/architecture-boundaries.json"]
    introduced = _with_exception()
    impact, errors = validate_gate(
        changed_paths, TEMPLATE_BODY, introduced, base_manifest=previous
    )
    assert set(impact.affected_rules) == {
        rule["id"]
        for rule in MANIFEST["rules"]
        if rule["enforcement"]["status"] == "enforced"
    }
    assert set(impact.authority_changes) == {module["id"] for module in MANIFEST["modules"]}
    assert set(impact.invariant_definition_changes) == {
        invariant["id"] for invariant in MANIFEST["semantic_invariants"]
    }
    assert impact.protected_mapping_changed
    assert impact.exceptions_changed
    assert any("Safety evidence" in error for error in errors)

    body = _body(
        rationale="Introduce the machine architecture baseline and its review controls.",
        actual="; ".join((*impact.affected_rules, "authority", "invariant", "mapping", "exception")),
        evidence="python -m pytest tests/test_boundary_declaration.py tests/test_architecture_boundaries.py",
    )
    _, errors = validate_gate(changed_paths, body, introduced, base_manifest=previous)
    assert not errors


def test_missing_base_ref_is_not_treated_as_an_initial_manifest(
    base_repository: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(check_boundary_declaration, "ROOT", base_repository)
    with pytest.raises(BoundaryDeclarationError, match="cannot read base architecture manifest"):
        check_boundary_declaration._git_manifest_at("missing-architecture-base-ref")


@pytest.mark.parametrize("content", ["{broken-json", "[]", "null"])
def test_malformed_existing_base_manifest_is_not_treated_as_an_initial_manifest(
    base_repository: Path, monkeypatch: pytest.MonkeyPatch, content: str
) -> None:
    manifest_path = base_repository / "docs" / "architecture-boundaries.json"
    manifest_path.parent.mkdir()
    manifest_path.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", "docs/architecture-boundaries.json"], cwd=base_repository, check=True)
    subprocess.run(
        [
            "git",
            "-c", "user.name=Boundary test",
            "-c", "user.email=boundary@example.invalid",
            "-c", "commit.gpgsign=false",
            "commit", "-m", "Invalid existing baseline",
        ],
        cwd=base_repository,
        check=True,
        capture_output=True,
    )
    monkeypatch.setattr(check_boundary_declaration, "ROOT", base_repository)
    with pytest.raises(BoundaryDeclarationError, match="cannot read base architecture manifest"):
        check_boundary_declaration._git_manifest_at("HEAD")


def test_required_backend_job_runs_the_pull_request_gate_with_local_inputs() -> None:
    workflow = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))
    job = workflow["jobs"]["candidate-preflight"]
    assert "candidate-preflight" in workflow["jobs"]["required-ci-gate"]["needs"]
    assert "if" not in job and not job.get("continue-on-error")
    checkout = next(
        step
        for step in job["steps"]
        if str(step.get("uses") or "").startswith("actions/checkout@")
    )
    assert checkout["with"]["fetch-depth"] == 0
    assert checkout["with"]["ref"] == "${{ env.PRODUCT_SHA }}"

    step = next(
        step
        for step in job["steps"]
        if step.get("name") == "Check protected architecture impact declaration"
    )
    assert step["if"] == "github.event_name == 'pull_request'"
    command = step["run"]
    assert "tools/check_boundary_declaration.py" in command
    assert '--event-path "$GITHUB_EVENT_PATH"' in command
    assert "github.event.pull_request.base.sha" in command
    assert "github.event.pull_request.head.sha" in command
