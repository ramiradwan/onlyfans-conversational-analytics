"""Behavioural falsifiers for the Windows package workflow's release coordinates.

Each check is asserted against the workflow as written and then against a copy
with one thing changed, so a check that could only ever pass is visible as one
that no mutation turns red.
"""

from __future__ import annotations

import ast
import re
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest
import yaml

pytestmark = [pytest.mark.ci_tier('fast')]


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "windows-package.yml"
GATE_SCRIPT = "tools/legal-release-bindings/verify.mjs"
PACKAGE_BUILD_COMMAND = ".\\packaging\\build-windows.ps1"
SIGNING_ACTION = "azure/trusted-signing-action@"

# The two Legal coordinates are independent: the document is fetched at one and
# carries the other. Requiring them to be equal would refuse a valid release.
SOURCE_REVISION_INPUT = "legal_repository_revision"
FETCH_REVISION_INPUT = "legal_bindings_repository_revision"

# A name published into the job environment file, as the assignment a step
# writes there rather than as the variable a later step reads back.
ENVIRONMENT_FILE_WRITE = re.compile(r'"(?P<name>[A-Z][A-Z0-9_]*)=[^"\n]*"')

REQUIRED_INPUTS = (
    "product_revision",
    SOURCE_REVISION_INPUT,
    FETCH_REVISION_INPUT,
    "legal_bindings_path",
    "legal_bindings_digest",
)

# Each coordinate reaches the gate under its own name, so no two of them can
# resolve to one value.
COORDINATE_ENVIRONMENT = {
    "PRODUCT_REVISION": "${{ inputs.product_revision }}",
    "LEGAL_REPOSITORY_REVISION": "${{ inputs.legal_repository_revision }}",
    "LEGAL_BINDINGS_REPOSITORY_REVISION": (
        "${{ inputs.legal_bindings_repository_revision }}"
    ),
    "LEGAL_BINDINGS_PATH": "${{ inputs.legal_bindings_path }}",
    "LEGAL_BINDINGS_DIGEST": "${{ inputs.legal_bindings_digest }}",
}

# The dispatch ref and the declared revision reach the guard under their own
# names, so the guard compares the two the attestation later compares.
DISPATCH_ENVIRONMENT = {
    "REF_TYPE": "${{ github.ref_type }}",
    "REF_NAME": "${{ github.ref_name }}",
    "REF_COMMIT": "${{ github.sha }}",
    "PRODUCT_REVISION": "${{ inputs.product_revision }}",
}

# Credentials that do not exist yet. Absence must stop the release at the gate,
# which is what the gate's own suite exercises; this file only fixes the names.
CREDENTIAL_ENVIRONMENT = {
    "LEGAL_BINDINGS_REPOSITORY": "${{ secrets.LEGAL_BINDINGS_REPOSITORY }}",
    "LEGAL_BINDINGS_APP_ID": "${{ secrets.LEGAL_BINDINGS_APP_ID }}",
    "LEGAL_BINDINGS_APP_PRIVATE_KEY_B64": (
        "${{ secrets.LEGAL_BINDINGS_APP_PRIVATE_KEY_B64 }}"
    ),
    "LEGAL_BINDINGS_INSTALLATION_ID": "${{ secrets.LEGAL_BINDINGS_INSTALLATION_ID }}",
}


def _workflow_document() -> dict[str, Any]:
    document = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(document, dict), f"{WORKFLOW} is not a mapping document"
    return document


def _triggers(workflow: dict[str, Any]) -> dict[str, Any]:
    # PyYAML reads a bare ``on`` key as the boolean it also spells.
    trigger = workflow.get(True, workflow.get("on"))
    assert isinstance(trigger, dict), f"the workflow declares no trigger mapping: {trigger!r}"
    return trigger


def _jobs(workflow: dict[str, Any]) -> dict[str, Any]:
    jobs = workflow.get("jobs")
    assert isinstance(jobs, dict) and jobs, "the workflow declares no jobs"
    return jobs


def _steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    steps = job.get("steps") or []
    assert isinstance(steps, list)
    return [step for step in steps if isinstance(step, dict)]


def _build_job(workflow: dict[str, Any]) -> dict[str, Any]:
    """The job is identified by the release build it runs, not by its name."""

    names = sorted(
        name
        for name, job in _jobs(workflow).items()
        if any(PACKAGE_BUILD_COMMAND in str(step.get("run") or "") for step in _steps(job))
    )
    assert len(names) == 1, f"exactly one job must run {PACKAGE_BUILD_COMMAND}: {names}"
    return _jobs(workflow)[names[0]]


