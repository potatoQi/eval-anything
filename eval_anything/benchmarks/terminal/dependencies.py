"""Check verifier installation in a disposable task container without running tests."""

import json
import re
import shlex
from contextlib import nullcontext
from pathlib import Path
from urllib.parse import urlsplit

from .downloads import RELEASE_ENV, task_mirror
from .preparation import OFFLINE_WHEELS, uvx_command

INSTALL_UV = "curl -LsSf https://astral.sh/uv/0.9.5/install.sh | sh"


def dependency_commands(script, settings):
    """Reconstruct only known package commands. Never evaluate an arbitrary test prefix."""
    if prepared := settings.get("prepared_grader"):
        offline = OFFLINE_WHEELS if prepared.startswith(f"export {OFFLINE_WHEELS}\n") else ""
        index = shlex.quote(settings["prepared_index"])
        return [f"UV_DEFAULT_INDEX={index} UV_OFFLINE=1 {offline} {uvx_command(prepared)}"]

    commands = []
    lines = script.replace("\\\n", " ").splitlines()
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("apt-get "):
            for part in line.split(" && "):
                part = part.removeprefix("DEBIAN_FRONTEND=noninteractive ")
                if part in ("apt-get update", "apt-get update -qq"):
                    commands.append("apt-get update -o APT::Update::Error-Mode=any")
                elif re.fullmatch(r"apt-get install -y( [a-z0-9.+-]+)+", part):
                    commands.append("DEBIAN_FRONTEND=noninteractive " + part)
                else:
                    raise ValueError("Unrecognized verifier APT command")
        elif line == INSTALL_UV:
            commands.extend([INSTALL_UV, 'source "$HOME/.local/bin/env"'])
        elif line.startswith("uvx "):
            commands.append(uvx_command(script, prepared=False))
            return commands
        elif line.startswith("uv venv "):
            if not re.fullmatch(r"uv venv -p 3\.\d+ \.tb", line):
                raise ValueError("Unrecognized verifier virtual environment")
            commands.extend([line, "source .tb/bin/activate"])
        elif line.startswith(("pip install ", "uv pip install ")):
            if not re.fullmatch(
                r"(uv )?pip install( [\w.-]+==[0-9.]+)+( --break-system-packages)?", line
            ):
                raise ValueError("Unrecognized verifier pip dependencies")
            commands.append(line)
        elif re.match(r"^(?:python -m |uv run )?pytest --ctrf ", line):
            commands.append(line.split(" --ctrf ", 1)[0] + " --version")
            return commands
    raise ValueError("Missing supported verifier pytest invocation")


def check_dependencies(task, instance):
    folder = Path(task.verifier.entry).parent
    settings = json.loads((folder / "settings.json").read_text())
    script = (folder / "tests/test.sh").read_text()
    commands = dependency_commands(script, settings)
    cache = task_mirror(instance) if INSTALL_UV in commands else nullcontext("")
    with cache as url:
        command = RELEASE_ENV + "set -eo pipefail\n" + "\n".join(commands)
        code, out, err = task.verifier.runtime.exec(
            instance=instance,
            command=["bash", "-c", command, "dependencies", url, urlsplit(url).hostname or ""],
            cwd=task.cwd,
            timeout=settings["timeout"],
        )
    if code:
        raise ValueError(f"Verifier dependencies failed (exit {code}): {out[-500:]} {err[-1500:]}")
