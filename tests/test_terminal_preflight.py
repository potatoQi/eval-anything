import gzip
import hashlib
import io
import json
import os
import runpy
import sys
import tempfile
import threading
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, call, patch

import envweaver as ew

from eval_anything.benchmarks import terminal
from eval_anything.benchmarks.terminal import TerminalBench
from eval_anything.benchmarks.terminal.preparation import (
    VERIFIER_DATA,
    copy_verified,
    download,
    prepare_data,
    wheel_manifest,
)
from eval_anything.cli import main
from eval_anything.preflight import probe


class PreflightTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.bench = TerminalBench(prepare_workers=2)
        self.bench.size = 2
        self.cache = self.root / self.bench.name / self.bench.revision
        self.source = self.cache / "sources" / self.bench.revision
        for name in ("a", "b"):
            folder = self.source / "tasks" / name
            (folder / "tests").mkdir(parents=True)
            (folder / "tests/test.sh").write_text("exit 0")
            (folder / "instruction.md").write_text("do something")
            (folder / "task.toml").write_text(
                "[agent]\ntimeout_sec=123\n[verifier]\ntimeout_sec=20\n"
                '[environment]\ndocker_image="base:1"\ncpus=1\nmemory_mb=512'
            )
        self.images = "task-image base:1\nverifier-image " + self.bench.verifier_image
        self.enterContext(patch.object(terminal, "present", return_value=True))
        self.enterContext(
            patch.object(terminal, "docker", return_value="task-image\nverifier-image")
        )
        self.enterContext(patch("eval_anything.benchmarks.harbor.present", return_value=True))
        self.inspect = self.enterContext(
            patch("eval_anything.benchmarks.harbor.docker", return_value="task-image /app")
        )
        self.enterContext(
            patch.object(
                ew.Runtime, "create", return_value=ew.RuntimeRef("docker", "verifier-image", {})
            )
        )

    def test_verifier_prefers_compatible_local_bookworm_images(self):
        default = "python:3.12-slim-bookworm"
        alternate = "python:3.13-slim-bookworm"
        self.assertEqual(terminal.verifier_base([alternate, default]), default)
        self.assertEqual(
            terminal.verifier_base(["python:3.10-slim-bookworm", alternate]), alternate
        )
        self.assertEqual(
            terminal.verifier_base(["python:3.11-slim", "private/python:3.13-slim-bookworm"]),
            default,
        )
        self.assertEqual(terminal.verifier_base([]), default)
        bench = TerminalBench(pypi_index="https://packages.example/simple")
        with (
            patch.object(terminal, "docker", return_value=alternate),
            patch.object(terminal, "build") as build,
        ):
            bench.build_verifier("http://proxy")
        tag, recipe, proxy = build.call_args.args
        self.assertEqual((tag, proxy), (self.bench.verifier_image, "http://proxy"))
        self.assertTrue(recipe.startswith(f"FROM {alternate}\n"))
        self.assertIn(f"envweaver=={terminal.SDK_VERSION}", recipe)
        self.assertIn("--index-url https://packages.example/simple", recipe)
        self.assertIn("from envweaver import Runtime", recipe)

    def test_private_base_and_offline_wheels(self):
        image = "registry.example:5000/python:3.12"
        bench = TerminalBench(verifier_base_image=image, verifier_wheelhouse=str(self.root))
        self.assertNotEqual(bench.verifier_image, self.bench.verifier_image)
        self.assertNotEqual(bench.pool_directory, self.bench.pool_directory)
        with self.assertRaisesRegex(ValueError, "No wheels"):
            bench.build_verifier(None)
        wheel = self.root / "sample.whl"
        wheel.touch()
        (self.root / "unrelated").touch()
        with patch.object(terminal, "build") as build, patch.object(terminal, "docker") as docker:
            bench.build_verifier(None)
        docker.assert_not_called()
        tag, recipe, _ = build.call_args.args
        self.assertEqual(tag, bench.verifier_image)
        self.assertTrue(recipe.startswith(f"FROM {image}\nRUN --network=none"))
        self.assertIn("--no-index --find-links=/wheels", recipe)
        self.assertEqual(build.call_args.kwargs["files"], [wheel])
        with self.assertRaisesRegex(ValueError, "verifier_base_image"):
            TerminalBench(verifier_base_image="python:3.12\nRUN false")

    def test_verifier_cache_hit_skips_build(self):
        with patch.object(terminal, "build") as build:
            self.bench.generate(self.cache, None, only=["a"])
        build.assert_not_called()

    def test_local_wheel_manifest_and_checksum(self):
        folder = self.root / "wheels"
        folder.mkdir()
        manifest = folder / "sha256.json"
        self.assertEqual(wheel_manifest(self.root), {})
        wheel = folder / "example-1-py3-none-any.whl"
        wheel.write_bytes(b"payload")
        digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
        for bad in ({"../example.whl": digest}, {wheel.name: "wrong"}, []):
            manifest.write_text(json.dumps(bad))
            with self.assertRaisesRegex(ValueError, "manifest"):
                wheel_manifest(self.root)
        manifest.write_text(json.dumps({wheel.name: digest}))
        target = self.root / "staged"
        copy_verified(wheel, target, wheel_manifest(self.root)[wheel.name])
        self.assertEqual(target.read_bytes(), b"payload")
        wheel.write_bytes(b"corrupt")
        with self.assertRaisesRegex(ValueError, "checksum mismatch"):
            copy_verified(wheel, target, digest)
        self.assertFalse(target.exists())

    def test_defaults_and_partial_overrides(self):
        for cfg, expected in [
            ({}, (10800, 32)),
            ({"agent_timeout": 45, "task_runtime_config": {"cpus": 3}}, (45, 3)),
        ]:
            self.bench.runtime(proxy=None, config=cfg, output=None, agent={})
            config = ew.EvalConfig(**cfg)
            self.assertEqual((config.agent_timeout, config.task_runtime_config["cpus"]), expected)
            self.assertEqual(config.task_runtime_config["memory"], "48g")
        for workers in (True, 0, -1, 1.5):
            with self.assertRaises(ValueError):
                TerminalBench(prepare_workers=workers)

    def test_parallel_pool_warm_reuse_and_selection(self):
        barrier = threading.Barrier(2, timeout=5)

        def inspect(*args):
            barrier.wait()
            return "task-image"

        self.inspect.side_effect = inspect
        tasks = self.bench.generate(self.cache, None)
        self.assertEqual([t.name for t in tasks], ["a", "b"])
        self.assertEqual(tasks[0].cwd, "/")
        self.inspect.side_effect = AssertionError("unexpected image lookup")
        self.assertEqual([t.name for t in self.bench.generate(self.cache, None, only=["b"])], ["b"])
        with self.assertRaisesRegex(ValueError, "Unknown tasks"):
            self.bench.generate(self.cache, None, only=["unknown"])

    def test_prepare_collects_failures_and_reuses_successes(self):
        self.inspect.side_effect = OSError("image unavailable")
        with self.assertRaisesRegex(ValueError, "a: OSError.*\nb: OSError"):
            self.bench.generate(self.cache, None)
        self.inspect.side_effect = None
        self.bench.generate(self.cache, None, only=["a"])
        self.assertFalse((self.cache / self.bench.pool_directory / "b").exists())

    def test_check_only_reports_missing_without_touching_cache(self):
        out = io.StringIO()
        empty = self.root / "absent"
        with (
            patch.object(
                sys,
                "argv",
                [
                    "eval-anything",
                    "prepare",
                    self.bench.name,
                    "--check-only",
                    "--cache",
                    str(empty),
                ],
            ),
            patch.object(terminal, "docker", return_value="") as docker,
            patch.object(TerminalBench, "generate") as generate,
            redirect_stdout(out),
            redirect_stderr(io.StringIO()),
            self.assertRaises(SystemExit) as error,
        ):
            main()
        self.assertEqual(error.exception.code, 1)
        self.assertFalse(empty.exists())
        generate.assert_not_called()
        self.assertEqual(docker.call_args.args[:2], ("image", "ls"))
        problems = json.loads(out.getvalue())["problems"]
        self.assertTrue(any("source" in msg for msg in problems))
        self.assertTrue(any("verifier image" in msg for msg in problems))
        self.assertTrue(any("c4-train" in msg for msg in problems))

    def test_failed_probes_report_the_task_names_in_catalog_order(self):
        tasks = self.bench.generate(self.cache, None)
        argv = [
            "eval-anything",
            "prepare",
            self.bench.name,
            "--verify-setup",
            "--cache",
            str(self.root),
        ]
        with (
            patch.object(sys, "argv", argv),
            patch.object(TerminalBench, "generate", return_value=tasks),
            patch("eval_anything.preflight.probe", side_effect=OSError("unavailable")),
            redirect_stdout(io.StringIO()) as output,
            redirect_stderr(io.StringIO()),
            self.assertRaises(SystemExit) as failure,
        ):
            main()
        self.assertEqual(failure.exception.code, 1)
        self.assertEqual(
            json.loads(output.getvalue())["problems"],
            ["a: OSError: unavailable", "b: OSError: unavailable"],
        )

    def test_verify_setup_applies_runtime_without_retaining_instances(self):
        (task,) = self.bench.generate(self.cache, None, only=["a"])
        runtime = task.verifier.runtime
        config = ew.EvalConfig(task_runtime_config={"cpus": 32}, task_connection={})
        with (
            patch.object(
                runtime, "start", side_effect=["task", "verify", "fresh", OSError("failed")]
            ) as start,
            patch.object(runtime, "close") as close,
        ):
            probe(task, config)
            with self.assertRaisesRegex(OSError, "failed"):
                probe(task, config)
        self.assertEqual(close.call_args_list, [call("verify"), call("task"), call("fresh")])
        options = start.call_args_list[0].kwargs
        self.assertEqual(options["ref"].config["cpus"], 32)
        self.assertEqual(task.task_runtime_ref.config["cpus"], 1)
        self.assertEqual(options["setup"], task.setup)
        self.assertEqual(options["context"], task.context)

    def test_download_routes_are_shared_by_verifier_data_and_releases(self):
        url = "https://files.example/release"
        proxy = "http://proxy"
        for setup, hosts, expected in (
            (None, [], None),
            (proxy, ["other.example"], {"http": proxy, "https": proxy}),
            (proxy, ["files.example"], {}),
        ):
            with (
                self.subTest(setup=setup, hosts=hosts),
                patch.object(ew.DownloadCache, "download") as fetch,
            ):
                download(url, "sha256:digest", self.root, setup, hosts)
                fetch.assert_called_once_with(
                    url=url, checksum="sha256:digest", target=self.root, proxies=expected
                )

    def test_mirror_keeps_revision_and_checksum(self):
        (item,) = VERIFIER_DATA["reshard-c4-data"]
        with (
            patch.dict(os.environ, {"HF_ENDPOINT": "https://mirror.example/"}),
            patch.object(ew.DownloadCache, "download") as download,
        ):
            prepare_data("reshard-c4-data", self.root, "http://proxy", ["mirror.example"])
        options = download.call_args.kwargs
        self.assertEqual(options["url"], item["url"].replace("huggingface.co", "mirror.example"))
        self.assertEqual(options["checksum"], "sha256:" + item["sha256"])
        self.assertEqual(options["proxies"], {})

    def test_corrupt_settings_are_reported_before_evaluation(self):
        (task,) = self.bench.generate(self.cache, None, only=["a"])
        (Path(task.verifier.entry).parent / "settings.json").write_text("{}")
        with patch.object(terminal, "docker", return_value=self.images):
            names, problems = self.bench.inventory(self.cache, ["a"])
        self.assertEqual(names, ["a"])
        self.assertIn("invalid package", problems[0])
        with self.assertRaisesRegex(ValueError, "a: KeyError"):
            self.bench.generate(self.cache, None, only=["a"])

    def test_verifier_data_download_repair_and_isolation(self):
        payload = gzip.compress(b"grading material")
        digest = hashlib.sha256(payload).hexdigest()
        hits = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                hits.append(self.path)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(payload)

        server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Handler))
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        item = {
            "url": f"http://127.0.0.1:{server.server_port}/sample",
            "sha256": digest,
            "target": "fixture",
            "gzip": True,
        }
        self.enterContext(patch.dict(VERIFIER_DATA, {"a": [item]}, clear=True))
        self.enterContext(
            patch.dict(
                os.environ,
                {"ENVWEAVER_CACHE_DIR": str(self.root / "downloads"), "NO_PROXY": "127.0.0.1"},
            )
        )
        (task,) = self.bench.generate(self.cache, None, only=["a"])
        self.assertEqual(task.context, [])
        folder = Path(task.verifier.entry).parent
        data = folder / "data" / digest
        self.assertEqual(data.read_bytes(), payload)
        with patch.object(terminal, "docker", return_value=self.images):
            self.assertEqual(self.bench.inventory(self.cache, ["a"]), (["a"], []))
            data.write_bytes(b"broken")
            self.assertIn("corrupt", self.bench.inventory(self.cache, ["a"])[1][0])
        self.bench.generate(self.cache, None, only=["a"])
        self.assertEqual(data.read_bytes(), payload)
        self.assertEqual(hits, ["/sample"])
        self.run_grader(folder)
        with self.assertRaisesRegex(RuntimeError, "collected tests"):
            self.run_grader(folder, tests=0)
        with self.assertRaisesRegex(RuntimeError, "reward.txt"):
            self.run_grader(folder, reward=None)

    def run_grader(self, folder, tests=1, reward="0"):
        runtime = Mock()
        runtime.exec.return_value = (1, "", "")
        uploads = {}

        def upload(*, instance, source, target):
            if source.is_file():
                uploads[target] = source.read_bytes()

        def download(*, instance, source, target):
            target.mkdir()
            (target / "official.log").write_text("log")
            if reward is not None:
                (target / "reward.txt").write_text(reward)
            (target / "ctrf.json").write_text(
                json.dumps({"results": {"summary": {"tests": tests}}})
            )

        runtime.upload.side_effect = upload
        runtime.download.side_effect = download
        out = io.StringIO()
        with (
            chdir(folder),
            patch.object(sys, "argv", ["run.py", "--instance", "test"]),
            patch.object(ew, "Runtime", return_value=runtime),
            redirect_stdout(out),
        ):
            runpy.run_path("run.py")
        self.assertEqual(uploads, {"/app/fixture": b"grading material"})
        self.assertEqual(json.loads(out.getvalue())["score"], 0)
        self.assertEqual(runtime.exec.call_count, 1)
