import hashlib
import io
import json
import tarfile
import tempfile
import unittest
from importlib.metadata import version
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from eval_anything.benchmarks import ClawGeneral, DeepSWE, TerminalBench
from eval_anything.runner import evaluate
from eval_anything.sources import unpack


class EvaluationTests(unittest.TestCase):
    def test_source_download_is_checked_before_publication_and_reused_offline(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            archive = root / "distribution.tar.gz"
            with tarfile.open(archive, "w:gz") as tar:
                entry = tarfile.TarInfo("upstream/tasks/example/instruction.md")
                entry.size = 4
                tar.addfile(entry, io.BytesIO(b"task"))
                tar.addfile(tarfile.TarInfo("upstream/tasks/example/solution/solve.sh"))
            destination = root / "source"
            with self.assertRaisesRegex(ValueError, "checksum"):
                unpack(archive.as_uri(), "wrong", destination, None)
            self.assertFalse(destination.exists())
            digest = hashlib.sha256(archive.read_bytes()).hexdigest()
            unpack(
                archive.as_uri(), digest, destination, None, include=TerminalBench().includes_source
            )
            self.assertFalse((destination / "tasks/example/solution").exists())
            archive.unlink()
            unpack(archive.as_uri(), digest, destination, None)
            self.assertEqual((destination / "tasks/example/instruction.md").read_text(), "task")

    def test_general_requires_pass_in_every_trial_and_counts_invalid(self):
        tasks = [SimpleNamespace(name=n, metadata={"timeout_seconds": 600}) for n in ("a", "b")]

        def result(name, valid=True):
            return {
                "name": name,
                "score_valid": valid,
                "verification_result": {"score": 0.8, "passed": True} if valid else None,
            }

        rounds = [
            [result("a"), result("b")],
            [result("a"), result("b", False)],
            [result("a"), result("b")],
        ]
        with (
            tempfile.TemporaryDirectory() as temp,
            patch("eval_anything.runner.ew.eval", side_effect=rounds),
            patch("eval_anything.benchmarks.claw.for_round", side_effect=lambda task, *_: task),
        ):
            evaluate(
                tasks,
                object(),
                {},
                1,
                ClawGeneral(
                    judge={"base_url": "http://judge", "api_key": "judge-key"},
                    search={"api_key": "search-key"},
                ),
                Path(temp),
                False,
            )
            summary = json.loads((Path(temp) / "summary.json").read_text())
            self.assertEqual(
                (summary["valid"], summary["invalid"], summary["pass_cubed"]), (5, 1, 0.5)
            )

    def test_full_protocols_run_every_task_and_count_invalid_scores(self):
        for bench in (
            TerminalBench(),
            DeepSWE(gateway={"url": "http://model", "api_key": "key"}),
            ClawGeneral(
                judge={"base_url": "http://judge", "api_key": "key"}, search={"api_key": "key"}
            ),
        ):
            with self.subTest(benchmark=bench.name), tempfile.TemporaryDirectory() as temp:
                tasks = [
                    SimpleNamespace(
                        name=f"task-{i}", metadata={"timeout_seconds": 60, "agent_timeout": 60}
                    )
                    for i in range(bench.size)
                ]

                def simulated_eval(*, tasks, output_dir, size=bench.size, **kwargs):
                    self.assertEqual(len(tasks), size)
                    results = []
                    for i, t in enumerate(tasks):
                        invalid = i == 0 and output_dir.parent.name == "round-1"
                        results.append(
                            {
                                "name": t.name,
                                "score_valid": not invalid,
                                "verification_result": None
                                if invalid
                                else {"score": 1, "passed": True},
                            }
                        )
                    return results

                with (
                    patch.object(bench, "round_tasks", side_effect=lambda tasks, *_: tasks),
                    patch("eval_anything.runner.ew.eval", side_effect=simulated_eval) as sdk,
                ):
                    evaluate(tasks, object(), {}, 4, bench, Path(temp), False)
                summary = json.loads((Path(temp) / "summary.json").read_text())
                rounds = 3 if isinstance(bench, ClawGeneral) else 1
                self.assertEqual(sdk.call_count, rounds)
                self.assertEqual(
                    (summary["tasks"], summary["valid"], summary["invalid"]),
                    (bench.size, bench.size * rounds - 1, 1),
                )
                self.assertEqual(summary["passed_all_trials"], bench.size - 1)
                self.assertEqual(summary["pass_all_rate"], (bench.size - 1) / bench.size)
                self.assertEqual("pass_cubed" in summary, isinstance(bench, ClawGeneral))

    def test_deepswe_build_and_pool_follow_installed_sdk(self):
        from eval_anything.benchmarks import deepswe

        bench = DeepSWE(gateway={"url": "http://model", "api_key": "key"})
        sdk = version("envweaver")
        with (
            patch.object(deepswe, "present", return_value=False),
            patch.object(deepswe, "build") as build,
            patch.object(deepswe, "docker", side_effect=["tools-id", "task-id"]),
            patch.object(deepswe, "HarborTask") as task,
        ):
            task.return_value.image_id = "base-id"
            task.return_value.image = "base:latest"
            task.return_value.resources = {}
            task.return_value.verifier = {"collect": [], "timeout_sec": 30}
            bench.prepare(None, Path("/checkout"), ["task"], None)
        tools, derived = build.call_args_list
        tag, recipe, _ = tools.args
        self.assertIn(f"envweaver=={sdk}", recipe)
        self.assertIn(sdk, tag)
        self.assertIn(sdk, bench.pool_directory)
        self.assertIn(f"FROM {tag} AS tools", derived.args[1])

    def test_claw_existing_runner_needs_no_fixture_download(self):
        from eval_anything.benchmarks.claw import prepare

        with (
            patch.object(prepare, "present", return_value=True),
            patch.object(prepare, "unpack") as download,
            patch.object(prepare, "build_runner") as build,
        ):
            prepare.ensure_claw(Path("/checkout"), ["T1"], None)
        download.assert_not_called()
        build.assert_not_called()

    def test_claw_fetches_verified_fixtures_once_outside_checkout(self):
        from eval_anything.benchmarks.claw import prepare

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            archive = root / "fixtures.tar.gz"
            with tarfile.open(archive, "w:gz") as tar:
                item = tarfile.TarInfo("fixtures/T1/fixtures/docs/task.pdf")
                item.size = 4
                tar.addfile(item, io.BytesIO(b"test"))
            digest = hashlib.sha256(archive.read_bytes()).hexdigest()
            source = root / "sources" / "checkout"
            source.mkdir(parents=True)
            proxy = "http://localhost:29080"
            with (
                patch.object(prepare, "present", side_effect=lambda tag: tag != prepare.CLAW_IMAGE),
                patch.object(prepare, "build_runner") as build,
                patch.object(prepare, "FIXTURES_URL", archive.as_uri()),
                patch.object(prepare, "unpack", wraps=unpack) as download,
            ):
                with self.assertRaisesRegex(ValueError, "checksum"):
                    prepare.ensure_claw(source, ["T1"], proxy)
                build.assert_not_called()
                with patch.object(prepare, "FIXTURES_SHA256", digest):
                    prepare.ensure_claw(source, ["T1"], proxy)
                    dest = source.parent / f"fixtures-{digest}"
                    download.assert_called_with(archive.as_uri(), digest, dest, proxy)
                    build.assert_called_once_with(source, ["T1"], proxy, dest)
                    self.assertEqual((dest / "T1/fixtures/docs/task.pdf").read_bytes(), b"test")
                    self.assertFalse(list(source.iterdir()))
                    archive.unlink()
                    prepare.ensure_claw(source, ["T1"], None)
                    self.assertEqual(build.call_count, 2)

    def test_claw_runner_selects_the_general_split_from_a_full_checkout(self):
        from eval_anything.benchmarks.claw.prepare import build_runner

        def check_build(*args):
            recipe = Path(args[args.index("-f") + 1])
            rules = recipe.with_suffix(".dockerignore").read_text().splitlines()
            self.assertEqual(rules[0], "*")
            self.assertEqual([r for r in rules if r.startswith("!tasks/")], ["!tasks/T1"])
            self.assertIn("!src", rules)
            self.assertIn("fixtures=/supplement", args)
            self.assertIn("COPY --link --from=fixtures / ./tasks", recipe.read_text())
            sdk = version("envweaver")
            self.assertIn(f"ENVWEAVER_VERSION={sdk}", args)
            self.assertIn("envweaver==${ENVWEAVER_VERSION}", recipe.read_text())
            self.assertIn(sdk, args[args.index("-t") + 1])
            self.assertIn(sdk, ClawGeneral.pool_directory)

        with patch("eval_anything.benchmarks.claw.prepare.docker", side_effect=check_build):
            build_runner(Path("/checkout"), ["T1"], None, Path("/supplement"))
