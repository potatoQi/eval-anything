import re
import shlex
import tempfile
import tomllib
from contextlib import nullcontext
from pathlib import Path
from urllib.parse import urlsplit

from envweaver import Runtime, RuntimeRef, TaskPool

from ..docker import SDK_VERSION, build, docker, present, runtime_proxy
from ..harbor import HarborBenchmark, HarborTask
from .dependencies import check_dependencies
from .downloads import ASSETS, RELEASE_ENV, with_download_cache
from .preparation import (
    OFFLINE_WHEELS,
    QEMU,
    TORCH,
    VERIFIER_DATA,
    identifier,
    missing_data,
    network,
    prepare_data,
    prepared_image,
    torch_grader,
    validate_package,
    verifier_inputs,
    wheel_manifest,
)

PYTHON_BASES = tuple(f"python:{v}-slim-bookworm" for v in ("3.12", "3.13", "3.11"))


def verifier_base(local):
    """Prefer an available official image within the supported Python/OS family."""
    return next((tag for tag in PYTHON_BASES if tag in local), PYTHON_BASES[0])


class TerminalBench(HarborBenchmark):
    name = "terminal-bench-2.1"
    harness = "Terminus2Agent"
    size = 89
    prepare_cached = True
    check_dependencies = staticmethod(check_dependencies)
    repo = "harbor-framework/terminal-bench-2-1"
    revision = "7131e4375048a0e408a8fb404b5f499d726b695b"
    checksum = "aa992a8848a1f3ed5191a34fa72ed5700d67dd9f968413a0e0a567b6188cb527"

    def __init__(
        self,
        *,
        apt_mirror=None,
        pypi_index=None,
        direct_hosts=None,
        retries=3,
        timeout=60,
        prepare_workers=4,
        verifier_base_image=None,
        verifier_wheelhouse=None,
    ):
        if type(prepare_workers) is not int or prepare_workers < 1:
            raise ValueError("prepare_workers must be a positive integer")
        if verifier_base_image is not None and (
            not isinstance(verifier_base_image, str)
            or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9./_:@-]*", verifier_base_image)
        ):
            raise ValueError("verifier_base_image must be a Docker image reference")
        self.verifier_wheelhouse = Path(verifier_wheelhouse) if verifier_wheelhouse else None
        self.verifier_base_image = verifier_base_image
        self.verifier_image = "eval-anything/tb21-verifier:" + identifier(
            [verifier_base_image or "python-bookworm", SDK_VERSION]
        )
        self.prepare_workers = prepare_workers
        self.direct_hosts = [] if direct_hosts is None else direct_hosts
        self.network_command = network(apt_mirror, self.direct_hosts, retries, timeout)
        if pypi_index is not None:
            if not isinstance(pypi_index, str):
                raise ValueError("pypi_index must be an HTTP(S) URL")
            parsed = urlsplit(pypi_index)
            if (
                parsed.scheme not in {"http", "https"}
                or not parsed.hostname
                or parsed.username is not None
                or parsed.query
                or parsed.fragment
                or any(c.isspace() for c in pypi_index)
            ):
                raise ValueError(
                    "pypi_index must be a public HTTP(S) index URL without credentials"
                )
        self.pypi_index = pypi_index
        self.retries = retries
        self.timeout = timeout
        self.pool_directory = "pool-" + identifier(
            [
                (ASSETS / "grader/run.py").read_text(),
                RELEASE_ENV,
                VERIFIER_DATA,
                self.verifier_image,
                self.network_command,
                pypi_index,
            ]
        )

    def build_verifier(self, proxy):
        base = self.verifier_base_image or verifier_base(
            docker("image", "ls", "--format", "{{.Repository}}:{{.Tag}}", "python").splitlines()
        )
        print(f"Building verifier from {base} with EnvWeaver {SDK_VERSION}", flush=True)
        pip = ["python", "-m", "pip", "install", "--disable-pip-version-check"]
        wheels = []
        if self.verifier_wheelhouse:
            wheels = sorted(self.verifier_wheelhouse.glob("*.whl"))
            if not wheels:
                raise ValueError(f"No wheels found in {self.verifier_wheelhouse}")
            mount = "--network=none --mount=type=bind,target=/wheels"
            pip += ["--no-index", "--find-links=/wheels"]
        else:
            mount = "--mount=type=cache,target=/root/.cache/pip,sharing=locked"
            pip += ["--retries", str(self.retries), "--timeout", str(self.timeout)]
            if self.pypi_index:
                pip += ["--index-url", self.pypi_index]
        pip.append(f"envweaver=={SDK_VERSION}")
        build(
            self.verifier_image,
            f"FROM {base}\nRUN {mount} {shlex.join(pip)}\n"
            'RUN --network=none python -c "from envweaver import Runtime; from envweaver.errors import EnvWeaverError"\n',
            proxy,
            files=wheels,
        )

    def inventory(self, cache, only=None):
        """Inspect local files and Docker metadata only. Never pull, build or start."""
        source = cache / "sources" / self.revision
        problems = []
        names = self.catalog(source)
        if len(names) != self.size:
            problems.append(f"Missing or incomplete source: {source} ({len(names)}/{self.size})")
        if only:
            for name in sorted(set(only).difference(names)):
                problems.append(f"{name}: not found in local source")
            names = [name for name in names if name in only]
        pool = TaskPool(root=cache / self.pool_directory, runtime=Runtime())
        images = {}
        for line in docker(
            "image", "ls", "-a", "--no-trunc", "--format", "{{.ID}} {{.Repository}}:{{.Tag}}"
        ).splitlines():
            identity, tag = line.split()
            images[tag] = identity
            images[identity] = identity
        if self.verifier_image not in images:
            problems.append(f"Missing verifier image: {self.verifier_image}")
        for name in VERIFIER_DATA:
            if only and name not in only:
                continue
            for item in missing_data(name, pool.root / name / "verifier/data"):
                problems.append(f"{name}: missing or corrupt verifier data {item['target']}")
        for name in names:
            folder = source / "tasks" / name
            for file in ("instruction.md", "tests/test.sh"):
                if not (folder / file).is_file():
                    problems.append(f"{name}: missing source {file}")
            ref = pool.root / name / "task.json"
            try:
                if not ref.is_file():
                    problems.append(f"{name}: missing task package")
                    image = tomllib.loads((folder / "task.toml").read_text())["environment"][
                        "docker_image"
                    ]
                    if image not in images and image + ":latest" not in images:
                        problems.append(f"{name}: missing base image {image}")
                    continue
                task = pool.load(task_ref=ref)
                if task.task_runtime_ref.image not in images:
                    problems.append(f"{name}: missing task image {task.task_runtime_ref.image}")
                if task.verifier_runtime_ref.image != images.get(self.verifier_image):
                    problems.append(f"{name}: missing or changed verifier image")
                validate_package(task)
            except (OSError, ValueError, KeyError, TypeError) as exc:
                problems.append(f"{name}: invalid package or source: {exc}")
        return names, problems

    def prepare(self, pool, source, names, proxy):
        derived = QEMU | TORCH
        index = self.pypi_index or "https://pypi.org/simple"

        artifacts = pool.root.parent / "artifacts"

        if not present(self.verifier_image):
            self.build_verifier(proxy)
        verifier = pool.runtime.create(
            backend="docker", image=self.verifier_image, config={"command": ["sleep", "infinity"]}
        )

        available = set(docker("image", "ls", "-aq", "--no-trunc").splitlines())

        def prepare_one(name):
            path = pool.root / name / "task.json"
            saved = pool.load(task_ref=path) if path.is_file() else None
            if saved is not None:
                validate_package(saved)
                if saved.verifier_runtime_ref.image != verifier.image:
                    raise ValueError("Verifier image changed; use a fresh --cache")
                if name in VERIFIER_DATA:
                    prepare_data(
                        name, Path(saved.verifier.entry).parent / "data", proxy, self.direct_hosts
                    )
                if saved.task_runtime_ref.image in available:
                    return
            task = HarborTask(source / "tasks" / name)
            wheels = wheel_manifest(artifacts) if name in TORCH else {}
            image = task.image_id
            if name in derived:
                image = prepared_image(
                    task,
                    proxy,
                    index,
                    self.direct_hosts,
                    self.retries,
                    self.timeout,
                    artifacts,
                    wheels,
                )
            if saved is not None:
                if image != saved.task_runtime_ref.image:
                    raise ValueError("Prepared image changed; use a fresh --cache")
                return
            if name == "install-windows-3.11":
                # The image's default CMD starts the web and VNC services via supervisord.
                del task.resources["command"]
            env = task.resources.setdefault("env", {})
            env.update(
                PIP_RETRIES=str(self.retries),
                PIP_DEFAULT_TIMEOUT=str(self.timeout),
                UV_HTTP_RETRIES=str(self.retries),
                UV_HTTP_TIMEOUT=str(self.timeout),
            )
            if self.direct_hosts:
                env["no_proxy"] = env["NO_PROXY"] = ",".join(self.direct_hosts)
            if self.pypi_index:
                env["PIP_INDEX_URL"] = env["UV_DEFAULT_INDEX"] = self.pypi_index
            task.resources["python_prepare_command"] = shlex.join(self.network_command)
            ref = RuntimeRef("docker", image, task.resources)
            settings = {
                "cwd": task.cwd,
                "timeout": task.verifier["timeout_sec"],
                "release_env": RELEASE_ENV,
            }
            if name in TORCH:
                settings["prepared_grader"] = torch_grader(
                    (task.folder / "tests/test.sh").read_text()
                )
                if wheels:
                    settings["prepared_grader"] = (
                        f"export {OFFLINE_WHEELS}\n" + settings["prepared_grader"]
                    )
                settings["prepared_index"] = index
            staging = tempfile.TemporaryDirectory() if name in VERIFIER_DATA else nullcontext()
            with staging as temp:
                data = Path(temp) if temp else None
                if data is not None:
                    prepare_data(name, data, proxy, self.direct_hosts)
                    settings["resources"] = verifier_inputs(name)
                task.save(
                    pool,
                    ref,
                    verifier,
                    ASSETS / "grader/run.py",
                    settings_file="settings.json",
                    settings=settings,
                    verifier_data=data,
                    setup={"command": self.network_command, "timeout": 180},
                )

        errors = self.parallel(prepare_one, names)
        if errors:
            raise ValueError("Preparation failed:\n" + "\n".join(errors))

    def round_tasks(self, tasks, output, number):
        return [with_download_cache(task) for task in tasks]

    def runtime(self, *, proxy, config, agent, output):
        resources = config.setdefault("task_runtime_config", {})
        resources.setdefault("cpus", 32)
        resources.setdefault("memory", "48g")
        config.setdefault("agent_timeout", 10800)
        if proxy:
            runtime_proxy(resources, proxy, agent, self.direct_hosts)
        return nullcontext({})