def _declaring_step(job: dict[str, Any], variable: str) -> str:
    """The run block of the step that publishes ``variable`` to the whole job.

    A job environment cannot read the runner context, so a path on ephemeral
    runner storage is written into the job environment file by a step. That
    step is what decides where the document is staged.
    """

    runs = [
        run
        for run in (str(step.get("run") or "") for step in _steps(job))
        if "GITHUB_ENV" in run
        and any(
            match.group("name") == variable
            for match in ENVIRONMENT_FILE_WRITE.finditer(run)
        )
    ]
    assert len(runs) == 1, (
        f"exactly one step must publish {variable} into the job environment, "
        f"found {len(runs)}"
    )
    return runs[0]


def _step_indexes(job: dict[str, Any], fragment: str) -> list[int]:
    return [
        index
        for index, step in enumerate(_steps(job))
        if fragment in str(step.get("run") or "")
    ]


def _gate_index(job: dict[str, Any]) -> int:
    gates = _step_indexes(job, GATE_SCRIPT)
    assert len(gates) == 1, f"the build job must run {GATE_SCRIPT} exactly once, found {len(gates)}"
    return gates[0]


def _gate_step(workflow: dict[str, Any]) -> dict[str, Any]:
    job = _build_job(workflow)
    return _steps(job)[_gate_index(job)]


def _assert_a_store_candidate_needs_a_dispatch(workflow: dict[str, Any]) -> None:
    """No trigger may start this workflow from repository movement alone."""

    triggers = _triggers(workflow)
    assert set(triggers) == {"workflow_dispatch"}, (
        "a Store candidate must be built from declared coordinates, not from a "
        f"repository event: {sorted(triggers)}"
    )


def _signing_job(workflow: dict[str, Any]) -> dict[str, Any]:
    """The job is identified by the credential it holds, not by its name."""

    names = sorted(
        name
        for name, job in _jobs(workflow).items()
        if any(SIGNING_ACTION in str(step.get("uses") or "") for step in _steps(job))
    )
    assert len(names) == 1, f"exactly one job must run {SIGNING_ACTION}: {names}"
    return _jobs(workflow)[names[0]]


def _dispatch_guard_index(job: dict[str, Any]) -> int:
    guards = [
        index
        for index, step in enumerate(_steps(job))
        if "REF_TYPE" in str(step.get("run") or "")
    ]
    assert len(guards) == 1, (
        f"exactly one step may qualify the dispatch ref, found {len(guards)}"
    )
    return guards[0]


def _assert_the_dispatch_ref_is_the_declared_release_tag(
    workflow: dict[str, Any],
) -> None:
    """A dispatch is only a release when it sits on the tag it declares.

    A branch dispatch checks out the declared revision and packages it, so
    nothing downstream of the build would notice; what it produces is an
    artifact named for a branch, off a run the attestation refuses on its
    coordinates after the installer is already signed. This refuses it first.
    """

    job = _build_job(workflow)
    index = _dispatch_guard_index(job)
    assert index == 0, (
        "the dispatch ref must be qualified before anything is retrieved, built "
        f"or signed, but the guard runs as step {index}"
    )
    guard = _steps(job)[index]
    environment = guard.get("env") or {}
    assert environment == DISPATCH_ENVIRONMENT, (
        f"the guard must read the dispatch ref and the declared revision: {environment}"
    )

    body = str(guard.get("run") or "")
    assert "$env:REF_TYPE -cne" in body, (
        f"the guard must refuse a ref that is not a tag: {body}"
    )
    assert "$env:REF_NAME -cnotmatch" in body, (
        f"the guard must refuse a tag outside the v* grammar: {body}"
    )
    assert "$env:PRODUCT_REVISION -cne $env:REF_COMMIT" in body, (
        "the guard must refuse a declared revision that is not the commit the "
        f"release tag carries: {body}"
    )


def _assert_the_signing_job_reads_the_declared_revision(
    workflow: dict[str, Any],
) -> None:
    """The job holding the signing credential must not follow the run's ref."""

    checkouts = [
        step
        for step in _steps(_signing_job(workflow))
        if str(step.get("uses", "")).startswith("actions/checkout@")
    ]
    assert len(checkouts) == 1, (
        f"the signing job must check out exactly once: {len(checkouts)}"
    )
    ref = (checkouts[0].get("with") or {}).get("ref")
    assert ref == "${{ inputs.product_revision }}", (
        "the signature verification scripts must come from the declared Product "
        f"revision, not from the ref the run happens to sit on: {ref!r}"
    )


