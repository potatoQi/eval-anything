import hashlib
import json
import os
from typing import ClassVar

import envweaver as ew

from ...sources import checksum, validate_proxy
from ..base import Benchmark
from ..docker import runtime_proxy
from .data import GOLD, Dataset
from .preparation import (
    ASSETS,
    HOME,
    IMAGE,
    check_dependencies,
    check_services,
    check_task,
    ensure_images,
    inventory,
)
from .submissions import export_run
from .web.gateway import gateway
from .web.keys import parse_keys, read_key_file


class GDPval(Benchmark):
    name = "gdpval-aa-v2.1"
    revision = GOLD[1]
    size = 220
    harness = "StirrupAgent"
    fixed_harness = True
    generation_only = True
    harness_defaults: ClassVar[dict] = {"StirrupAgent": {"view_image": True}}

    prepare_cached = True
    inventory = inventory
    check_dependencies = check_dependencies
    check_services = check_services

    def __init__(
        self,
        *,
        image=None,
        verifier_image=None,
        brave_api_key=None,
        serper_api_key=None,
        brave_api_key_file=None,
        serper_api_key_file=None,
        search_backend="brave",
        fetch_backend="stirrup",
        prepare_workers=4,
        web_proxy=None,
    ):
        if search_backend not in ("brave", "serper"):
            raise ValueError("search_backend must be brave or serper")
        if fetch_backend not in ("stirrup", "serper"):
            raise ValueError("fetch_backend must be stirrup or serper")
        if type(prepare_workers) is not int or prepare_workers < 1:
            raise ValueError("prepare_workers must be a positive integer")
        self.prepare_workers = prepare_workers
        self.web_proxy = validate_proxy(web_proxy) if web_proxy not in (None, "") else web_proxy
        self.routes = {"search": search_backend, "fetch": fetch_backend}
        self.keys = {}
        self.key_files = {}
        for name, value, filename in (
            ("brave", brave_api_key, brave_api_key_file),
            ("serper", serper_api_key, serper_api_key_file),
        ):
            if filename is not None:
                if value is not None:
                    raise ValueError(f"Choose either {name}_api_key_file or {name}_api_key")
                if not isinstance(filename, str) or not filename.strip():
                    raise ValueError(f"{name}_api_key_file requires a nonempty path")
                self.key_files[name] = filename
            elif value is not None:
                self.keys[name] = parse_keys(value, name + "_api_key")
        self.image = image or IMAGE
        self.verifier_image = verifier_image or self.image
        self.pool_directory = (
            "pool-office-v2-"
            + hashlib.sha256(json.dumps([self.image, self.verifier_image]).encode()).hexdigest()[
                :16
            ]
        )

    def load_source(self, cache, proxy):
        return Dataset(cache.parent.parent, GOLD, proxy)

    def catalog(self, source):
        return sorted(source.rows)

    def prepare(self, pool, source, names, proxy):
        ensure_images(self, proxy)
        cached = {name for name in names if (pool.root / name / "task.json").exists()}
        if errors := self.parallel(
            lambda name: check_task(self, pool, source, name), sorted(cached)
        ):
            raise ValueError(
                "Damaged GDPval task pool. Use a fresh --cache or move the affected task folders aside:\n"
                + "\n".join(errors)
            )
        missing = [name for name in names if name not in cached]
        if not missing:
            return
        references = source.preload(
            "reference_files", missing, resolve=source.reference, workers=self.prepare_workers
        )
        config = {"command": ["sleep", "infinity"]}
        task_ref = ew.RuntimeRef("docker", self.image, config)
        verifier_ref = ew.RuntimeRef("docker", self.verifier_image, config)
        verifier = ew.Verifier(
            entry=ASSETS / "receipt/run.py",
            runtime=pool.runtime,
            timeout=60,
            requires_task_instance=False,
        )
        template = (ASSETS / "user.txt").read_text()
        without_refs = (
            template[: template.index("## Reference Files Location")]
            + template[template.index("## Completing Your Work") :]
        )

        def save(name):
            row = source.rows[name]
            context = [
                {"source": str(references[p]), "target": f"{HOME}/{p}"}
                for p in row["reference_files"]
            ]
            if context:
                prompt = template.replace(
                    "- [absolute path to each reference file]",
                    "\n".join("- " + c["target"] for c in context),
                )
            else:
                prompt = without_refs
            pool.save(
                name=name,
                goal=[
                    {"type": "text", "text": prompt.replace("[task description]", row["prompt"])}
                ],
                cwd=HOME,
                metadata={
                    "agent_timeout": 10800,
                    "reference_sha256": [checksum(references[p]) for p in row["reference_files"]],
                },
                task_runtime_ref=task_ref,
                context=context,
                verifier_runtime_ref=verifier_ref,
                verifier=verifier,
            )

        if errors := self.parallel(save, missing):
            raise ValueError("\n".join(errors))

    def gateway_proxy(self, runtime_proxy):
        return runtime_proxy if self.web_proxy is None else self.web_proxy

    def configure_probe(self, proxy, config):
        # No harness, search credentials or model are needed for setup.
        self.network(config)

    @staticmethod
    def network(config):
        network = (config.get("task_runtime_config") or {}).get("network") or "bridge"
        if network == "none":
            raise ValueError("GDPval web tools require a Docker network")
        return network

    def runtime(self, *, output, proxy, config, agent):
        self.output = output
        required = {
            "version": "0.2.2",
            "max_turns": 250,
            "command_timeout": 600,
            "context_summarization_cutoff": 0.7,
            "allow_abandon": True,
            "web": True,
            "submission_dir": HOME,
            "system_prompt_mode": "replace",
            "system_prompt": (ASSETS / "system.txt").read_text(),
        }
        for k, v in required.items():
            if k in agent and agent[k] != v:
                raise ValueError(f"GDPval-AA requires the official submission setting for {k}")
        agent.update(required)
        for key in ("model", "context_window_tokens"):
            if key not in agent:
                raise ValueError(f"Set {key} for the selected model")
        env = agent.setdefault("env", {})
        if proxy:
            runtime_proxy({"env": env}, proxy, agent)
        active = {}
        for name in ("brave", "serper"):
            variable = name.upper() + "_API_KEY"
            if variable in (config.get("task_runtime_config") or {}).get("env", {}):
                raise ValueError(f"Keep {variable} on the host, outside task_runtime_config.env")
            explicit = env.pop(variable, None)
            if name not in self.routes.values():
                continue
            if name in self.key_files:
                active[name] = read_key_file(self.key_files[name], name + "_api_key_file")
            else:
                active[name] = self.keys.get(name) or parse_keys(
                    explicit if explicit is not None else os.environ.get(variable), variable
                )
        self.key_digest = hashlib.sha256(json.dumps(active, sort_keys=True).encode()).hexdigest()
        env.update(
            GDPVAL_SEARCH_BACKEND=self.routes["search"], GDPVAL_FETCH_BACKEND=self.routes["fetch"]
        )
        return gateway(
            output, env, self.network(config), self.gateway_proxy(proxy), self.routes, active
        )

    def run_protocol(self, tasks, run_round):
        entries = export_run(self.output, {t.name for t in tasks}, run_round)
        return {
            "submissions": len(entries),
            "submitted": sum(v["status"] == "submitted" for v in entries.values()),
            "empty": sum(v["status"] == "empty" for v in entries.values()),
            "errors": sum(v["status"] == "error" for v in entries.values()),
        }
