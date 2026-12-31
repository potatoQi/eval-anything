import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from eval_anything.benchmarks import BENCHMARKS, TerminalBench
from eval_anything.benchmarks.base import Benchmark
from eval_anything.cli import main


class PreflightDiscoveryTests(unittest.TestCase):
    def test_registered_inventory_is_discovered_and_bound_without_preparation(self):
        calls = []

        class Example(Benchmark):
            name = "example"
            revision = "r1"

            def __init__(self, *, source):
                self.source = source

            def inventory(self, cache, only=None):
                calls.append((self.source, cache, only))
                return only, []

            def unexpected(self, *args, **kwargs):
                raise AssertionError("Read-only inventory must not start preparation or evaluation")

            catalog = prepare = runtime = run_protocol = unexpected

        with tempfile.TemporaryDirectory() as directory:
            cache = Path(directory) / "empty-cache"
            argv = [
                "eval-anything",
                "prepare",
                Example.name,
                "--check-only",
                "--cache",
                str(cache),
                "--benchmark-settings",
                '{"source":"local"}',
                "--task",
                "one",
                "--task",
                "two",
            ]
            output = io.StringIO()
            with (
                patch.dict(BENCHMARKS, {Example.name: Example}),
                patch.object(sys, "argv", argv),
                redirect_stdout(output),
            ):
                main()
            self.assertEqual(calls, [("local", cache.resolve() / "example/r1", ["one", "two"])])
            self.assertEqual(json.loads(output.getvalue())["tasks"], 2)
            self.assertFalse(cache.exists())

    def test_prepare_skips_sandbox_configuration_but_validates_explicit_settings(self):
        with (
            tempfile.TemporaryDirectory() as cache,
            patch.object(TerminalBench, "runtime") as runtime,
            patch.object(TerminalBench, "generate", return_value=[]) as generate,
            redirect_stdout(io.StringIO()),
            redirect_stderr(io.StringIO()),
        ):
            argv = ["eval-anything", "prepare", TerminalBench.name, "--cache", cache]
            with patch.object(sys, "argv", argv):
                main()
            with (
                patch.object(sys, "argv", [*argv, "--eval-settings", '{"agent_timeout":-1}']),
                self.assertRaises(SystemExit) as rejected,
            ):
                main()
            self.assertEqual(rejected.exception.code, 1)
            runtime.assert_not_called()
            generate.assert_called_once()

    def test_run_only_benchmark_stays_out_of_prepare(self):
        class RunOnly(Benchmark):
            name = "run-only"

        with patch.dict(BENCHMARKS, {RunOnly.name: RunOnly}):
            with (
                patch.object(sys, "argv", ["eval-anything", "run", "--help"]),
                redirect_stdout(io.StringIO()) as help_text,
                self.assertRaises(SystemExit) as help_exit,
            ):
                main()
            self.assertEqual(help_exit.exception.code, 0)
            self.assertIn(RunOnly.name, help_text.getvalue())
            with (
                patch.object(sys, "argv", ["eval-anything", "prepare", RunOnly.name]),
                redirect_stderr(io.StringIO()) as error,
                self.assertRaises(SystemExit) as rejected,
            ):
                main()
            self.assertEqual(rejected.exception.code, 2)
            self.assertIn("invalid choice", error.getvalue())