def _assert_every_coordinate_is_required_and_defaulted_nowhere(
    workflow: dict[str, Any],
) -> None:
    inputs = _triggers(workflow)["workflow_dispatch"]["inputs"]
    assert sorted(inputs) == sorted(
        [*REQUIRED_INPUTS, "desktop_target", "desktop_input_revision"]
    ), sorted(inputs)
    desktop = inputs["desktop_input_revision"]
    assert desktop["type"] == "string" and desktop["required"] is False
    assert "default" not in desktop, "desktop revision carries a default"
    [gate] = [step for step in _steps(_build_job(workflow))
              if "DESKTOP_INPUT_REVISION" in step.get("env", {})]
    assert gate["if"] == "inputs.desktop_input_revision != '' || contains(github.ref_name, '-windows.')"
    assert gate["env"]["DESKTOP_INPUT_REVISION"] == "${{ inputs.desktop_input_revision }}"
    assert "tools/legal-release-bindings/desktop.mjs" in gate["run"]
    assert "publish-direct" not in workflow["jobs"]
    # The artifact-route choice is not a release coordinate. It cannot provide
    # defaults for the exact Product/Legal revisions, path or digest below.
    for name in REQUIRED_INPUTS:
        declaration = inputs[name]
        assert declaration.get("required") is True, f"{name} is not required"
        assert "default" not in declaration, (
            f"{name} carries a default, so a release can be dispatched without it"
        )


def _assert_the_gate_reads_each_coordinate_separately(workflow: dict[str, Any]) -> None:
    environment = _gate_step(workflow).get("env") or {}
    for name, expression in COORDINATE_ENVIRONMENT.items():
        assert environment.get(name) == expression, (
            f"the gate must read {name} from {expression}, not {environment.get(name)!r}"
        )
    supplied = [environment.get(name) for name in COORDINATE_ENVIRONMENT]
    assert len(set(supplied)) == len(supplied), (
        f"two release coordinates resolve to one value: {supplied}"
    )


def _assert_the_gate_names_the_retrieval_credential(workflow: dict[str, Any]) -> None:
    environment = _gate_step(workflow).get("env") or {}
    for name, expression in CREDENTIAL_ENVIRONMENT.items():
        assert environment.get(name) == expression, (
            f"the gate must read {name} from {expression}, not {environment.get(name)!r}"
        )


def _assert_the_gate_precedes_every_packaging_step(workflow: dict[str, Any]) -> None:
    job = _build_job(workflow)
    gate = _gate_index(job)
    packaging = _step_indexes(job, PACKAGE_BUILD_COMMAND)
    assert len(packaging) == 1, f"the build job must package exactly once: {packaging}"
    assert gate < packaging[0], (
        "the Legal bindings must be verified before packaging starts, not after "
        f"it: gate at {gate}, packaging at {packaging[0]}"
    )
    step = _steps(job)[gate]
    assert step.get("continue-on-error") in (None, False), (
        "a gate that continues on error cannot stop a release"
    )


def _assert_packaging_reads_only_the_verified_document(workflow: dict[str, Any]) -> None:
    job = _build_job(workflow)
    command = str(_steps(job)[_step_indexes(job, PACKAGE_BUILD_COMMAND)[0]].get("run"))
    assert "-LegalReleaseBindings" in command, (
        "the packaging step is not handed any Legal bindings, so the gate gates nothing"
    )
    assert "$env:LEGAL_BINDINGS_DOCUMENT" in command, (
        "the packaging step must read the document the gate staged, not another path"
    )
    staged = _declaring_step(job, "LEGAL_BINDINGS_DOCUMENT")
    assert "RUNNER_TEMP" in staged, (
        f"the verified document must be staged on ephemeral runner storage: {staged!r}"
    )
    assert "github.workspace" not in staged, staged
    assert "GITHUB_WORKSPACE" not in staged, staged


def _assert_the_checked_out_tree_is_the_declared_revision(
    workflow: dict[str, Any],
) -> None:
    checkouts = [
        step
        for step in _steps(_build_job(workflow))
        if str(step.get("uses", "")).startswith("actions/checkout@")
    ]
    assert len(checkouts) == 1, f"the build job must check out exactly once: {len(checkouts)}"
    with_block = checkouts[0].get("with") or {}
    assert with_block.get("ref") == "${{ inputs.product_revision }}", (
        "the build must check out the declared Product revision, not the ref the "
        f"run happens to sit on: {with_block.get('ref')!r}"
    )


