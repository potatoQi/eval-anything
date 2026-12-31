"""GDPval generation resources only. Scoring datasets are loaded by score."""

import subprocess
from pathlib import Path
from urllib.parse import urlsplit

import envweaver as ew
import urllib3

from ...sources import checksum
from ..docker import build, present
from .data import GOLD, Dataset
from .web.retry import PROVIDERS

ASSETS = Path(__file__).parent / "assets"
HOME = "/home/user"
IMAGE = "eval-anything/gdpval:2.1"


def ensure_images(bench, proxy):
    for image in dict.fromkeys([bench.image, bench.verifier_image]):
        if present(image):
            continue
        if image != IMAGE:
            raise ValueError(f"Missing custom Docker image: {image}")
        build(
            image,
            (ASSETS / "Dockerfile").read_text(),
            proxy,
            files=[ASSETS / "system-packages.txt", ASSETS / "python-packages.txt"],
        )


def check_task(bench, pool, dataset, name):
    task = pool.load(task_ref=pool.root / name / "task.json")
    targets = [f"{HOME}/{path}" for path in dataset.rows[name]["reference_files"]]
    if (
        task.name != name
        or task.task_runtime_ref.image != bench.image
        or task.verifier_runtime_ref.image != bench.verifier_image
        or [item["target"] for item in task.context] != targets
        or [checksum(Path(item["source"])) for item in task.context]
        != task.metadata["reference_sha256"]
    ):
        raise ValueError("Task pool metadata or attachment mismatch")


def inventory(self, cache, only=None):
    problems = []
    for image in dict.fromkeys([self.image, self.verifier_image]):
        try:
            if not present(image):
                problems.append(f"Missing Docker image: {image}")
        except (OSError, subprocess.CalledProcessError) as exc:
            problems.append(f"Cannot inspect {image}: {exc}")
    try:
        dataset = Dataset(cache.parent.parent, GOLD, local_only=True)
        names = self.catalog(dataset)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        return [], [*problems, f"Dataset: {exc}"]
    if only:
        if unknown := set(only) - set(names):
            raise ValueError(f"Unknown tasks: {sorted(unknown)}")
        names = [name for name in names if name in only]
    pool = ew.TaskPool(root=cache / self.pool_directory, runtime=ew.Runtime())
    references = sorted({p for n in names for p in dataset.rows[n]["reference_files"]})
    problems.extend(self.parallel(dataset.file, references))

    problems.extend(self.parallel(lambda n: check_task(self, pool, dataset, n), names))
    return names, problems


PROBE = """
import os, subprocess, sys
from importlib.metadata import version
import docx, openpyxl, pptx, PIL, litellm
if version("stirrup") != "0.2.2":
    raise ValueError("Expected Stirrup 0.2.2")
subprocess.run(["libreoffice","--version"],check=True)
for path in sys.argv[2:]:
    with open(path,"rb") as f:
        f.read(1)
os.environ["GDPVAL_WEB_SESSION"]="0"*32
os.environ["GDPVAL_SEARCH_BACKEND"]=sys.argv[1]
async def check():
    async with GatewayTools() as tools:
        if {t.name for t in tools}!={"web_search","fetch_web_page"}:
            raise ValueError("Unexpected Stirrup tools")
asyncio.run(check())
"""


def check_dependencies(self, task, instance):
    code = (ASSETS / "web_tools.py").read_text()
    probe = "__name__='probe'\n" + code + "\n" + PROBE
    status, stdout, stderr = task.verifier.runtime.exec(
        instance=instance,
        command=[
            "env",
            "LITELLM_LOCAL_MODEL_COST_MAP=True",
            "python3",
            "-c",
            probe,
            self.routes["search"],
            *[item["target"] for item in task.context],
        ],
        cwd=task.cwd,
        timeout=120,
    )
    if status:
        raise ValueError(
            f"GDPval dependencies failed (exit {status}): {stdout[-300:]} {stderr[-1200:]}"
        )


def check_services(self, task, instance, model_url, proxy):
    """Reachability only. Neither model inference nor a billable search is sent."""
    parsed = urlsplit(model_url)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username is not None
        or parsed.query
        or parsed.fragment
        or parsed.port == 0
    ):
        raise ValueError("Expected an HTTP(S) model API base URL without credentials")
    # Use the model's direct container route and the gateway's host proxy route.
    code, _, stderr = task.verifier.runtime.exec(
        instance=instance,
        command=[
            "python3",
            "-c",
            "import sys,httpx; r=httpx.head(sys.argv[1],timeout=10); sys.exit(int(r.status_code>=500))",
            model_url,
        ],
        timeout=20,
    )
    if code:
        raise ValueError(f"Model HTTP connectivity failed (exit {code}): {stderr[-400:]}")
    proxy = self.gateway_proxy(proxy)
    with urllib3.ProxyManager(proxy) if proxy else urllib3.PoolManager() as http:
        for action, backend in self.routes.items():
            if backend == "stirrup":
                continue
            endpoint = getattr(PROVIDERS[backend], action.upper() + "_URL")
            try:
                status = http.request(
                    "HEAD", endpoint, retries=False, redirect=False, timeout=10
                ).status
            except urllib3.exceptions.HTTPError as exc:
                raise ValueError(
                    f"{backend} {action} connection failed: {type(exc).__name__}"
                ) from exc
            if status >= 500 or status == 407:
                raise ValueError(f"{backend} {action} endpoint returned HTTP {status}")
