import argparse
import gzip
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

from envweaver import Runtime
from envweaver.errors import EnvWeaverError

args = argparse.ArgumentParser()
args.add_argument("--instance", required=True)
runtime = Runtime()
instance = runtime.connect(path=args.parse_args().instance)
settings = json.loads(Path("settings.json").read_text())
runtime.upload(instance=instance, source=Path("tests"), target="/tests")
# These inputs live only in the verifier package until the agent has finished.
for resource in settings.get("resources", []):
    source = Path("data") / resource["sha256"]
    target = str(Path(settings["cwd"]) / resource["target"])
    with tempfile.TemporaryDirectory() as temp:
        if resource.get("gzip"):
            with gzip.open(source, "rb") as stream, (Path(temp) / "raw").open("wb") as raw:
                shutil.copyfileobj(stream, raw)
            source = Path(temp) / "raw"
        runtime.upload(instance=instance, source=source, target=target)

# Set download locations only inside the grading subprocess. Custom package indexes,
# credentials and uv configuration always take precedence.
grade = r"""
mkdir -p /logs/verifier
rm -f /logs/verifier/reward.txt /logs/verifier/ctrf.json
export TEST_DIR=/tests
if [ -n "$3" ]; then
    UV_DEFAULT_INDEX="$4" UV_OFFLINE=1 bash -c "$3" /tests/test.sh
else
    bash /tests/test.sh
fi > /logs/verifier/official.log 2>&1
"""
mirror = os.environ.get("TB_RELEASE_MIRROR", "")
try:
    code, out, err = runtime.exec(
        instance=instance,
        command=[
            "sh",
            "-c",
            settings["release_env"] + grade,
            "grade",
            mirror,
            urlsplit(mirror).hostname or "",
            settings.get("prepared_grader", ""),
            settings.get("prepared_index", ""),
        ],
        cwd=settings["cwd"],
        timeout=settings["timeout"],
    )
except Exception:
    try:
        _, log, _ = runtime.exec(
            instance=instance,
            command=["tail", "-c", "16000", "/logs/verifier/official.log"],
            timeout=15,
        )
        print(log, file=sys.stderr)
    except (EnvWeaverError, OSError, TimeoutError) as diagnostic_error:
        print(f"Verifier log unavailable: {diagnostic_error}", file=sys.stderr)
    raise

# The controller Python configured for file transfer need not be on the task's PATH.
with tempfile.TemporaryDirectory() as temp:
    root = Path(temp) / "reports"
    runtime.download(instance=instance, source="/logs/verifier", target=root)
    tail = (root / "official.log").read_text(errors="replace")[-16000:]
    reward = root / "reward.txt"
    report = root / "ctrf.json"
    if not reward.is_file():
        raise RuntimeError("Official test did not produce reward.txt: " + tail[-8000:])
    ctrf = json.loads(report.read_text()) if report.is_file() else None
    if not ctrf or not ctrf.get("results", {}).get("summary", {}).get("tests"):
        raise RuntimeError("Official pytest did not report collected tests: " + tail[-8000:])
    result = {
        "score": float(reward.read_text().strip()),
        "ctrf": ctrf,
        "official_log_tail": tail,
        "official_exit_code": code,
    }
if err:
    result["official_stderr"] = err[-4000:]
print(json.dumps(result, allow_nan=False))