def _assert_no_upload_carries_the_staged_document(workflow: dict[str, Any]) -> None:
    for job in _jobs(workflow).values():
        for step in _steps(job):
            if not str(step.get("uses", "")).startswith("actions/upload-artifact@"):
                continue
            path = str((step.get("with") or {}).get("path", ""))
            assert "LEGAL_BINDINGS_DOCUMENT" not in path, (
                f"an artifact upload carries the Legal bindings document: {path}"
            )
            assert "legal-release-bindings" not in path, (
                f"an artifact upload carries the Legal bindings document: {path}"
            )
            assert "PACKAGED_SIGNING_RULE" not in path, (
                f"an artifact upload carries the packaged signing rule: {path}"
            )
            assert "packaged-signing-rule" not in path, (
                f"an artifact upload carries the packaged signing rule: {path}"
            )


def test_a_repository_event_can_no_longer_produce_a_store_candidate() -> None:
    """Restoring the tag trigger turns the named check red."""

    workflow = _workflow_document()
    _assert_a_store_candidate_needs_a_dispatch(workflow)

    tagged = deepcopy(workflow)
    tagged[True] = {**_triggers(tagged), "push": {"tags": ["v*"]}}
    with pytest.raises(AssertionError, match="not from a repository event"):
        _assert_a_store_candidate_needs_a_dispatch(tagged)


def test_a_dispatch_off_the_declared_release_tag_never_reaches_the_build() -> None:
    """Moving, loosening or unanchoring the guard turns the named check red."""

    workflow = _workflow_document()
    _assert_the_dispatch_ref_is_the_declared_release_tag(workflow)

    late = deepcopy(workflow)
    steps = _build_job(late)["steps"]
    steps.insert(1, steps.pop(0))
    with pytest.raises(AssertionError, match="before anything is retrieved"):
        _assert_the_dispatch_ref_is_the_declared_release_tag(late)

    unanchored = deepcopy(workflow)
    guard = _steps(_build_job(unanchored))[0]
    guard["run"] = guard["run"].replace(
        "$env:PRODUCT_REVISION -cne $env:REF_COMMIT", "$false"
    )
    with pytest.raises(AssertionError, match="the commit the release tag carries"):
        _assert_the_dispatch_ref_is_the_declared_release_tag(unanchored)

    # PowerShell compares strings case-insensitively unless told otherwise, and
    # the attestation reads the same two values as exact lowercase.
    insensitive = deepcopy(workflow)
    guard = _steps(_build_job(insensitive))[0]
    guard["run"] = guard["run"].replace("$env:REF_TYPE -cne", "$env:REF_TYPE -ne")
    with pytest.raises(AssertionError, match="a ref that is not a tag"):
        _assert_the_dispatch_ref_is_the_declared_release_tag(insensitive)

    blind = deepcopy(workflow)
    _steps(_build_job(blind))[0]["env"].pop("REF_COMMIT")
    with pytest.raises(AssertionError, match="the dispatch ref and the declared"):
        _assert_the_dispatch_ref_is_the_declared_release_tag(blind)


def test_the_signing_job_reads_the_revision_the_build_packaged() -> None:
    """Letting the signing job follow the run's ref turns the named check red."""

    workflow = _workflow_document()
    _assert_the_signing_job_reads_the_declared_revision(workflow)

    floating = deepcopy(workflow)
    checkout = next(
        step
        for step in _steps(_signing_job(floating))
        if str(step.get("uses", "")).startswith("actions/checkout@")
    )
    del checkout["with"]["ref"]
    with pytest.raises(AssertionError, match="declared Product revision"):
        _assert_the_signing_job_reads_the_declared_revision(floating)


