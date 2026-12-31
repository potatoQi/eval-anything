import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import urllib3

from eval_anything.benchmarks.gdpval.judge import PANEL, JudgeError, judge
from eval_anything.benchmarks.gdpval.materials import CapacityError, rendered
from eval_anything.benchmarks.gdpval.preparation import IMAGE
from eval_anything.benchmarks.gdpval.score import score


def reply(status=200, winner="A"):
    decision = json.dumps({"winner": winner, "reason": "evidence"})
    body = {
        "choices": [{"finish_reason": "stop", "message": {"content": decision}}],
        "usage": {"prompt_tokens": 9, "completion_tokens": 3, "total_tokens": 12},
        "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": decision}]}}],
        "usageMetadata": {"promptTokenCount": 9, "candidatesTokenCount": 3, "totalTokenCount": 12},
    }
    return SimpleNamespace(status=status, headers={}, data=json.dumps(body).encode())


def judges(**limits):
    return {
        k: {"base_url": "http://localhost/v1", "api_key": "private-fixture", "limits": limits}
        for k in PANEL
    }


class Transport(unittest.TestCase):
    def test_judge_defaults_and_independent_overrides(self):
        for slot, model, effort in (
            ("gpt", "gpt-5.6-sol", "medium"),
            ("claude", "claude-opus-5", "high"),
            ("gemini", "gemini-3.8-flash", "high"),
        ):
            for overrides in (
                {},
                {"model": "provider/Custom-2.1"},
                {"reasoning_effort": "low"},
                {"reasoning_effort": None},
            ):
                config = judges()
                config[slot].update(overrides)
                expected_model = overrides.get("model", model)
                expected_effort = overrides.get("reasoning_effort", effort)
                with (
                    self.subTest(slot=slot, overrides=overrides),
                    patch("urllib3.request", return_value=reply()) as post,
                ):
                    judge(config, slot, [], [])
                    post.assert_called_once()
                    url = post.call_args.args[1]
                    body = json.loads(post.call_args.kwargs["body"])
                    if slot == "gemini":
                        route = expected_model.replace("/", "%2F")
                        self.assertEqual(url, f"http://localhost/v1/models/{route}:generateContent")
                        generation = {"responseMimeType": "application/json"}
                        if expected_effort is not None:
                            generation["thinkingConfig"] = {
                                "thinkingLevel": expected_effort.upper()
                            }
                        self.assertEqual(body["generationConfig"], generation)
                    else:
                        self.assertEqual(url, "http://localhost/v1/chat/completions")
                        self.assertEqual(body["model"], expected_model)
                        if expected_effort is None:
                            self.assertNotIn("reasoning_effort", body)
                        else:
                            self.assertEqual(body["reasoning_effort"], expected_effort)

    def test_retry_after_and_network_then_valid(self):
        limited = reply(429)
        limited.headers["Retry-After"] = "4"
        events = []
        with (
            patch("time.sleep") as sleep,
            patch(
                "urllib3.request",
                side_effect=[limited, urllib3.exceptions.ProtocolError("x"), reply()],
            ),
        ):
            self.assertEqual(judge(judges(), "gemini", [], events)["winner"], "A")
        self.assertEqual([e.get("error") for e in events], ["transient_http", "network", None])
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [4, 2])
        self.assertEqual(events[-1]["total_tokens"], 12)

    def test_invalid_verdict_and_http_exhaustion(self):
        for bad, expected in [(reply(503), 3), (reply(winner="C"), 3), (reply(403), 1)]:
            with (
                self.subTest(status=bad.status),
                patch("time.sleep"),
                patch("urllib3.request", return_value=bad) as post,
            ):
                with self.assertRaises(JudgeError):
                    judge(judges(), "gpt", [], [])
                self.assertEqual(post.call_count, expected)

    def test_request_cap_includes_envelope(self):
        with patch("urllib3.request") as post, self.assertRaises(CapacityError):
            judge(judges(max_request_bytes=10), "gpt", [], [])
        post.assert_not_called()


