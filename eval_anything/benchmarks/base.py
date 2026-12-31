import fcntl
import subprocess
from abc import ABC, abstractmethod
from concurrent.futures import ThreadPoolExecutor
from typing import ClassVar

import envweaver as ew
from envweaver.errors import EnvWeaverError

from ..sources import unpack


class Benchmark(ABC):
    name: str
    harness: str
    repo: str
    revision: str
    checksum: str
    size: int
    pool_directory = "pool"
    prepare_cached = False
    prepare_workers = 1
    # Implement inventory(cache, only) to expose "prepare". It must return
    # (task names, problems) without downloading resources or starting tasks.
    inventory = None
    # Optional check in the disposable task sandbox after setup.
    check_dependencies = None
    trials = 1
    harness_defaults: ClassVar[dict] = {}
    generation_only = False
    fixed_harness = False
    bindings = ()

    # Optional filter on paths relative to the pinned checkout.
    includes_source = None

    @abstractmethod
    def catalog(self, source):
        """Return the upstream task names."""

    @abstractmethod
    def prepare(self, pool, source, names, proxy):
        """Prepare the benchmark environment and save missing tasks."""

    @abstractmethod
    def runtime(self, *, output, proxy, config, agent):
        """Configure Eval and return a context providing runtime harness bindings."""

    def configure_probe(self, proxy, config):
        self.runtime(proxy=proxy, config=config, agent={}, output=None)

    def resolve_revision(self, saved, proxy):
        """Return the source commit for this run."""
        return self.revision

    def fetch_source(self, source, proxy):
        unpack(
            f"https://codeload.github.com/{self.repo}/tar.gz/{self.revision}",
            self.checksum,
            source,
            proxy,
            include=self.includes_source,
        )

    def load_source(self, cache, proxy):
        source = cache / "sources" / self.revision
        self.fetch_source(source, proxy)
        return source

    def generate(self, cache, proxy, *, only=None):
        with (cache / "prepare.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            source = self.load_source(cache, proxy)
            names = self.catalog(source)
            if len(names) != self.size or len(set(names)) != self.size:
                raise ValueError("Incomplete or duplicate upstream task catalog")
            if only:
                if unknown := set(only).difference(names):
                    raise ValueError(f"Unknown tasks: {sorted(unknown)}")
                names = [name for name in names if name in only]
            pool = ew.TaskPool(
                root=cache / self.pool_directory, runtime=ew.Runtime(root=cache / "runtime")
            )
            refs = {n: pool.root / n / "task.json" for n in names}
            missing = [n for n, path in refs.items() if not path.exists()]
            print(f"{self.name}: {len(names)} tasks, {len(missing)} to prepare", flush=True)
            self.prepare(pool, source, names if self.prepare_cached else missing, proxy)
            return [pool.load(task_ref=ref) for ref in refs.values()]

    def parallel(self, function, items, *, key=str):
        with ThreadPoolExecutor(max_workers=self.prepare_workers) as workers:
            futures = [(key(item), workers.submit(function, item)) for item in items]
            errors = []
            for name, future in futures:
                try:
                    future.result()
                except (
                    EnvWeaverError,
                    OSError,
                    subprocess.SubprocessError,
                    ValueError,
                    KeyError,
                    TypeError,
                ) as exc:
                    errors.append(f"{name}: {type(exc).__name__}: {exc}")
            return errors

    def agent_timeout(self, task):
        return task.metadata["agent_timeout"]

    def round_tasks(self, tasks, output, number):
        return tasks

    @abstractmethod
    def run_protocol(self, tasks, run_round):
        """Schedule this benchmark's rounds and return its pass metrics."""
