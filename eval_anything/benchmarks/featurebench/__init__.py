"""Official FeatureBench fast split, with isolated solver and replay containers."""

import hashlib
import json
import os
import shutil
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory

import envweaver as ew

from ...sources import checksum
from ..base import Benchmark
from ..docker import docker, runtime_proxy
from .agent import adapt_agent_class, verify_isolation
from .replay import PatchVerifier

ASSETS = Path(__file__).parent / "assets"
DATA = "data/fast-00000-of-00001.parquet"
WHEEL = "https://files.pythonhosted.org/packages/2d/e4/69199125a08b584cdc99fd34eb100232c404e8492c0c446df1b0c77ea189/featurebench-0.2.3-py3-none-any.whl"
WHEEL_SHA = "669a0f791744ba91857d0088e13de761312d6d9d2f1163c31fb4ceae82ca615d"


def obtain(target, url, digest, proxy, local=None):
    if target.is_file() and checksum(target) == digest:
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    if local and local.is_file() and checksum(local) == digest:
        with TemporaryDirectory(dir=target.parent) as tmp:
            copy = Path(tmp) / target.name
            shutil.copyfile(local, copy)
            if checksum(copy) != digest:
                raise ValueError(f"Source changed during copy: {local}")
            copy.replace(target)
        return
    ew.DownloadCache().download(
        url=url,
        checksum="sha256:" + digest,
        target=target,
        proxies={"https": proxy} if proxy else None,
    )


def local_images():
    lines = docker("image", "ls", "--no-trunc", "--format", "{{.Repository}}:{{.Tag}} {{.ID}}")
    return {
        tag.removesuffix(":latest"): image
        for tag, image in map(str.split, lines.splitlines())
        if tag.endswith(":latest")
    }


def test_path(value):
    path = PurePosixPath(value)
    if path.is_absolute() or not path.name or ".." in path.parts:
        raise ValueError(f"Invalid FeatureBench test path: {path}")
    return str(path)


def task_specs(row, image):
    name = row["instance_id"]
    if (
        not name.endswith(".lv1")
        or len(row["FAIL_TO_PASS"]) != 1
        or not row["test_patch"]
        or not row["patch"]
    ):
        raise ValueError(f"Expected a masked Level 1 task with one hidden test: {name}")
    settings = json.loads(row["repo_settings"])
    specs = settings["docker_specs"]
    if specs["run_args"].get("cuda_visible_devices") or specs.get("custom_docker_args"):
        raise ValueError(f"Unsupported fast image requirements: {name}")
    config = {"command": ["sleep", "infinity"], "python": "/opt/miniconda3/bin/python3"}
    if shm := specs["run_args"].get("shm_size"):
        config["shm_size"] = shm
    workspace = {"repo": row["repo"], "hidden": test_path(row["FAIL_TO_PASS"][0])}
    tests = {
        "name": name,
        "regression": [test_path(p) for p in row["PASS_TO_PASS"]],
        "test_cmd": settings["test_cmd"],
        "timeout_one": settings["timeout_one"],
        "timeout_run": settings["timeout_run"],
    }
    setup = {
        "workspace.py": (ASSETS / "workspace.py").read_bytes(),
        "mask.diff": row["patch"].encode(),
        "setup.json": json.dumps(workspace).encode(),
    }
    grader = {
        **setup,
        "run.py": (ASSETS / "run.py").read_bytes(),
        "test.diff": row["test_patch"].encode(),
        "tests.json": json.dumps(tests).encode(),
    }
    timeout = 600 + (1 + len(tests["regression"])) * tests["timeout_run"]
    ref = ew.RuntimeRef("docker", image, config)
    options = {
        "name": name,
        "goal": [{"type": "text", "text": row["problem_statement"]}],
        "metadata": {
            "agent_timeout": 7200,
            "repo": row["repo"],
            "base_commit": row["base_commit"],
        },
        "cwd": "/testbed",
        "task_runtime_ref": ref,
        "setup": {
            "command": [config["python"], "/tmp/featurebench-setup/workspace.py"],
            "timeout": 600,
        },
        "verifier_runtime_ref": replace(ref, config={**config, "network": "none"}),
    }
    return options, setup, grader, timeout


def package(pool, row, image, wheel):
    options, setup, grader, timeout = task_specs(row, image)
    with TemporaryDirectory() as temp:
        for name, files in (("setup", setup), ("grader", grader)):
            folder = Path(temp) / name
            folder.mkdir()
            shutil.copyfile(wheel, folder / "featurebench.whl")
            for filename, data in files.items():
                (folder / filename).write_bytes(data)
        pool.save(
            **options,
            context=[{"source": str(Path(temp) / "setup"), "target": "/tmp/featurebench-setup"}],
            verifier=ew.Verifier(
                runtime=pool.runtime, entry=Path(temp) / "grader/run.py", timeout=timeout
            ),
        )


def check_files(folder, files):
    paths = list(folder.iterdir())
    if {p.name for p in paths} != {*files, "featurebench.whl"}:
        raise ValueError(f"Unexpected files in {folder.name}")
    for path in paths:
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"Unexpected files in {folder.name}")
        if path.name == "featurebench.whl":
            if checksum(path) != WHEEL_SHA:
                raise ValueError("Invalid FeatureBench wheel")
        elif path.read_bytes() != files[path.name]:
            raise ValueError(f"Invalid task material: {path.name}")


