"""Select public support links without changing the release's sign-in settings."""

import hashlib
import json
import os
from pathlib import Path

from app.core.customer_release import CUSTOMER_RELEASE_PATH, validate_customer_release_document


def stage_customer_release(source: Path, destination: Path, channels_json: str) -> None:
    document = json.loads(source.read_bytes())
    channels = json.loads(channels_json)
    document["support_channels"] = channels
    selected = validate_customer_release_document(document, require_hosted=True)
    if not channels or dict(selected.support_channels) != channels:
        raise ValueError("SUPPORT_CHANNELS_JSON must contain supported, canonical HTTPS links")
    data = (json.dumps(document, sort_keys=True, separators=(",", ":")) + "\n").encode()
    with destination.open("xb") as output:
        output.write(data)
    print("Customer release SHA-256", hashlib.sha256(data).hexdigest())


if __name__ == "__main__":
    stage_customer_release(
        CUSTOMER_RELEASE_PATH, Path(os.environ["RUNNER_TEMP"]) / "customer-release.json",
        os.environ["SUPPORT_CHANNELS_JSON"],
    )
