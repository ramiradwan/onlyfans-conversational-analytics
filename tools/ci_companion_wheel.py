"""Install the CI backend with an input-bound companion wheel."""

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CRATE = ROOT / "native/companion-snow"
WHEEL_NAME = re.compile(r"ofca_native_snow-[a-zA-Z0-9_.+-]+\.whl")


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def cache_key(crate):
    files = {
        path.relative_to(crate).as_posix(): sha256(path)
        for path in crate.rglob("*")
        if path.is_file() and path.relative_to(crate).parts[0] != "target"
    }
    inputs = {
        "platform": sysconfig.get_platform(),
        "image": os.environ.get("ImageOS", ""),
        "implementation": platform.python_implementation(),
        "python": platform.python_version(),
        "abi": sysconfig.get_config_var("SOABI"),
        "sources": files,  # Includes the pinned Rust toolchain and maturin requirement.
        "builder": sha256(Path(__file__)),
    }
    fingerprint = hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()
    return f"ofca-companion-wheel-v1-{fingerprint}"


def verified_wheel(cache, key):
    try:
        manifest = json.loads((cache / "wheel.json").read_bytes())
        name = manifest["wheel"]
        if manifest["key"] != key or not WHEEL_NAME.fullmatch(name):
            return None
        wheel = cache / name
        if wheel.is_symlink() or sha256(wheel) != manifest["sha256"]:
            return None
        return wheel
    except (OSError, ValueError, KeyError, TypeError):
        return None


def build_wheel(crate, stage):
    toolchain = tomllib.loads((crate / "rust-toolchain.toml").read_text(encoding="utf-8"))["toolchain"]
    subprocess.run(["rustup", "toolchain", "install", toolchain["channel"], "--profile", toolchain["profile"]], check=True)
    env = dict(os.environ, RUSTUP_TOOLCHAIN=toolchain["channel"], CARGO_TARGET_DIR=str(stage / "target"))
    # A local project URL can stay the same when its source bytes change.
    subprocess.run([sys.executable, "-m", "pip", "wheel", "--no-cache-dir", "--no-deps", "--wheel-dir", str(stage), str(crate)],
                   check=True, env=env)
    wheel, = stage.glob("*.whl")
    if not WHEEL_NAME.fullmatch(wheel.name):
        raise ValueError(f"Unexpected companion wheel filename: {wheel.name}")
    return wheel


def install_requirements(root, stage, wheel):
    requirements = (root / "requirements.txt").read_text(encoding="utf-8").splitlines()
    if requirements.count("./native/companion-snow") != 1:
        raise ValueError("The CI requirements must contain exactly one companion crate path")
    requirements[requirements.index("./native/companion-snow")] = "ofca-native-snow @ " + wheel.resolve().as_uri()
    (stage / "requirements.txt").write_text("\n".join(requirements) + "\n", encoding="utf-8")
    development = stage / "requirements-dev.txt"
    shutil.copyfile(root / development.name, development)
    command = [sys.executable, "-m", "pip", "install", "-r", str(development)]
    if wheelhouse := os.environ.get("SQLCIPHER_WHEELHOUSE"):
        command.extend(["--find-links", wheelhouse])
    subprocess.run(command, check=True)


def install(root, cache, key):
    wheel = verified_wheel(cache, key)
    built = wheel is None
    with tempfile.TemporaryDirectory(prefix="ci-companion-", dir=cache.parent) as temp:
        stage = Path(temp)
        if built:
            print("Building the pinned companion wheel", flush=True)
            built_wheel = build_wheel(root / "native/companion-snow", stage)
            cache.mkdir(exist_ok=True)
            wheel = cache / built_wheel.name
            manifest = stage / "wheel.json"
            manifest.write_text(json.dumps({"key": key, "wheel": wheel.name, "sha256": sha256(built_wheel)}),
                                encoding="utf-8")
            built_wheel.replace(wheel)
            manifest.replace(cache / manifest.name)
        else:
            print("Using the verified companion wheel", flush=True)
        install_requirements(root, stage, wheel)
    return built


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("key", "install"))
    args = parser.parse_args()
    key = cache_key(CRATE)
    if args.command == "key":
        output = f"key={key}"
    else:
        cache = Path(os.environ["RUNNER_TEMP"]) / "ci-companion-wheel"
        output = f"built={str(install(ROOT, cache, key)).lower()}"
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as stream:
        print(output, file=stream)


if __name__ == "__main__":
    main()
