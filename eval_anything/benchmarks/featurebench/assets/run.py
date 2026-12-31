"""Grade a text patch in a fresh copy of the task image without solver state."""

import json
import shlex
import subprocess

from workspace import HERE, ROOT, prepare


def test_command(repo, settings):
    from featurebench.harness.test_parsers import MAP_REPO_TO_TEST_CMD

    cmd = MAP_REPO_TO_TEST_CMD.get(repo, settings["test_cmd"])
    return (
        "source /opt/miniconda3/etc/profile.d/conda.sh && conda activate testbed "
        "&& cd /testbed || exit 126; " + cmd + f" --timeout={settings['timeout_one']}"
    )


def test(command, path, log, timeout):
    script = command + " " + shlex.quote(str(ROOT / path))
    with log.open("wb") as stream:
        result = subprocess.run(
            ["bash", "-c", script],
            cwd=ROOT,
            check=False,
            timeout=timeout,
            stdout=stream,
            stderr=subprocess.STDOUT,
        )
    if result.returncode in (126, 127) or result.returncode < 0:
        raise RuntimeError(f"Test execution failed for {path}: {result.returncode}")
    return result.returncode == 0


def grade():
    patch = (HERE / "candidate.diff").read_bytes()
    if not patch.strip():
        return {"score": 0, "resolved": False, "pass_rate": 0, "reason": "empty_patch"}
    workspace = prepare(HERE)
    from featurebench.harness.constants import LOG_TEST_OUTPUT, EvalType
    from featurebench.harness.report import (
        build_test_status,
        generate_instance_report,
        parse_test_outputs,
    )

    settings = json.loads((HERE / "tests.json").read_text())
    repo = workspace["repo"]
    applied = subprocess.run(
        ["git", "apply", "--whitespace=fix", str(HERE / "candidate.diff")],
        cwd=ROOT,
        check=False,
        capture_output=True,
    )
    if applied.returncode:
        return {
            "score": 0,
            "resolved": False,
            "pass_rate": 0,
            "reason": "patch_rejected",
            "error": applied.stderr.decode(errors="replace")[-1500:],
        }
    hidden = workspace["hidden"]
    (ROOT / hidden).unlink(missing_ok=True)
    subprocess.run(
        ["git", "apply", "--reverse", "--whitespace=fix", str(HERE / "test.diff")],
        cwd=ROOT,
        check=True,
    )
    if not (ROOT / hidden).is_file():
        raise RuntimeError("Hidden test restoration failed")
    logs = HERE / "logs"
    logs.mkdir()
    command = test_command(repo, settings)
    timeout = settings["timeout_run"]
    f2p = test(command, hidden, logs / LOG_TEST_OUTPUT, timeout)
    regression = [
        test(command, path, logs / f"test_output_p2p_{i}.txt", timeout)
        for i, path in enumerate(settings["regression"])
    ]
    p2p = all(regression)
    status = build_test_status(*parse_test_outputs(logs, repo, 1), EvalType.PASS_AND_FAIL)
    name = settings["name"]
    result = generate_instance_report(
        name,
        1,
        patch.decode("utf-8", errors="replace"),
        True,
        *status,
        {"f2p_success": f2p, "p2p_success": p2p},
    )[name]
    return {"score": int(result["resolved"]), "f2p_passed": f2p, "p2p_passed": p2p, **result}


if __name__ == "__main__":
    print(json.dumps(grade()))
