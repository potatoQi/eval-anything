"""Prepare an official FeatureBench Level 1 image, before exposing it to the solver."""

import json
import logging
import shutil
import subprocess
import sys
from pathlib import Path
from zipfile import ZipFile

ROOT = Path("/testbed")
HERE = Path(__file__).resolve().parent


def prepare(folder):
    sys.path.insert(0, str(folder / "featurebench.whl"))
    from featurebench.environment_fixes import apply_environment_fixes

    spec = json.loads((folder / "setup.json").read_text())
    # Match the upstream restore, leaving the image's dotfiles except Git history.
    subprocess.run(
        [
            "bash",
            "-ec",
            """
        cd /testbed
        rm -rf -- .git ./*
        cp -r /root/my_repo/* .
        rm -rf -- /root/my_repo
        git apply --whitespace=fix "$1"
    """,
            "restore",
            str(folder / "mask.diff"),
        ],
        check=True,
    )
    (ROOT / spec["hidden"]).unlink(missing_ok=True)

    def execute(command):
        result = subprocess.run(
            ["bash", "-c", command],
            cwd=ROOT,
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        return result.returncode, result.stdout

    if not apply_environment_fixes(spec["repo"], execute, logging.getLogger("workspace")):
        raise RuntimeError("FeatureBench environment fix failed")
    subprocess.run(
        [
            "bash",
            "-ec",
            r"""
        cd /testbed
        find . -type d -name __pycache__ -prune -exec rm -rf -- {} +
        find . -type f \( -name '*.pyc' -o -name '*.pyo' \) -delete
        git init -q
        git config user.email fb@bench.com
        git config user.name FeatureBench
        git add -A
        git commit -q -m 'Initial commit for FeatureBench evaluation' --allow-empty
        git update-ref refs/featurebench/base HEAD
    """,
        ],
        check=True,
    )
    return spec


if __name__ == "__main__":
    if HERE != Path("/tmp/featurebench-setup"):
        raise RuntimeError("Unexpected sandbox setup directory")
    try:
        prepare(HERE)
        # Only the solver needs the upstream controller and loopback bridge.
        private = Path("/opt/featurebench-controller")
        private.mkdir(mode=0o700)
        with ZipFile(HERE / "featurebench.whl") as wheel:
            for name in ("environments/mini_swe.py", "proxy_bridge.py"):
                (private / Path(name).name).write_bytes(wheel.read("featurebench/infer/" + name))
    finally:
        shutil.rmtree(HERE)
