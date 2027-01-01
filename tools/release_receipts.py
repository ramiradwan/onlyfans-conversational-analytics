"""Recheck immutable release artifacts with read-only Actions access."""

import json
import os
import re
import sys
from pathlib import Path

from tools.engineering_attestation import (
    PRODUCT_REPOSITORY,
    ContractError,
    GitHubApi,
    qualify_windows_package_source,
    require_current_producer_ref,
)


def _id(value: str) -> int:
    if not re.fullmatch(r"[1-9][0-9]*", value):
        raise ContractError("Expected a positive Actions identifier")
    return int(value)


def comparison_reference(client: GitHubApi, env: dict[str, str]) -> dict:
    sha = env["GITHUB_SHA"]
    run = _id(env["COMPARISON_RUN_ID"])
    attempt = _id(env["COMPARISON_RUN_ATTEMPT"])
    artifact = _id(env["COMPARISON_ARTIFACT_ID"])
    digest = env["COMPARISON_SHA256"]
    if not re.fullmatch("[a-f0-9]{64}", digest) or not re.fullmatch("[a-f0-9]{64}", env["REQUEST_DIGEST"]):
        raise ContractError("Expected a coordinated request and comparison digest")
    path = f"/repos/{PRODUCT_REPOSITORY}/actions/runs/{run}"
    result = client.get(path)
    if (result["id"] != run or result["run_attempt"] != attempt or result["head_sha"] != sha
            or result["head_repository"]["full_name"] != PRODUCT_REPOSITORY
            or result["path"] != ".github/workflows/release-comparison.yml"
            or result["head_branch"] != "main" or result["event"] != "workflow_dispatch"
            or result["status"] != "completed" or result["conclusion"] != "success"):
        raise ContractError("Expected the successful comparison at this revision and attempt")
    items = client.get(path + "/artifacts?per_page=100")
    if items["total_count"] != 1 or len(items["artifacts"]) != 1:
        raise ContractError("Expected one package comparison")
    item = items["artifacts"][0]
    if (item["id"] != artifact or item["name"] != f"release-comparison-{sha}"
            or item["expired"] is not False or item["digest"] != f"sha256:{digest}"):
        raise ContractError("Comparison archive changed or expired")
    return dict(schema=1, product=sha, run=run, attempt=attempt, artifact=artifact, sha256=digest)


def desktop_approval(client: GitHubApi, env: dict[str, str]) -> dict:
    sha = env["GITHUB_SHA"]
    tag = env["RELEASE_TAG"]
    if not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+-windows\.[1-9][0-9]*", tag):
        raise ContractError("Expected a desktop-only release tag")
    repo = f"/repos/{PRODUCT_REPOSITORY}"
    ref = client.get(f"{repo}/git/ref/tags/{tag}")["object"]
    if ref["type"] != "tag" or not re.fullmatch("[a-f0-9]{40}", ref["sha"]):
        raise ContractError("Expected an annotated desktop tag")
    signed = client.get(f"{repo}/git/tags/{ref['sha']}")
    if (signed["tag"] != tag or signed["verification"]["verified"] is not True
            or signed["object"]["type"] != "commit" or signed["object"]["sha"] != sha):
        raise ContractError("Expected a verified tag for this commit")
    source = qualify_windows_package_source(
        client, run_id=_id(env["WINDOWS_PACKAGE_RUN_ID"]), release_tag=tag,
        baseline_sha=env["PRODUCER_CONTROL_BASELINE_SHA"], workflow_sha=sha,
    )
    run, attempt = source.run_id, source.run_attempt
    digest = env["SIGNED_ARCHIVE_SHA256"]
    if (source.source_commit != sha or source.artifact_server_digest != "sha256:" + digest
            or source.artifact_id != _id(env["SIGNED_ARCHIVE_ID"])
            or attempt != _id(env["WINDOWS_PACKAGE_ATTEMPT"])):
        raise ContractError("Signed package differs from the selected build")
    items = client.get(f"{repo}/actions/runs/{run}/artifacts?per_page=100")
    name = f"desktop-publisher-runtime-{sha}-{run}-{attempt}"
    if len([i for i in items["artifacts"] if i["name"] == name and i["expired"] is False]) != 1:
        raise ContractError("Expected a direct desktop build with its matching publisher")
    return dict(schema=1, product=sha, tag=tag, run=run, attempt=attempt, artifact=source.artifact_id, sha256=digest)


def main(action: str) -> None:
    env = dict(os.environ)
    if env["GITHUB_REPOSITORY"] != PRODUCT_REPOSITORY or env["GITHUB_EVENT_NAME"] != "workflow_dispatch":
        raise ContractError("Expected a Product release dispatch")
    client = GitHubApi(env["GITHUB_TOKEN"])
    require_current_producer_ref(client)
    if action == "comparison":
        receipt = comparison_reference(client, env)
        name = "comparison-reference.json"
    elif action in {"inspect", "approve"}:
        receipt = desktop_approval(client, env)
        name = "desktop-approval.json"
    else:
        raise ContractError("Unknown release check")
    if action == "inspect":
        with Path(env["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as output:
            print("### Desktop release for approval", file=output)
            for key, value in receipt.items():
                print(f"- {key} `{value}`", file=output)
        return
    with (Path(env["RUNNER_TEMP"]) / name).open("x", encoding="utf-8") as output:
        json.dump(receipt, output, separators=(",", ":"))


if __name__ == "__main__":
    main(sys.argv[1])
