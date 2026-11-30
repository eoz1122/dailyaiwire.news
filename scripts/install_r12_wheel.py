"""Install exactly one reviewed local wheel, or check its pip provenance."""

import hashlib
import json
import os
import subprocess
import sys
import tempfile
from importlib.metadata import distribution
from pathlib import Path


HASHES = {
    "4.1.3": "7a390d1a57d1ab7bb228531e9b8a750a5ebf87db774e0ef6faeeac057d22a5bf",
    "2.9": "a2b2c76d67df2382d245409fd71e321a571717e58463efa32ace87dcadac2c12",
}


def verify(version):
    dist = distribution("soupsieve")
    origin = json.loads(dist.read_text("direct_url.json") or "{}")
    hashes = origin.get("archive_info", {}).get("hashes", {})
    if dist.version != version or hashes.get("sha256") != HASHES[version]:
        raise ValueError(f"installed Soup Sieve does not match verified wheel {version}")


def main(args):
    if sys.prefix == sys.base_prefix:
        raise ValueError("use the target virtual environment's Python")
    if args == ["--check"]:
        verify("4.1.3")
        return
    if len(args) != 1:
        raise ValueError("expected --check or a reviewed local wheel path")
    wheel = Path(args[0]).resolve(strict=True)
    for version, digest in HASHES.items():
        if wheel.name == f"soupsieve-{version}-py3-none-any.whl":
            break
    else:
        raise ValueError("not a reviewed R12 wheel filename")
    if hashlib.sha256(wheel.read_bytes()).hexdigest() != digest:
        raise ValueError("wheel SHA-256 mismatch; pip was not called")
    if version == "4.1.3" and sys.version_info < (3, 11, 5):
        raise ValueError("Soup Sieve 4.1.3 requires Python >= 3.11.5")
    with tempfile.TemporaryDirectory() as tmp:
        lock = Path(tmp) / "wheel.txt"
        lock.write_text(f"{wheel.as_uri()} --hash=sha256:{digest}\n")
        subprocess.run(
            [sys.executable, "-I", "-m", "pip", "--isolated", "--disable-pip-version-check",
             "install", "--no-index", "--no-deps", "--no-cache-dir", "--require-hashes",
             "--only-binary=:all:", "--force-reinstall", "-r", str(lock)],
            env=dict(os.environ, PIP_CONFIG_FILE=os.devnull), check=True,
        )
    verify(version)


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except (ValueError, OSError, ImportError, subprocess.CalledProcessError) as exc:
        sys.exit(f"R12: {exc}")