def test_every_release_coordinate_is_required_and_carries_no_default() -> None:
    """A default, or a dropped input, turns the named check red."""

    workflow = _workflow_document()
    _assert_every_coordinate_is_required_and_defaulted_nowhere(workflow)

    implicit = deepcopy(workflow)
    _triggers(implicit)["workflow_dispatch"]["inputs"]["desktop_input_revision"]["default"] = "main"
    with pytest.raises(AssertionError, match="desktop revision carries a default"):
        _assert_every_coordinate_is_required_and_defaulted_nowhere(implicit)

    for name in REQUIRED_INPUTS:
        defaulted = deepcopy(workflow)
        _triggers(defaulted)["workflow_dispatch"]["inputs"][name]["default"] = "main"
        with pytest.raises(AssertionError, match="carries a default"):
            _assert_every_coordinate_is_required_and_defaulted_nowhere(defaulted)

        optional = deepcopy(workflow)
        _triggers(optional)["workflow_dispatch"]["inputs"][name]["required"] = False
        with pytest.raises(AssertionError, match="is not required"):
            _assert_every_coordinate_is_required_and_defaulted_nowhere(optional)

        dropped = deepcopy(workflow)
        del _triggers(dropped)["workflow_dispatch"]["inputs"][name]
        with pytest.raises(AssertionError):
            _assert_every_coordinate_is_required_and_defaulted_nowhere(dropped)


def _prerequisite_route_jobs(workflow: dict[str, Any], target: str) -> set[str]:
    selected = set()
    for name, job in _jobs(workflow).items():
        expression = str(job.get("if", "true"))
        expression = expression.replace("inputs.desktop_target", repr(target))
        expression = expression.replace("&&", " and ").replace("||", " or ")
        expression = re.sub(r"\btrue\b", "True", expression)
        expression = re.sub(r"\bfalse\b", "False", expression)
        tree = ast.parse(expression, mode="eval")
        assert all(isinstance(node, (ast.Expression, ast.BoolOp, ast.And, ast.Or, ast.Compare,
            ast.Eq, ast.NotEq, ast.Constant)) for node in ast.walk(tree)), expression
        if eval(compile(tree, "<job-condition>", "eval"), {"__builtins__": {}}):
            selected.add(name)
    return selected


def test_prerequisite_check_cannot_select_build_sign_publication_or_credentials() -> None:
    workflow = _workflow_document()
    assert _prerequisite_route_jobs(workflow, "webview2-prerequisite-check") == {"prerequisite-check"}
    assert _prerequisite_route_jobs(workflow, "msix-direct") == {"build", "sign"}
    assert _prerequisite_route_jobs(workflow, "r2-credential-check") == {"prepare-credential-check", "credential-check"}
    diagnostic = _jobs(workflow)["prerequisite-check"]
    assert diagnostic["permissions"] == {"contents": "read"}
    assert "environment" not in diagnostic and "needs" not in diagnostic
    encoded = str(diagnostic)
    assert "secrets." not in encoded and "id-token" not in encoded
    assert diagnostic["timeout-minutes"] == 8
    uses = [step["uses"] for step in _steps(diagnostic) if "uses" in step]
    assert len(uses) == 1 and re.fullmatch(r"actions/checkout@[0-9a-f]{40}", uses[0])
    checkout = next(step for step in _steps(diagnostic) if "uses" in step)
    assert checkout["with"] == {"ref": "${{ inputs.product_revision }}", "persist-credentials": False}
    unguarded = deepcopy(workflow)
    unguarded["jobs"]["sign"]["if"] = "inputs.desktop_target != 'r2-credential-check'"
    assert "sign" in _prerequisite_route_jobs(unguarded, "webview2-prerequisite-check")


def test_the_two_legal_revisions_reach_the_gate_as_separate_coordinates() -> None:
    """Collapsing the fetch revision onto the source revision turns the named
    check red, which is what a workflow requiring the two to be equal does."""

    workflow = _workflow_document()
    _assert_the_gate_reads_each_coordinate_separately(workflow)

    collapsed = deepcopy(workflow)
    _gate_step(collapsed)["env"]["LEGAL_BINDINGS_REPOSITORY_REVISION"] = (
        "${{ inputs.legal_repository_revision }}"
    )
    with pytest.raises(AssertionError, match="must read LEGAL_BINDINGS_REPOSITORY_REVISION"):
        _assert_the_gate_reads_each_coordinate_separately(collapsed)


def test_the_gate_names_the_credential_it_fails_closed_without() -> None:
    """Dropping a secret from the gate step turns the named check red."""

    workflow = _workflow_document()
    _assert_the_gate_names_the_retrieval_credential(workflow)

    for name in CREDENTIAL_ENVIRONMENT:
        unbound = deepcopy(workflow)
        del _gate_step(unbound)["env"][name]
        with pytest.raises(AssertionError, match=f"must read {name}"):
            _assert_the_gate_names_the_retrieval_credential(unbound)


