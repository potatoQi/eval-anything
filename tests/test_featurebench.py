import base64
import hashlib
import json
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

import envweaver as ew
from envweaver.errors import VerifierError

from eval_anything.benchmarks import BENCHMARKS, FeatureBenchFast, featurebench
from eval_anything.benchmarks.featurebench.replay import CAPTURE, PatchVerifier
from eval_anything.runner import agent_class


def example():
    return {
        "instance_id": "org__project.example.lv1",
        "repo": "org/project",
        "image_name": "libercoders/example",
        "base_commit": "123",
        "problem_statement": "implement this feature",
        "patch": "mask",
        "test_patch": "PRIVATE TEST\n",
        "FAIL_TO_PASS": ["tests/new.py"],
        "PASS_TO_PASS": ["tests/old.py"],
        "repo_settings": json.dumps(
            {
                "docker_specs": {"run_args": {"shm_size": "4g"}},
                "test_cmd": "pytest -rA",
                "timeout_run": 60,
                "timeout_one": 10,
            }
        ),
    }


class FeatureBenchTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.bench = FeatureBenchFast()
        self.row = example()
        self.wheel = self.root / "test.whl"
        self.wheel.write_bytes(b"test wheel")
        self.enterContext(
            patch.object(featurebench, "WHEEL_SHA", hashlib.sha256(b"test wheel").hexdigest())
        )
        self.pool = ew.TaskPool(root=self.root / "pool", runtime=ew.Runtime())
        self.bench.rows = {self.row["instance_id"]: self.row}

    def package(self):
        featurebench.package(self.pool, self.row, "image", self.wheel)
        return self.pool.load(task_ref=self.pool.root / self.row["instance_id"] / "task.json")

    def test_protocol_and_harness(self):
        self.assertIs(BENCHMARKS["featurebench-fast"], FeatureBenchFast)
        from eval_anything.benchmarks.featurebench.agent import ModelOnly, RestrictedMini

        mini = agent_class(self.bench, self.bench.harness)
        self.assertTrue(issubclass(mini, RestrictedMini))
        self.assertTrue(issubclass(mini, ModelOnly))
        terminus = agent_class(self.bench, "Terminus2Agent")
        self.assertTrue(issubclass(terminus, ew.Terminus2Agent))
        self.assertTrue(issubclass(terminus, ModelOnly))
        self.assertIs(
            agent_class(BENCHMARKS["terminal-bench-2.1"](), "MiniSweAgent"), ew.MiniSweAgent
        )
        scores = [
            ("one", {"score": 1, "pass_rate": 1}),
            ("two", {"score": 0, "pass_rate": 0.5}),
            ("invalid", {}),
        ]
        result = self.bench.run_protocol(scores, lambda n: scores)
        self.assertEqual(result, {"resolved": 1, "resolved_rate": 1 / 3, "pass_rate": 0.75})
        cfg = {}
        self.bench.runtime(
            output=None,
            proxy="http://proxy",
            config=cfg,
            agent={"env": {"OPENAI_API_BASE": "http://api/v1"}},
        )
        self.assertIn("api", cfg["task_runtime_config"]["env"]["NO_PROXY"].split(","))
        self.assertNotIn("verifier_runtime_config", cfg)

    def test_separate_materials_and_cached_integrity(self):
        task = self.package()
        self.bench.validate(task, "image")
        self.assertEqual(task.cwd, "/testbed")
        self.assertEqual(task.goal, [{"type": "text", "text": "implement this feature"}])
        self.assertEqual(task.task_runtime_ref.config["shm_size"], "4g")
        self.assertEqual(task.verifier_runtime_ref.config["network"], "none")
        self.assertNotIn("network", task.task_runtime_ref.config)
        setup = Path(task.context[0]["source"])
        grader = Path(task.verifier.entry).parent
        self.assertFalse((setup / "test.diff").exists())
        self.assertNotIn("PRIVATE TEST", repr(task))
        self.assertEqual(json.loads((setup / "setup.json").read_text())["hidden"], "tests/new.py")
        self.assertEqual((grader / "test.diff").read_text(), "PRIVATE TEST\n")
        with self.assertRaisesRegex(ValueError, "changed image"):
            self.bench.validate(task, "other")
        for path in (setup / "mask.diff", grader / "mask.diff", grader / "run.py"):
            original = path.read_bytes()
            path.write_bytes(original + b"\r\n")
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "task material"):
                self.bench.validate(task, "image")
            path.write_bytes(original)
        (grader / "test.diff").write_text("corrupted")
        with self.assertRaisesRegex(ValueError, "test.diff"):
            self.bench.validate(task, "image")

    def test_cached_task_cannot_skip_masking_or_change_the_verifier(self):
        task = self.package()
        for overrides in (
            {"name": "unrelated"},
            {"setup": None},
            {"setup": {"command": ["true"], "timeout": 600}},
            {"cwd": "/"},
            {"metadata": {"agent_timeout": 1}},
        ):
            with self.subTest(overrides=overrides), self.assertRaisesRegex(ValueError, "changed"):
                self.bench.validate(replace(task, **overrides), "image")
        task.verifier.requires_task_instance = False
        with self.assertRaisesRegex(ValueError, "Verifier configuration"):
            self.bench.validate(task, "image")
        task.verifier.requires_task_instance = True
        (Path(task.verifier.entry).parent / "candidate.diff").touch()
        with self.assertRaisesRegex(ValueError, "Unexpected files"):
            self.bench.validate(task, "image")

    def test_prepare_and_offline_check_use_the_same_image_id(self):
        cache = self.root / "cache"
        source = cache / "sources" / self.bench.revision
        data = source / featurebench.DATA
        data.parent.mkdir(parents=True)
        data.write_bytes(b"catalog")
        self.bench.checksum = hashlib.sha256(data.read_bytes()).hexdigest()
        (source / "featurebench.whl").write_bytes(self.wheel.read_bytes())
        pool = ew.TaskPool(root=cache / self.bench.pool_directory, runtime=ew.Runtime())
        tag = self.row["image_name"]
        names = list(self.bench.rows)
        with (
            patch.object(self.bench, "catalog", return_value=names),
            patch.object(featurebench, "docker") as docker,
        ):
            docker.return_value = f"{tag}:old sha256:old\n{tag}:latest sha256:current"
            self.bench.prepare(pool, source, names, None)
            self.assertEqual(self.bench.inventory(cache), (names, []))
            docker.return_value = f"{tag}:old sha256:current"
            self.assertIn("missing image", self.bench.inventory(cache)[1][0])
            docker.return_value = f"{tag}:latest sha256:changed"
            self.assertIn("changed image", self.bench.inventory(cache)[1][0])
            with self.assertRaisesRegex(ValueError, "changed image"):
                self.bench.prepare(pool, source, names, None)
            self.assertTrue(all(c.args[:2] == ("image", "ls") for c in docker.call_args_list))

    def test_bad_rows_and_missing_cache(self):
        for value in ([], ["a", "b"], ["../escape"], ["/outside"], ["/testbed/tests/new.py"]):
            self.row["FAIL_TO_PASS"] = value
            with self.assertRaises(ValueError):
                self.package()
        with patch.object(ew.DownloadCache, "download") as download:
            names, problems = self.bench.inventory(self.root)
            self.assertFalse(names)
            self.assertEqual(len(problems), 2)
            download.assert_not_called()

    def test_verified_local_copy_cache_and_fallback(self):
        target = self.root / "copy"
        digest = hashlib.sha256(self.wheel.read_bytes()).hexdigest()
        with patch.object(ew.DownloadCache, "download") as get:
            featurebench.obtain(target, "https://example", digest, None, self.wheel)
            featurebench.obtain(target, "https://example", digest, None)
            get.assert_not_called()
            target.write_bytes(b"broken")
            featurebench.obtain(target, "https://example", digest, "http://proxy")
            self.assertEqual(get.call_args.kwargs["checksum"], "sha256:" + digest)
            self.assertEqual(get.call_args.kwargs["proxies"], {"https": "http://proxy"})

    def test_git_patch_preserves_commits_new_files_deletions_and_excludes_binary(self):
        def git(*args):
            subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True)

        git("init", "-q")
        git("config", "user.name", "Test")
        git("config", "user.email", "test@example.com")
        p = self.root / "tracked"
        p.write_text("old\n")
        git("add", "tracked")
        git("commit", "-qm", "baseline")
        git("update-ref", "refs/featurebench/base", "HEAD")
        p.unlink()
        git("commit", "-qam", "deletion")
        (self.root / "new file").write_bytes(b"new\n")
        (self.root / "binary file").write_bytes(b"abc\0def")
        result = subprocess.check_output(["bash", "-c", CAPTURE], cwd=self.root)
        diff = base64.b64decode(result, validate=True)
        self.assertIn(b"deleted file", diff)
        self.assertIn(b"new file", diff)
        self.assertNotIn(b"binary file", diff)

    def test_patch_only_relay_and_capture_error(self):
        task = self.package()
        [wrapped] = self.bench.round_tasks([task], self.root, 1)
        v = wrapped.verifier
        self.assertIsInstance(v, PatchVerifier)
        self.assertIsNot(v, task.verifier)
        candidate = b"line\n" * 75000
        task_instance = Mock()
        verifier_instance = Mock()
        with (
            patch.object(
                v.runtime, "exec", return_value=(0, base64.b64encode(candidate).decode(), "")
            ) as execute,
            patch.object(ew.Verifier, "run", autospec=True, return_value={"score": 1}) as run,
        ):
            self.assertEqual(v.run(verifier_instance, task_instance=task_instance), {"score": 1})
            self.assertFalse(run.call_args.args[0].requires_task_instance)
            self.assertNotIn("task_instance", run.call_args.kwargs)
            self.assertEqual(v.destination.read_bytes(), candidate)
            execute.return_value = (1, "", "capture failed")
            with self.assertRaisesRegex(VerifierError, "capture failed"):
                v.run(verifier_instance, task_instance=task_instance)
            run.assert_called_once()


