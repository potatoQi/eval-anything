"""Model-free preparation and disposable sandbox checks for Docker benchmarks."""

import json
import os
import sys
from contextlib import ExitStack, redirect_stdout
from dataclasses import replace

import envweaver as ew
from envweaver._util import merge_dicts

from .benchmarks import BENCHMARKS
from .certificates import register_ca_bootstrap, task_ca_bundle, with_task_ca
from .runner import expand


def probe(task, config, check_dependencies=None):
    """Exercise the real Runtime.start path and close both instances on every exit."""
    runtime = task.verifier.runtime
    with ExitStack() as instances:

        def start(ref, overrides, connection, context, setup):
            instance = runtime.start(
                ref=replace(ref, config=merge_dicts(ref.config, overrides)),
                context=context,
                setup=setup,
                connection=connection,
            )
            instances.callback(runtime.close, instance)
            return instance

        sandbox = start(
            task.task_runtime_ref,
            config.task_runtime_config,
            config.task_connection,
            task.context,
            task.setup,
        )
        start(
            task.verifier_runtime_ref,
            config.verifier_runtime_config,
            config.verifier_connection,
            [],
            None,
        )
        if check_dependencies is not None:
            check_dependencies(task, sandbox)


def prepare(args):
    benchmark = BENCHMARKS[args.benchmark](**expand(args.benchmark_settings, os.environ))
    cache = args.cache.resolve() / benchmark.name / benchmark.revision
    if args.check_services is not None and (
        not args.verify_setup or not hasattr(benchmark, "check_services")
    ):
        raise ValueError("--check-services requires --verify-setup and a supported benchmark")
    if args.check_only:
        names, problems = benchmark.inventory(cache, args.task)
    else:
        if args.verify_setup:
            options = expand(args.eval_settings, os.environ)
            benchmark.configure_probe(args.runtime_proxy, options)
            config = ew.EvalConfig(**options)
        elif args.eval_settings:
            # Validate explicit CLI settings even when no sandbox is requested.
            ew.EvalConfig(**expand(args.eval_settings, os.environ))
        cache.mkdir(parents=True, exist_ok=True)
        with redirect_stdout(sys.stderr):
            tasks = benchmark.generate(cache, args.setup_proxy, only=args.task)
        names = [task.name for task in tasks]
        problems = []
        if args.verify_setup:
            with task_ca_bundle(os.environ.get("SSL_CERT_FILE"), options) as bundle:
                register_ca_bootstrap(tasks, bundle)

                def check(task, sandbox):
                    if benchmark.check_dependencies:
                        benchmark.check_dependencies(task, sandbox)
                    if args.check_services is not None and task.name == names[0]:
                        benchmark.check_services(
                            task, sandbox, args.check_services, args.runtime_proxy
                        )

                problems = benchmark.parallel(
                    lambda task: probe(with_task_ca(task, bundle), config, check),
                    tasks,
                    key=lambda task: task.name,
                )
    print(
        json.dumps(
            {
                "benchmark": benchmark.name,
                "revision": benchmark.revision,
                "tasks": len(names),
                "pool": str(cache / benchmark.pool_directory),
                "check_only": args.check_only,
                "verify_setup": args.verify_setup,
                "problems": problems,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    if problems:
        raise ValueError(f"Preparation found {len(problems)} problem(s)")
