import hashlib
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

import pyarrow as pa
import pyarrow.parquet as pq

from eval_anything.benchmarks.gdpval import GDPval
from eval_anything.benchmarks.gdpval.data import GOLD, TABLE, Dataset
from eval_anything.benchmarks.gdpval.preparation import ensure_images
from eval_anything.cli import main
from eval_anything.sources import checksum

MODULE = "eval_anything.benchmarks.gdpval."


class PreparationTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.bench = GDPval()
        self.cache = self.base / self.bench.name / GOLD[1]
        self.present = self.enterContext(patch(MODULE + "preparation.present", return_value=True))

    def dataset(self):
        root = self.base / "gdpval-assets" / GOLD[1]
        table = root / TABLE
        table.parent.mkdir(parents=True)
        pq.write_table(
            pa.Table.from_pylist(
                [
                    {"task_id": str(i), "reference_files": ["file.txt"], "prompt": "test"}
                    for i in range(220)
                ]
            ),
            table,
        )
        attachment = root / "file.txt"
        attachment.write_bytes(b"data")
        index = {
            "sha": GOLD[1],
            "siblings": [
                {
                    "rfilename": TABLE,
                    "size": table.stat().st_size,
                    "lfs": {"sha256": checksum(table)},
                },
                {
                    "rfilename": "file.txt",
                    "size": 4,
                    "blobId": hashlib.sha1(b"blob 4\0data").hexdigest(),
                },
            ],
        }
        (root / "index.json").write_text(json.dumps(index))
        self.cache.mkdir(parents=True)
        return attachment

    def test_missing_resources_are_read_only(self):
        self.present.return_value = False
        with patch(MODULE + "data.fetch", side_effect=AssertionError):
            names, errors = self.bench.inventory(self.cache)
        self.assertFalse(names)
        self.assertEqual(len(errors), 2)
        self.assertFalse(list(self.base.iterdir()))

    def test_cached_pool_and_raw_corruption(self):
        source = self.dataset()
        with patch(MODULE + "data.subprocess.run", side_effect=AssertionError):
            tasks = self.bench.generate(self.cache, None, only=["1", "2"])
            self.assertEqual(self.bench.inventory(self.cache, ["1", "2"]), (["1", "2"], []))
            with self.assertRaisesRegex(ValueError, "Unknown tasks"):
                self.bench.inventory(self.cache, ["fake"])
            archived = Path(tasks[0].context[0]["source"])
            source.write_bytes(b"same")
            archived.write_bytes(b"oops")
            _, errors = self.bench.inventory(self.cache, ["1", "2"])
            self.assertEqual(len(errors), 2)
            self.assertIn("Corrupt HF artifact", errors[0])
            self.assertIn("attachment mismatch", errors[1])
            with self.assertRaisesRegex(ValueError, "Damaged"):
                self.bench.generate(self.cache, None, only=["1"])

        def restore(command, **kwargs):
            Path(command[command.index("-o") + 1]).write_bytes(b"data")

        with patch(MODULE + "data.subprocess.run", side_effect=restore) as fetch:
            self.assertEqual(Dataset(self.base, GOLD).file("file.txt").read_bytes(), b"data")
            fetch.assert_called_once()

    def test_build_default_only(self):
        self.present.return_value = False
        with patch(MODULE + "preparation.build") as build:
            ensure_images(self.bench, "http://proxy")
            build.assert_called_once()
            self.assertEqual(build.call_args.args[0], self.bench.image)
            self.assertEqual(len(build.call_args.kwargs["files"]), 2)
            with self.assertRaisesRegex(ValueError, "custom"):
                ensure_images(GDPval(image="local:custom"), None)
            build.assert_called_once()

    def test_setup_is_model_free_and_service_check_runs_once(self):
        self.dataset()
        args = [
            "eval-anything",
            "prepare",
            GDPval.name,
            "--cache",
            str(self.base),
            "--task",
            "1",
            "--task",
            "2",
            "--verify-setup",
        ]
        runtime = Mock()
        with (
            patch("eval_anything.preflight.ew.Runtime.start", runtime),
            patch("eval_anything.preflight.ew.Runtime.close") as close,
            patch.object(GDPval, "runtime", side_effect=AssertionError),
            patch.object(GDPval, "check_dependencies") as dependencies,
            patch.object(GDPval, "check_services") as services,
            redirect_stdout(io.StringIO()),
            redirect_stderr(io.StringIO()),
        ):
            with patch.object(sys, "argv", args):
                main()
            self.assertEqual(dependencies.call_count, 2)
            self.assertEqual(close.call_count, 4)
            services.assert_not_called()
            with patch.object(sys, "argv", [*args, "--check-services", "http://model/v1"]):
                main()
            services.assert_called_once()
            self.assertEqual(close.call_count, 8)

    def test_service_probe_never_generates_or_searches(self):
        task = Mock()
        task.verifier.runtime.exec.return_value = (0, "", "")
        bench = GDPval(fetch_backend="serper", web_proxy="http://web")
        with patch("urllib3.ProxyManager") as proxy:
            http = proxy.return_value.__enter__.return_value
            http.request.return_value.status = 405
            bench.check_services(task, None, "http://model/v1", "http://proxy")
            proxy.assert_called_once_with("http://web")
            self.assertEqual(
                [call.args[0] for call in http.request.call_args_list], ["HEAD", "HEAD"]
            )
            http.request.return_value.status = 503
            with self.assertRaisesRegex(ValueError, "503"):
                bench.check_services(task, None, "http://model/v1", "http://proxy")
            with self.assertRaisesRegex(ValueError, "credentials"):
                bench.check_services(task, None, "http://user:password@model/v1", "http://proxy")
