import io
import os
import ssl
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

import envweaver as ew
from envweaver._util import merge_dicts
from envweaver.runtime.docker import DockerBackend

from eval_anything import preflight
from eval_anything.benchmarks import TerminalBench
from eval_anything.certificates import (
    APT_TARGET,
    CA_ENV,
    CA_TARGET,
    register_ca_bootstrap,
    task_ca_bundle,
    with_task_ca,
)
from eval_anything.cli import main


class TaskCertificateTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.file = self.root / "host.pem"
        self.bundle = {APT_TARGET: self.root / "apt.conf", CA_TARGET: self.file}
        self.task = ew.Task(
            name="example",
            task_ref="test.json",
            goal=[],
            metadata={"agent_timeout": 30},
            task_runtime_ref=ew.RuntimeRef("docker", "image", {"env": {"KEEP": "yes"}}),
            context=[{"source": "input", "target": "/input"}],
            cwd="/",
            verifier_runtime_ref=ew.RuntimeRef("docker", "grader"),
            verifier=Mock(),
        )

    def test_unset_explicit_and_non_docker(self):
        for path, options in (
            (None, {}),
            ("", {}),
            ("missing", {"task_runtime_config": {"env": {"SSL_CERT_FILE": "/custom"}}}),
        ):
            with task_ca_bundle(path, options) as bundle:
                self.assertIsNone(bundle)
                self.assertIs(with_task_ca(self.task, bundle), self.task)
        for ref in (
            ew.RuntimeRef("qemu", "disk"),
            ew.RuntimeRef("docker", "image", {"env": {"SSL_CERT_FILE": "/custom"}}),
        ):
            task = replace(self.task, task_runtime_ref=ref)
            self.assertIs(with_task_ca(task, self.bundle), task)
            register_ca_bootstrap([task], self.bundle)
            task.verifier.runtime.register.assert_not_called()

    def test_eval_apt_override_leaves_existing_context_alone(self):
        cert = ssl.create_default_context().get_ca_certs(binary_form=True)[0]
        self.file.write_text(ssl.DER_cert_to_PEM_cert(cert))
        config = {"task_runtime_config": {"env": {"APT_CONFIG": "/custom.conf"}}}
        task = replace(self.task, context=[{"source": "user.conf", "target": APT_TARGET}])
        with task_ca_bundle(self.file, config) as bundle:
            self.assertEqual(list(bundle), [CA_TARGET])
            injected = with_task_ca(task, bundle)
            self.assertEqual(injected.context[:-1], task.context)
            self.assertNotIn("APT_CONFIG", injected.task_runtime_ref.config["env"])

    def test_invalid_bundle_and_target_conflict(self):
        self.file.write_text("not a certificate")
        for path in (self.file, self.root, self.root / "missing"):
            with self.assertRaisesRegex(ValueError, "SSL_CERT_FILE"), task_ca_bundle(path, {}):
                self.fail("invalid CA accepted")
        task = replace(self.task, context=[{"source": "existing", "target": CA_TARGET}])
        with self.assertRaisesRegex(ValueError, "conflicting task context"):
            with_task_ca(task, self.bundle)

    def test_explicit_apt_config_and_context_conflicts(self):
        ref = ew.RuntimeRef("docker", "image", {"env": {"APT_CONFIG": "/own.conf"}})
        custom = replace(self.task, task_runtime_ref=ref)
        injected = with_task_ca(custom, self.bundle)
        self.assertEqual(injected.task_runtime_ref.config["env"]["APT_CONFIG"], "/own.conf")
        self.assertEqual(injected.context[:-1], custom.context)
        collision = replace(self.task, context=[{"source": "other", "target": APT_TARGET}])
        with self.assertRaisesRegex(ValueError, APT_TARGET):
            with_task_ca(collision, self.bundle)

    def test_python_bootstrap_copies_ca_before_apt_and_cleans_up_on_failure(self):
        runtime = ew.Runtime()
        self.task.verifier.runtime = runtime
        register_ca_bootstrap([self.task], self.bundle)
        ref = with_task_ca(self.task, self.bundle).task_runtime_ref
        calls = []

        def docker(command, *args, **kwargs):
            calls.append((command, args))
            if command == "run":
                return "cid"
            if command == "exec":
                return "apt"
            if command == "inspect":
                return '[{"State":{"Running":true},"Mounts":[]}]'
            return ""

        with (
            patch.object(DockerBackend, "_docker", side_effect=docker),
            patch("envweaver.runtime.docker.prepare_python", side_effect=ValueError("bootstrap")),
            self.assertRaisesRegex(ValueError, "bootstrap"),
        ):
            runtime.start(ref)
        self.assertEqual([c for c, _ in calls], ["run", "exec", "cp", "cp", "inspect", "rm"])
        self.assertCountEqual(
            [args for cmd, args in calls if cmd == "cp"],
            [(self.file, "cid:" + CA_TARGET), (self.root / "apt.conf", "cid:" + APT_TARGET)],
        )
        self.assertEqual(calls[-1][1][0], "--force")

    def test_upload_failure_removes_container_and_verifier_has_no_extra_copy(self):
        runtime = ew.Runtime()
        self.task.verifier.runtime = runtime
        register_ca_bootstrap([self.task], self.bundle)
        ref = with_task_ca(self.task, self.bundle).task_runtime_ref
        with (
            patch.object(
                DockerBackend, "_docker", side_effect=["cid", "apt", OSError("copy"), ""]
            ) as send,
            self.assertRaisesRegex(OSError, "copy"),
        ):
            runtime.start(ref)
        self.assertEqual([c.args[0] for c in send.call_args_list], ["run", "exec", "cp", "rm"])
        with (
            patch.object(
                DockerBackend, "_docker", side_effect=["other", OSError("inspect"), ""]
            ) as send,
            self.assertRaisesRegex(OSError, "inspect"),
        ):
            runtime.start(self.task.verifier_runtime_ref)
        self.assertEqual([c.args[0] for c in send.call_args_list], ["run", "inspect", "rm"])

    def test_run_and_verify_setup_use_same_certs_without_mutating_pool(self):
        roots = ssl.create_default_context().get_ca_certs(binary_form=True)
        if len(roots) < 2:
            self.skipTest("requires two trusted CA certificates")
        cert = ssl.DER_cert_to_PEM_cert(roots[0])
        self.file.write_text("# host-only comment\n" + cert)
        self.enterContext(patch.dict(os.environ, SSL_CERT_FILE=str(self.file)))
        self.enterContext(patch.object(TerminalBench, "generate", return_value=[self.task]))
        self.enterContext(patch.object(TerminalBench, "round_tasks", return_value=[self.task]))
        self.enterContext(redirect_stdout(io.StringIO()))
        seen = []

        def check(task, config, check_dependencies=None):
            self.assertEqual(task.context[:-2], self.task.context)
            self.assertEqual(task.context[-2]["target"], APT_TARGET)
            apt = Path(task.context[-2]["source"])
            self.assertEqual(apt.read_text(), f'Acquire::https::CaInfo "{CA_TARGET}";\n')
            self.assertEqual(task.task_runtime_ref.config["env"]["APT_CONFIG"], APT_TARGET)
            self.assertEqual(task.context[-1]["target"], CA_TARGET)
            source = Path(task.context[-1]["source"])
            self.assertEqual(source.read_text(), cert)
            seen.append(source)
            combined = merge_dicts(task.task_runtime_ref.config, config.task_runtime_config)
            env = combined["env"]
            for key in CA_ENV:
                self.assertEqual(env[key], "/override" if key == "PIP_CERT" else CA_TARGET)
            self.assertEqual(env["KEEP"], "yes")
            self.assertEqual(env["HTTPS_PROXY"], "http://proxy:8080")
            self.assertIs(task.verifier_runtime_ref, self.task.verifier_runtime_ref)
            self.assertEqual(config.verifier_runtime_config, {})

        def evaluate(*, tasks, config, **kwargs):
            check(tasks[0], config)
            return [{"name": "example", "score_valid": True, "verification_result": {"score": 1}}]

        self.enterContext(patch("eval_anything.runner.ew.eval", side_effect=evaluate))
        self.enterContext(patch.object(preflight, "probe", side_effect=check))

        def invoke(command, *options):
            argv = [
                "eval-anything",
                command,
                TerminalBench.name,
                "--cache",
                str(self.root / "cache"),
                "--runtime-proxy",
                "http://proxy:8080",
                "--eval-settings",
                '{"task_runtime_config":{"env":{"PIP_CERT":"/override"}}}',
                *options,
            ]
            with patch.object(sys, "argv", argv):
                main()

        invoke("prepare", "--verify-setup")
        args = ("--output", str(self.root / "out"), "--harness-settings", '{"model":"test"}')
        invoke("run", *args)
        invoke("run", *args, "--resume")
        self.assertEqual(len(seen), 3)
        self.assertTrue(all(not source.exists() for source in seen))
        self.assertEqual(len(self.task.context), 1)
        self.assertEqual(self.task.task_runtime_ref.config, {"env": {"KEEP": "yes"}})
        self.file.write_text(ssl.DER_cert_to_PEM_cert(roots[1]))
        with patch("sys.stderr", new=io.StringIO()) as error, self.assertRaises(SystemExit):
            invoke("run", *args, "--resume")
        self.assertIn("matching run settings", error.getvalue())
