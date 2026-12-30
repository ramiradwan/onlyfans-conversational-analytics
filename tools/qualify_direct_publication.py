"""Select the already signed installer and its build's publisher for a tag dispatch."""

import os
import re

from tools.engineering_attestation import (
    PRODUCT_REPOSITORY,
    ContractError,
    GitHubApi,
    qualify_windows_package_source,
)


def publication_artifacts(client: GitHubApi, env: dict[str, str]) -> tuple[int, int]:
    tag = env["GITHUB_REF_NAME"]
    revision = env["PRODUCT_REVISION"]
    if (env["GITHUB_REPOSITORY"] != PRODUCT_REPOSITORY or env["GITHUB_REF_TYPE"] != "tag"
            or not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+(?:[-.][A-Za-z0-9.-]+)?", tag)
            or env["GITHUB_SHA"] != revision or not re.fullmatch(r"[1-9][0-9]*", env["PACKAGE_RUN_ID"])):
        raise ContractError("Publication requires a tagged release and its Windows package run")

    source = qualify_windows_package_source(
        client, run_id=int(env["PACKAGE_RUN_ID"]), release_tag=tag,
        baseline_sha=env["PRODUCER_CONTROL_BASELINE_SHA"], workflow_sha=revision,
    )
    if source.source_commit != revision or source.artifact_server_digest != "sha256:" + env["SIGNED_ARCHIVE_SHA256"]:
        raise ContractError("The signed archive differs from the approved release")

    # The direct build alone retains this runtime. Resolve both immutable IDs
    # before the protected job so a later run cannot substitute either artifact.
    artifacts = client.get(f"/repos/{PRODUCT_REPOSITORY}/actions/runs/{source.run_id}/artifacts?per_page=100")
    runtime = f"desktop-publisher-runtime-{revision}-{source.run_id}-{source.run_attempt}"
    matches = [item for item in artifacts["artifacts"] if item["name"] == runtime]
    if (len(matches) != 1 or matches[0].get("expired") is not False
            or not re.fullmatch(r"sha256:[a-f0-9]{64}", matches[0].get("digest", ""))
            or type(matches[0].get("id")) is not int or matches[0]["id"] <= 0):
        raise ContractError("Expected the matching direct publisher from the same package attempt")
    return source.artifact_id, matches[0]["id"]


if __name__ == "__main__":
    signed_id, runtime_id = publication_artifacts(GitHubApi(os.environ["GITHUB_TOKEN"]), dict(os.environ))
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        print(f"signed_id={signed_id}", f"runtime_id={runtime_id}", sep="\n", file=output)