class FeatureBenchFast(Benchmark):
    name = "featurebench-fast"
    harness = "MiniSweAgent"
    size = 100
    revision = "76b4a4566e04f4bcc13c35125d4f301791efa736"
    checksum = "d775855a031b0fb5932ff7fdf4512ce733fbc6716528395bf15cbad22df5d2c3"
    prepare_cached = True

    check_dependencies = staticmethod(verify_isolation)
    adapt_agent_class = staticmethod(adapt_agent_class)

    def __init__(self, *, prepare_workers=4):
        if type(prepare_workers) is not int or prepare_workers < 1:
            raise ValueError("prepare_workers must be a positive integer")
        self.prepare_workers = prepare_workers
        stamp = hashlib.sha256(WHEEL_SHA.encode())
        for path in (
            Path(__file__),
            ASSETS / "workspace.py",
            ASSETS / "run.py",
            ASSETS.parent / "replay.py",
            ASSETS.parent / "agent.py",
            ASSETS.parent / "network.py",
        ):
            stamp.update(path.read_bytes())
        self.pool_directory = "pool-" + stamp.hexdigest()[:20]

    def fetch_source(self, source, proxy):
        home = Path(os.environ.get("HF_HOME", Path.home() / ".cache/huggingface"))
        hub = Path(os.environ.get("HF_HUB_CACHE", home / "hub"))
        local = hub / "datasets--LiberCoders--FeatureBench" / "snapshots" / self.revision / DATA
        endpoint = os.environ.get("HF_ENDPOINT", "https://huggingface.co").rstrip("/")
        obtain(
            source / DATA,
            f"{endpoint}/datasets/LiberCoders/FeatureBench/resolve/{self.revision}/{DATA}",
            self.checksum,
            proxy,
            local,
        )
        obtain(source / "featurebench.whl", WHEEL, WHEEL_SHA, proxy)

    def catalog(self, source):
        from pyarrow import parquet

        rows = parquet.read_table(source / DATA).to_pylist()
        self.rows = {row["instance_id"]: row for row in rows}
        if len(self.rows) != self.size or len(rows) != self.size:
            raise ValueError("Incomplete or duplicate FeatureBench fast catalog")
        return list(self.rows)

    def validate(self, task, image):
        if task.task_runtime_ref.image != image or task.verifier_runtime_ref.image != image:
            raise ValueError("Missing or changed image, check local tags or use a new --cache")
        row = self.rows[Path(task.task_ref).parent.name]
        options, setup, grader, timeout = task_specs(row, image)
        for field, expected in options.items():
            if getattr(task, field) != expected:
                raise ValueError(f"Cached task field changed: {field}")
        if (
            task.verifier.timeout != timeout
            or task.verifier.required_env
            or not task.verifier.requires_task_instance
        ):
            raise ValueError("Verifier configuration changed")
        if len(task.context) != 1 or task.context[0]["target"] != "/tmp/featurebench-setup":
            raise ValueError("Invalid task context")
        check_files(Path(task.context[0]["source"]), setup)
        check_files(Path(task.verifier.entry).parent, grader)

    def inventory(self, cache, only=None):
        source = cache / "sources" / self.revision
        problems = []
        for name, digest in ((DATA, self.checksum), ("featurebench.whl", WHEEL_SHA)):
            path = source / name
            if not path.is_file() or checksum(path) != digest:
                problems.append(f"Missing or corrupt resource: {path}")
        if problems:
            return [], problems
        names = self.catalog(source)
        if only:
            problems.extend(f"{n}: not found in fast split" for n in sorted(set(only) - set(names)))
            names = [n for n in names if n in only]
        images = local_images()
        pool = ew.TaskPool(root=cache / self.pool_directory, runtime=ew.Runtime())
        for name in names:
            tag = self.rows[name]["image_name"]
            image = images.get(tag)
            if not image:
                problems.append(f"{name}: missing image {tag}:latest")
            path = pool.root / name / "task.json"
            if not path.is_file():
                problems.append(f"{name}: missing task package")
                continue
            if not image:
                continue
            try:
                task = pool.load(task_ref=path)
                self.validate(task, image)
            except (ValueError, OSError, KeyError, TypeError, IndexError) as exc:
                problems.append(f"{name}: {exc}")
        return names, problems

    def prepare(self, pool, source, names, proxy):
        images = local_images()
        for tag in sorted({self.rows[name]["image_name"] for name in names}):
            if tag not in images:
                docker("pull", tag)
                images[tag] = docker("image", "inspect", "--format", "{{.Id}}", tag)

        def save(name):
            row = self.rows[name]
            image = images[row["image_name"]]
            path = pool.root / name / "task.json"
            if path.exists():
                task = pool.load(task_ref=path)
                self.validate(task, image)
                return
            package(pool, row, image, source / "featurebench.whl")

        errors = self.parallel(save, names)
        if errors:
            raise ValueError("\n".join(errors))

    def runtime(self, *, output, proxy, config, agent):
        if config.get("task_runtime_config", {}).get("network", "bridge") != "bridge":
            raise ValueError("FeatureBench setup requires the default Docker bridge")
        if config.get("verifier_runtime_config", {}).get("network", "none") != "none":
            raise ValueError("FeatureBench scoring requires network=none")
        if proxy:
            runtime_proxy(config.setdefault("task_runtime_config", {}), proxy, agent)
        return nullcontext({})

    def round_tasks(self, tasks, output, number):
        for task in tasks:
            yield replace(
                task,
                verifier=PatchVerifier(
                    task.verifier, output / f"round-{number}" / "patches" / (task.name + ".diff")
                ),
            )

    def run_protocol(self, tasks, run_round):
        results = [result for _, result in run_round(1)]
        resolved = sum(item.get("score") == 1 for item in results)
        rates = [item["pass_rate"] for item in results if "pass_rate" in item]
        return {
            "resolved": resolved,
            "resolved_rate": resolved / len(tasks),
            "pass_rate": round(sum(rates) / len(rates), 4) if rates else None,
        }