class Match(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.args = SimpleNamespace(
            judges=judges(),
            left=str(self.root / "left"),
            right=str(self.root / "right"),
            concurrency=1,
            output=self.root / "out",
            task=None,
            seed=0,
            cache=self.root,
            setup_proxy=None,
            renderer_image="fixture",
            resume=False,
        )
        self.rows = {}
        self.files = {}
        for side in ("left", "right"):
            folder = self.root / side
            folder.mkdir()
            (folder / "sample.pdf").write_text(side)
            self.files[side] = {}
        self.add_task("one")
        ref = self.root / "ref.pdf"
        ref.write_text("original")
        self.enterContext(
            patch(
                "eval_anything.benchmarks.gdpval.score.Dataset",
                return_value=SimpleNamespace(rows=self.rows, reference=lambda _: ref),
            )
        )
        self.enterContext(patch("subprocess.check_output", return_value="image-id"))
        self.enterContext(redirect_stdout(io.StringIO()))
        self.render = self.enterContext(
            patch("eval_anything.benchmarks.gdpval.materials.rendered", side_effect=self.pages)
        )
        self.post = self.enterContext(patch("urllib3.request", return_value=reply()))
        self.enterContext(patch("time.sleep"))

    @staticmethod
    def pages(name, path, cache, image, edge):
        yield {"text": "full text " + path.read_text()}
        yield {
            "mime": "image/jpeg",
            "width": edge,
            "height": edge,
            "data": "YQ==",
            "resized": False,
        }

    def add_task(self, key, left="submitted", right="submitted"):
        self.rows[key] = {
            "prompt": "do work",
            "reference_files": ["ref.pdf"],
            "sector": "S",
            "occupation": "O",
        }
        for side, status in [("left", left), ("right", right)]:
            self.files[side][key] = {
                "status": status,
                "text": "submitted",
                "files": {"sample.pdf": "sample.pdf"} if status == "submitted" else {},
            }
            (self.root / side / "submissions.json").write_text(json.dumps(self.files[side]))

    def read(self, name="summary"):
        return json.loads((self.args.output / (name + ".json")).read_text())

    def test_whole_match_fits_without_omitting_evidence(self):
        self.args.judges = judges(max_input_tokens=6000)
        score(self.args)
        vote = self.read("votes/one")
        renders = vote["attempts"][0]["renders"]
        self.assertEqual([r["edge"] for r in renders], [2048, 1536, 1024])
        self.assertEqual([f["pages"] for f in renders[-1]["files"]], [1, 1, 1])
        self.assertEqual(vote["outcome"], vote["a_source"])
        self.post.assert_called_once()
        body = self.post.call_args.kwargs["body"].decode()
        for text in (
            "[Task Description]",
            "[End Reference Files]",
            "[Submission A]",
            "[End Submission B]",
            "full text left",
            "full text right",
            "full text original",
        ):
            self.assertIn(text, body)
        self.assertNotIn(str(self.root), body)
        self.assertNotIn("private-fixture", json.dumps(self.read("match")))

    def test_server_size_rejection_retries_smaller_only(self):
        self.post.side_effect = [reply(413), reply(winner="B")]
        score(self.args)
        vote = self.read("votes/one")
        self.assertNotEqual(vote["outcome"], vote["a_source"])
        self.assertEqual([r["edge"] for r in vote["attempts"][0]["renders"]], [2048, 1536])
        self.assertEqual(self.read()["judge_calls"]["count"], 2)

    def test_no_partial_vote_on_overflow(self):
        self.args.judges = judges(max_images=2)
        with self.assertRaisesRegex(ValueError, "comparisons failed"):
            score(self.args)
        self.post.assert_not_called()
        summary = self.read()
        self.assertEqual(summary["error_kinds"], {"capacity": 1})
        self.assertIsNone(summary["left_preference_ci95"])
        self.assertIsNone(summary["left_preference"])
        self.assertEqual(summary["coverage"], 0)
        self.assertEqual(len(self.read("votes/one")["attempts"][0]["renders"]), 1)

    def test_broken_file_is_a_render_error(self):
        self.render.side_effect = ValueError("corrupt doc")
        with self.assertRaisesRegex(ValueError, "comparisons failed"):
            score(self.args)
        self.post.assert_not_called()
        self.assertEqual(self.read()["error_kinds"], {"render": 1})
        self.assertFalse(
            self.read("votes/one")["attempts"][0]["renders"][0]["files"][0]["complete"]
        )

    def test_resume_keeps_success_and_counts_prior_requests(self):
        self.add_task("two")
        self.add_task("three", right="empty")
        self.post.side_effect = [reply(winner="tie"), reply(401), reply(winner="tie")]
        with self.assertRaisesRegex(ValueError, "comparisons failed"):
            score(self.args)
        before = self.read("votes/one")
        self.assertEqual(self.read()["error_kinds"], {"auth": 1})
        self.assertEqual(self.read()["coverage"], 2 / 3)
        self.args.resume = True
        score(self.args)
        self.assertEqual(before, self.read("votes/one"))
        self.assertEqual(len(self.read("votes/two")["attempts"]), 2)
        self.assertEqual(self.post.call_count, 3)
        result = self.read()
        self.assertEqual(result["left_preference"], 2 / 3)
        self.assertEqual(result["by_sector"]["S"]["ties"], 2)
        self.assertEqual(result["by_occupation"]["O"]["left_wins"], 1)
        self.assertEqual(len(result["by_judge"]), 2)
        self.assertEqual(result["positions"]["tie"], 2)
        self.assertEqual(result["judge_calls"]["total_tokens"], 24)
        self.assertEqual(result["judge_calls"]["count"], 3)
        self.args.judges = judges(max_images=9)
        with self.assertRaisesRegex(ValueError, "settings changed"):
            score(self.args)

    def test_custom_judges_match_requests_votes_and_summary(self):
        self.add_task("two")
        self.add_task("three")
        panel = {
            "gpt": ["provider/gpt", "low"],
            "claude": ["provider/claude", None],
            "gemini": ["provider/vision", "medium"],
        }
        for slot, (model, effort) in panel.items():
            self.args.judges[slot].update(model=model, reasoning_effort=effort)
        self.args.judges["gpt"]["model"] = "${TEST_JUDGE_MODEL}"
        with patch.dict(os.environ, TEST_JUDGE_MODEL="provider/gpt"):
            score(self.args)

        match = self.read("match")
        self.assertEqual({k: v[:2] for k, v in match["judges"].items()}, panel)
        self.assertCountEqual(
            [self.read("votes/" + task)["judge"] for task in self.rows], panel.values()
        )
        self.assertEqual(set(self.read()["by_judge"]), {model for model, _ in panel.values()})
        self.assertEqual(self.post.call_count, 3)
        for call in self.post.call_args_list:
            body = json.loads(call.kwargs["body"])
            if "model" in body:
                if body["model"] == "provider/claude":
                    self.assertNotIn("reasoning_effort", body)
                else:
                    self.assertEqual((body["model"], body["reasoning_effort"]), tuple(panel["gpt"]))
            else:
                self.assertIn("provider%2Fvision:generateContent", call.args[1])
                thinking = body["generationConfig"]["thinkingConfig"]
                self.assertEqual(thinking["thinkingLevel"], "MEDIUM")
        for path in self.args.output.rglob("*.json"):
            self.assertNotIn("private-fixture", path.read_text())

    def test_media_records_the_configured_gemini_judge(self):
        self.rows["one"]["reference_files"] = ["sample.wav"]
        self.args.judges["gemini"].update(model="route/media", reasoning_effort=None)
        with patch(
            "eval_anything.benchmarks.gdpval.judge.media_part",
            return_value={"fileData": {"fileUri": "mock://audio"}},
        ) as upload:
            score(self.args)
        upload.assert_called_once()
        self.assertIn("route%2Fmedia:generateContent", self.post.call_args.args[1])
        body = json.loads(self.post.call_args.kwargs["body"])
        self.assertNotIn("thinkingConfig", body["generationConfig"])
        self.assertEqual(self.read("votes/one")["judge"], ["route/media", None])
        self.assertEqual(self.read()["by_judge"]["route/media"]["compared"], 1)

    def test_resume_uses_effective_judge_settings_without_credentials(self):
        score(self.args)
        self.args.resume = True
        self.args.judges["gpt"].update(
            model="gpt-5.6-sol", reasoning_effort="medium", api_key="rotated-key"
        )
        score(self.args)
        for change in (
            {"model": "provider/new"},
            {"reasoning_effort": "high"},
            {"reasoning_effort": None},
        ):
            with (
                self.subTest(change=change),
                patch.dict(self.args.judges["gpt"], change),
                self.assertRaisesRegex(ValueError, "settings changed"),
            ):
                score(self.args)
        self.post.assert_called_once()
        self.assertNotIn("rotated-key", json.dumps(self.read("match")))

    def test_invalid_judge_settings_rejected_before_any_work(self):
        for field, values in (
            ("model", [None, "", "  ", True, 42, []]),
            ("reasoning_effort", ["", "  ", False, 1, {}]),
            ("unknown", ["value"]),
        ):
            for value in values:
                self.args.judges = judges()
                self.args.judges["claude"][field] = value
                with (
                    self.subTest(field=field, value=value),
                    self.assertRaisesRegex(ValueError, "claude"),
                ):
                    score(self.args)
        self.post.assert_not_called()
        self.assertFalse(self.args.output.exists())

    def test_invalid_limits_rejected_before_any_work(self):
        for limits in ({"unknown": 1}, {"max_images": True}, {"max_input_tokens": 0}):
            self.args.judges = judges(**limits)
            with self.assertRaisesRegex(ValueError, "limits"):
                score(self.args)
        self.assertFalse(self.args.output.exists())


class DockerRenderer(unittest.TestCase):
    def test_office_with_unprivileged_workdir_and_cache(self):
        if (
            not shutil.which("docker")
            or subprocess.run(
                ["docker", "image", "inspect", IMAGE], capture_output=True, check=False
            ).returncode
        ):
            self.skipTest("local GDPval image required")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sample.rtf"
            path.write_bytes(rb"{\rtf1\ansi Example report\page Page two}")
            parts = list(rendered(path.name, path, path.parent, IMAGE, 1536))
            self.assertIn("Example report", parts[0]["text"])
            self.assertIn("Page two", parts[0]["text"])
            self.assertEqual([max(p["width"], p["height"]) for p in parts[1:]], [1536, 1536])
            with patch("subprocess.run") as docker:
                self.assertEqual(parts, list(rendered(path.name, path, path.parent, IMAGE, 1536)))
                docker.assert_not_called()
