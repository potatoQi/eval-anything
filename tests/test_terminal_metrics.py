import json
import tempfile
import threading
import unittest
from pathlib import Path

from envweaver.evaluation import runner
from envweaver.evaluation.failure import StageTimeout

from eval_anything.benchmarks.terminal.metrics import record_stages


class StageMetricsTests(unittest.TestCase):
    def test_real_sdk_slots_wait_timeout_and_release(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "stage-metrics.json"
            native = runner._Concurrency
            cancelled = threading.Event()
            release = threading.Event()
            with record_stages(path):
                scheduler = runner._Concurrency({"setup": 2, "agent": 1, "verify": 1})
                self.assertEqual(scheduler.workers, 4)
                workers = [
                    scheduler.start("setup", lambda: release.wait(5), cancelled) for _ in range(2)
                ]
                agent = scheduler.start("agent", lambda: release.wait(5), cancelled)
                with self.assertRaises(StageTimeout):
                    agent.wait(0.01)
                # A caller timeout must not free or stop counting the worker's slot.
                cancelled.set()
                with self.assertRaises(InterruptedError):
                    scheduler.start("agent", lambda: None, cancelled)
                release.set()
                for worker in [*workers, agent]:
                    self.assertTrue(worker.wait(2))
                cancelled.clear()
                with self.assertRaisesRegex(ValueError, "grader error"):
                    scheduler.start("verify", lambda: int("grader error"), cancelled).wait(2)
            self.assertIs(native, runner._Concurrency)
            data = json.loads(path.read_text())
            stages = data["stages"]
            self.assertEqual([stages[s]["peak"] for s in ("setup", "agent", "verify")], [2, 1, 1])
            self.assertEqual(stages["agent"]["started"], 1)
            self.assertGreaterEqual(stages["agent"]["wait_seconds"], 0.04)
            self.assertGreaterEqual(stages["agent"]["execution_seconds"], 0.05)
            for stage in stages.values():
                self.assertEqual(stage["active"], 0)
                self.assertLessEqual(stage["mean_concurrency"], stage["peak"])
            self.assertNotIn("grader error", path.read_text())

    def test_resume_keeps_previous_measurements_and_restores_on_error(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "stage-metrics.json"
            path.write_text("previous")
            native = runner._Concurrency
            with self.assertRaisesRegex(RuntimeError, "abort"), record_stages(path):
                runner._Concurrency(2)
                raise RuntimeError("abort")
            self.assertIs(native, runner._Concurrency)
            self.assertEqual(
                [p.read_text() for p in path.parent.glob("stage-metrics-*.json")], ["previous"]
            )
            self.assertEqual(json.loads(path.read_text())["stages"]["verify"]["started"], 0)