def test_the_bindings_are_verified_before_packaging_starts() -> None:
    """Moving the gate after packaging, deleting it, or letting it continue on
    error turns the named check red."""

    workflow = _workflow_document()
    _assert_the_gate_precedes_every_packaging_step(workflow)

    job_name = next(
        name
        for name, job in _jobs(workflow).items()
        if any(PACKAGE_BUILD_COMMAND in str(step.get("run") or "") for step in _steps(job))
    )

    reordered = deepcopy(workflow)
    steps = _jobs(reordered)[job_name]["steps"]
    gate = _gate_index(_build_job(reordered))
    packaging = _step_indexes(_build_job(reordered), PACKAGE_BUILD_COMMAND)[0]
    steps.insert(packaging, steps.pop(gate))
    with pytest.raises(AssertionError, match="before packaging starts"):
        _assert_the_gate_precedes_every_packaging_step(reordered)

    ungated = deepcopy(workflow)
    _jobs(ungated)[job_name]["steps"].remove(_gate_step(ungated))
    with pytest.raises(AssertionError, match="exactly once, found 0"):
        _assert_the_gate_precedes_every_packaging_step(ungated)

    tolerated = deepcopy(workflow)
    _gate_step(tolerated)["continue-on-error"] = True
    with pytest.raises(AssertionError, match="continues on error"):
        _assert_the_gate_precedes_every_packaging_step(tolerated)


def test_packaging_reads_the_document_the_gate_staged() -> None:
    """Dropping the switch, or staging into the workspace, turns the named check red."""

    workflow = _workflow_document()
    _assert_packaging_reads_only_the_verified_document(workflow)

    unbound = deepcopy(workflow)
    job = _build_job(unbound)
    index = _step_indexes(job, PACKAGE_BUILD_COMMAND)[0]
    _steps(job)[index]["run"] = str(_steps(job)[index]["run"]).replace(
        '-LegalReleaseBindings "$env:LEGAL_BINDINGS_DOCUMENT"', ""
    )
    with pytest.raises(AssertionError, match="not handed any Legal bindings"):
        _assert_packaging_reads_only_the_verified_document(unbound)

    checked_in = deepcopy(workflow)
    for step in _steps(_build_job(checked_in)):
        run = str(step.get("run") or "")
        if "GITHUB_ENV" in run and "LEGAL_BINDINGS_DOCUMENT" in run:
            step["run"] = run.replace("$env:RUNNER_TEMP", "$env:GITHUB_WORKSPACE")
    with pytest.raises(AssertionError, match="ephemeral runner storage"):
        _assert_packaging_reads_only_the_verified_document(checked_in)

    unpublished = deepcopy(workflow)
    for step in _steps(_build_job(unpublished)):
        run = str(step.get("run") or "")
        if "GITHUB_ENV" in run:
            step["run"] = "\n".join(
                line
                for line in run.splitlines()
                if '"LEGAL_BINDINGS_DOCUMENT=' not in line
            )
    with pytest.raises(AssertionError, match="publish LEGAL_BINDINGS_DOCUMENT"):
        _assert_packaging_reads_only_the_verified_document(unpublished)


def test_the_build_packages_the_declared_product_revision() -> None:
    """Checking out the dispatch ref instead turns the named check red."""

    workflow = _workflow_document()
    _assert_the_checked_out_tree_is_the_declared_revision(workflow)

    floating = deepcopy(workflow)
    checkout = next(
        step
        for step in _steps(_build_job(floating))
        if str(step.get("uses", "")).startswith("actions/checkout@")
    )
    checkout["with"]["ref"] = "${{ github.ref }}"
    with pytest.raises(AssertionError, match="declared Product revision"):
        _assert_the_checked_out_tree_is_the_declared_revision(floating)


def test_no_artifact_carries_the_legal_bindings_document() -> None:
    """Uploading the staged directory turns the named check red."""

    workflow = _workflow_document()
    _assert_no_upload_carries_the_staged_document(workflow)

    leaking = deepcopy(workflow)
    build = _build_job(leaking)
    upload = next(
        step
        for step in _steps(build)
        if str(step.get("uses", "")).startswith("actions/upload-artifact@")
    )
    upload["with"]["path"] = "${{ env.LEGAL_BINDINGS_DOCUMENT }}"
    with pytest.raises(AssertionError, match="carries the Legal bindings document"):
        _assert_no_upload_carries_the_staged_document(leaking)