class FastReplayIntegrationTests(unittest.TestCase):
    """Offline replay against a previously prepared task. No model or Docker pulls."""

    def test_packaging_black_box(self):
        b = FeatureBenchFast()
        root = Path(".cache/eval-anything").resolve() / b.name / b.revision / b.pool_directory
        task_ref = root / "pypa__packaging.013f3b03.test_metadata.e00b5801.lv1/task.json"
        if not task_ref.is_file():
            self.skipTest("requires local prepared FeatureBench packaging task")
        runtime = ew.Runtime()
        pool = ew.TaskPool(root=root, runtime=runtime)
        original = pool.load(task_ref=task_ref)
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        [task] = b.round_tasks([original], tmp, 1)
        solver = runtime.start(ref=task.task_runtime_ref, context=task.context, setup=task.setup)
        self.addCleanup(runtime.close, solver)

        def solve(script):
            code, out, err = runtime.exec(
                instance=solver, cwd=task.cwd, command=["bash", "-ec", script]
            )
            self.assertEqual(code, 0, (out, err))

        def grade():
            verifier = runtime.start(ref=task.verifier_runtime_ref)
            try:
                return task.verifier.run(verifier, task_instance=solver)
            finally:
                runtime.close(verifier)

        solve(
            "test ! -e tests/test_metadata.py; test ! -e /root/my_repo; "
            "test ! -e /tmp/featurebench-setup; test $(git rev-list HEAD --count) = 1"
        )
        self.assertEqual(grade()["reason"], "empty_patch")

        # Recover only the implementation from an untouched image, never the hidden test.
        pristine = runtime.start(ref=task.verifier_runtime_ref)
        try:
            runtime.download(
                instance=pristine, source="/root/my_repo/src/packaging", target=tmp / "package"
            )
        finally:
            runtime.close(pristine)
        runtime.upload(instance=solver, source=tmp / "package", target="/testbed/src/packaging")
        # A replacement hidden test submitted by the solver must not affect the verdict.
        solve(
            "echo 'def test_fake(): assert False' > tests/test_metadata.py; "
            "git add -A; git commit --amend -qm implementation"
        )
        self.assertEqual(grade()["score"], 1)
        self.assertIn(b"test_fake", task.verifier.destination.read_bytes())
        solve("printf '\\ndef test_regression():\\n    assert False\\n' >> tests/test_tags.py")
        result = grade()
        self.assertTrue(result["f2p_passed"])
        self.assertFalse(result["p2p_passed"])
        self.assertEqual(result["score"], 0)

        # A missing baseline is an infrastructure error, never a valid empty answer.
        solve("git update-ref -d refs/featurebench/base")
        with self.assertRaisesRegex(VerifierError, "Failed to capture"):
            grade()

        rejected = tmp / "bad.diff"
        rejected.write_bytes(b"invalid patch\n")
        verifier = runtime.start(ref=task.verifier_runtime_ref)
        try:
            isolated = ew.Verifier(
                original.verifier.entry,
                runtime=runtime,
                timeout=original.verifier.timeout,
                requires_task_instance=False,
            )
            result = isolated.run(
                verifier, files=[{"source": rejected, "target": "candidate.diff"}]
            )
            self.assertEqual(result["score"], 0)
            self.assertEqual(result["reason"], "patch_rejected")
        finally:
            runtime.close(verifier)
