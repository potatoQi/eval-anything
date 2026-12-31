import json
import os
import subprocess
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

import urllib3
from envweaver import EvalConfig
from envweaver.evaluation.store import configuration

from eval_anything.benchmarks.gdpval import ASSETS, GDPval
from eval_anything.benchmarks.gdpval.agent import StirrupAgent
from eval_anything.benchmarks.gdpval.web.keys import KeyPool, parse_keys
from eval_anything.benchmarks.gdpval.web.retry import forward, retry_delay
from eval_anything.benchmarks.gdpval.web.serper import page_url
from eval_anything.runner import run


def reply(code=200, data=None, **headers):
    return SimpleNamespace(
        status=code,
        headers=headers,
        data=json.dumps(data if data is not None else {"web": {"results": []}}).encode(),
    )


class WebTests(unittest.TestCase):
    def setUp(self):
        self.out = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.client = self.enterContext(
            patch("eval_anything.benchmarks.gdpval.web.gateway.urllib3.PoolManager")
        ).return_value
        self.config = {"task_runtime_config": {"network": "host"}}

    @contextmanager
    def gateway(self, bench, *, bridge=False):
        agent = {"model": "openai/test", "context_window_tokens": 262144}
        with bench.runtime(
            output=self.out, proxy=None, config={} if bridge else self.config, agent=agent
        ):
            env = agent["env"]
            self.assertNotIn("SERPER_API_KEY", env)
            self.assertNotIn("BRAVE_API_KEY", env)
            self.env = env
            yield StirrupAgent(**agent)

    def send(self, value, action="search", token=None):
        payload = json.dumps({"value": value, "session": "a" * 32}).encode()
        req = Request(
            self.env["GDPVAL_WEB_URL"] + "/" + action,
            data=payload,
            headers={"Authorization": "Bearer " + (token or self.env["GDPVAL_WEB_TOKEN"])},
        )
        with build_opener(ProxyHandler({})).open(req, timeout=6) as response:
            return json.load(response)

    def test_settings_and_url_validation(self):
        self.assertEqual(parse_keys(" aa, bb\ncc,aa", "keys"), ["aa", "bb", "cc"])
        for invalid in ([], [1], [""], ["a,b"], [None], " ", "a,"):
            with self.assertRaises(ValueError):
                GDPval(brave_api_key=invalid)
        for setting in (
            {"fetch_backend": "brave"},
            {"search_backend": None},
            {"prepare_workers": True},
        ):
            with self.assertRaises(ValueError):
                GDPval(**setting)
        with (
            patch.dict(os.environ, {}, clear=True),
            self.assertRaisesRegex(ValueError, "SERPER_API_KEY"),
            self.gateway(GDPval(search_backend="serper")),
        ):
            pass
        for bad in [
            "file:///tmp",
            "http://127.0.0.1",
            "http://[::1]",
            "https://example.org:888",
            "https://a.local",
            "https://u@example.com",
            "http://2130706433",
        ]:
            with self.assertRaises(ValueError):
                page_url(bad)
        self.assertEqual(page_url("https://example.org/a?a=b#c"), "https://example.org/a?a=b")

    def test_concurrent_quota_switch_resume_and_telemetry(self):
        bench = GDPval(brave_api_key=["first-key", "second-key", "third-key"])
        barrier = threading.Barrier(2, timeout=5)
        calls = []

        def upstream(method, url, *, headers, **kwargs):
            key = headers["X-Subscription-Token"]
            calls.append(key)
            if key == "first-key":
                barrier.wait()
                return reply(429, {"error": {"code": "QUOTA_LIMITED"}})
            if "deny" in url:
                return reply(403, {"message": "third-key"})
            if "exhaust" in url:
                return reply(402)
            return reply()

        self.client.request.side_effect = upstream
        with self.gateway(bench) as agent:
            original = configuration(agent, EvalConfig())
            token = self.env["GDPVAL_WEB_TOKEN"]
            with self.assertRaises(HTTPError) as denied:
                self.send("private-query", token="wrong")
            self.assertEqual(denied.exception.code, 403)
            self.assertFalse(calls)
            with ThreadPoolExecutor(2) as workers:
                self.assertEqual(
                    list(workers.map(self.send, ["private-query", "second"])), [[], []]
                )
            self.assertCountEqual(calls, ["first-key", "first-key", "second-key", "second-key"])
        with (self.out / "web_requests.jsonl").open("a") as log:
            log.write('{"partial":')
        with self.gateway(bench) as agent:
            self.assertNotEqual(token, self.env["GDPVAL_WEB_TOKEN"])
            self.assertEqual(configuration(agent.new(), EvalConfig()), original)
            calls.clear()
            self.assertEqual(self.send("resume"), [])
            with self.assertRaises(HTTPError) as rejected:
                self.send("deny")
            self.assertEqual(rejected.exception.code, 403)
            self.assertNotIn(b"third-key", rejected.exception.read())
            for _ in range(2):
                with self.assertRaises(HTTPError) as exhausted:
                    self.send("exhaust")
                self.assertEqual(exhausted.exception.code, 402)
            self.assertEqual(calls, ["second-key"] * 3 + ["third-key"])
        report = json.loads((self.out / "web_metrics.json").read_text())["search"]
        self.assertEqual(
            (report["requests"], report["success"], report["failed"], report["key_rotations"]),
            (6, 3, 3, 2),
        )
        self.assertEqual((self.out / ".brave-index").read_text(), "3")
        for p in self.out.iterdir():
            self.assertNotRegex(
                p.read_text(), r"first-key|second-key|third-key|private-query|partial"
            )

    def test_serper_file_quota_auth_and_resume(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = home / "keys.txt"
        path.write_bytes(
            b"\xef\xbb\xbf# comment\r\n  used-key  \r\n\r\ninvalid-key\r\nused-key\r\npartial-key\r\nfresh-key"
        )
        self.enterContext(patch.dict(os.environ, HOME=str(home), SERPER_API_KEY="ignored-key"))
        bench = GDPval(
            search_backend="serper", fetch_backend="serper", serper_api_key_file="~/keys.txt"
        )
        self.client.request.side_effect = [
            reply(403, {"message": "Not enough credits."}),
            reply(401),
            reply(200, {"organic": []}),
            reply(200, {"text": "page"}),
            reply(429, {"message": "Insufficient credits"}),
            reply(200, {"organic": []}),
            reply(402),
        ]
        with self.gateway(bench) as agent:
            self.assertNotIn("keys.txt", json.dumps(agent.config))
            self.assertFalse(self.client.request.called)
            self.assertEqual(self.send("test"), [])
            self.assertEqual(self.send("https://example.org", "fetch"), "page")
        with self.gateway(bench):
            self.assertEqual(self.send("test"), [])
            for _ in range(2):
                with self.assertRaises(HTTPError) as error:
                    self.send("test")
                self.assertEqual(error.exception.code, 402)
        self.assertEqual(
            [call.kwargs["headers"]["X-API-KEY"] for call in self.client.request.call_args_list],
            [
                "used-key",
                "invalid-key",
                "partial-key",
                "partial-key",
                "partial-key",
                "fresh-key",
                "fresh-key",
            ],
        )
        for file in self.out.iterdir():
            self.assertNotRegex(file.read_text(), r"(used|invalid|partial|fresh|ignored)-key")

    def test_key_file_errors_do_not_leak_or_fall_back(self):
        path = self.out / "keys"
        with self.assertRaisesRegex(ValueError, "either"):
            GDPval(serper_api_key="secret", serper_api_key_file=str(path))
        with self.assertRaisesRegex(ValueError, "nonempty path"):
            GDPval(serper_api_key_file="")
        bench = GDPval(search_backend="serper", serper_api_key_file=str(path))
        with patch.dict(os.environ, SERPER_API_KEY="fallback"):
            for data in (None, b" \n# comment\n", b"secret one", b"secret,another", b"\xffsecret"):
                if data is not None:
                    path.write_bytes(data)
                with (
                    self.assertRaisesRegex(ValueError, "serper_api_key_file") as err,
                    self.gateway(bench),
                ):
                    pass
                self.assertNotIn("secret", str(err.exception))
        self.client.request.assert_not_called()

    def test_serper_shared_pool_and_content(self):
        bench = GDPval(search_backend="serper", fetch_backend="serper", serper_api_key="one,two")
        upstream = self.client.request
        upstream.side_effect = [
            reply(403, {"message": "Not enough credits."}),
            reply(
                200,
                {
                    "organic": [{"title": "test", "snippet": "text", "link": "https://example.com"}]
                    * 8
                },
            ),
            reply(200, {"markdown": "page", "text": "fallback"}),
            reply(200, {"text": "fallback"}),
            reply(200, {"html": "no text"}),
        ]
        with self.gateway(bench):
            rows = self.send("question")
            self.assertEqual(
                rows, [{"title": "test", "url": "https://example.com", "description": "text"}] * 5
            )
            self.assertEqual(self.send("https://example.com#private", "fetch"), "page")
            self.assertEqual(self.send("https://example.com", "fetch"), "fallback")
            with self.assertRaises(HTTPError) as bad:
                self.send("https://example.com", "fetch")
            self.assertEqual(bad.exception.code, 422)
            with self.assertRaises(HTTPError):
                self.send("http://localhost", "fetch")
        self.assertEqual(
            [call.kwargs["headers"]["X-API-KEY"] for call in upstream.call_args_list],
            ["one"] + ["two"] * 4,
        )
        self.assertEqual(
            upstream.call_args.kwargs["json"],
            {"url": "https://example.com", "includeMarkdown": True},
        )
        self.assertEqual(
            upstream.call_args_list[0].kwargs["json"], {"q": "question", "autocorrect": False}
        )

        events = list(map(json.loads, (self.out / "web_requests.jsonl").read_text().splitlines()))
        self.assertNotIn("upstream_failures", events[1])
        self.assertEqual(events[-2]["upstream_failures"], [{"status": 200, "reason": "unreadable"}])
        self.assertNotIn("upstream_failures", events[-1])

    def test_auth_rotation_and_separate_providers(self):
        bench = GDPval(fetch_backend="serper", brave_api_key="one,two", serper_api_key="three")
        self.client.request.side_effect = [reply(401), reply(), reply(200, {"text": "OK"})]
        with self.gateway(bench):
            self.send("q")
            self.assertEqual(self.send("https://example.org", "fetch"), "OK")
        self.assertEqual((self.out / ".brave-index").read_text(), "1")
        self.assertFalse((self.out / ".serper-index").exists())

    def test_backoff_is_bounded_and_does_not_rotate(self):
        pool = KeyPool(self.out, "brave", ["one", "two"])
        self.client.request.side_effect = [
            urllib3.exceptions.TimeoutError(),
            reply(429, **{"Retry-After": "3"}),
            reply(503),
            reply(429, **{"Retry-After": "420"}),
        ]
        event = {"attempts": 0, "retries": 0, "key_rotations": 0}
        with patch("eval_anything.benchmarks.gdpval.web.retry.time.sleep") as sleep:
            self.assertEqual(forward(self.client, pool, "search", "q", event)[0], 503)
            self.assertEqual([i.args[0] for i in sleep.call_args_list], [1, 3])
            self.assertEqual(
                event,
                {
                    "attempts": 3,
                    "retries": 2,
                    "key_rotations": 0,
                    "upstream_failures": [
                        {"status": None, "reason": "timeout"},
                        {"status": 429, "reason": "rate_limit"},
                        {"status": 503, "reason": "unclassified"},
                    ],
                },
            )
            self.assertEqual(forward(self.client, pool, "search", "q", event)[0], 429)
            self.assertEqual(sleep.call_count, 2)
        self.assertEqual(retry_delay("Thu, 01 Jan 1970 00:00:00 GMT", 0), 0)
        self.assertEqual(pool.current(), (0, "one"))

    def test_fetch_diagnostics_stay_on_host_and_survive_resume(self):
        bench = GDPval(
            search_backend="serper", fetch_backend="serper", serper_api_key="first-key,last-key"
        )
        url = "https://private.example.org/captcha?token=secret-query"
        self.client.request.side_effect = [
            reply(403, {"message": "Not enough credits. first-key"}),
            urllib3.exceptions.ReadTimeoutError(None, url, "secret-proxy"),
            reply(500, {"error": {"code": "ENOTFOUND", "message": url}}),
            reply(200, {"markdown": "secret-content"}),
            reply(404, {"message": f"Page not found: {url} last-key"}),
            reply(400, {"error": {"code": "secret-code", "message": "secret-message " + url}}),
            SimpleNamespace(status=502, data=b"<html>secret-html</html>", headers={}),
            reply(500, {"message": "CAPTCHA required for " + url}),
            reply(500, {"error": {"message": "Request timed out: " + url}}),
        ]
        with self.gateway(bench), patch("eval_anything.benchmarks.gdpval.web.retry.time.sleep"):
            self.assertEqual(self.send(url, "fetch"), "secret-content")
            for status, body in ((404, "rejected"), (400, "rejected"), (500, "transient")):
                with self.assertRaises(HTTPError) as failed:
                    self.send(url, "fetch")
                self.assertEqual(failed.exception.code, status)
                self.assertEqual(json.load(failed.exception), body)

        journal = self.out / "web_requests.jsonl"
        success, missing, unknown, failed = map(json.loads, journal.read_text().splitlines())
        self.assertEqual(success["status"], 200)
        self.assertNotIn("error", success)
        self.assertEqual(
            success["upstream_failures"],
            [
                {"status": 403, "reason": "quota"},
                {"status": None, "reason": "read_timeout"},
                {"status": 500, "reason": "dns"},
            ],
        )
        self.assertEqual(missing["upstream_failures"], [{"status": 404, "reason": "not_found"}])
        self.assertEqual(unknown["upstream_failures"], [{"status": 400, "reason": "unclassified"}])
        self.assertEqual(
            failed["upstream_failures"],
            [
                {"status": 502, "reason": "invalid_response"},
                {"status": 500, "reason": "captcha"},
                {"status": 500, "reason": "timeout"},
            ],
        )
        # A row recorded before diagnostics were added must not invent failure details.
        del missing["upstream_failures"]
        with journal.open("a") as log:
            log.write(json.dumps(missing) + "\n")
        with self.gateway(bench):
            summary = json.loads((self.out / "web_metrics.json").read_text())["fetch"]
            self.assertEqual((summary["success"], summary["failed"]), (1, 4))
            self.assertEqual(summary["errors"], {"rejected": 3, "transient": 1})
            self.assertEqual(sum(summary["upstream_failures"].values()), 8)
            self.assertEqual(summary["upstream_failures"]["not_found"], 1)
        for path in self.out.iterdir():
            self.assertNotRegex(path.read_text(), r"private|secret|first-key|last-key|ENOTFOUND")

    def test_separate_host_and_container_proxy(self):
        agent = {
            "model": "openai/test",
            "context_window_tokens": 262144,
            "client_kwargs": {"api_base": "http://model/v1"},
        }
        with self.assertRaises(ValueError):
            GDPval(web_proxy="http://secret@proxy")
        with patch("urllib3.ProxyManager") as proxy:
            bench = GDPval(web_proxy="http://host-proxy", brave_api_key="fake")
            with bench.runtime(
                output=self.out, proxy="http://bridge-proxy", config=self.config, agent=agent
            ):
                proxy.assert_called_once_with("http://host-proxy")
                self.assertEqual(agent["env"]["HTTPS_PROXY"], "http://bridge-proxy")
                self.assertIn("model", agent["env"]["NO_PROXY"].split(","))
        self.assertEqual(GDPval().gateway_proxy("proxy"), "proxy")
        self.assertFalse(GDPval(web_proxy="").gateway_proxy("proxy"))

    def test_run_signatures_and_key_changes(self):
        args = SimpleNamespace(
            benchmark=GDPval.name,
            benchmark_settings={},
            harness=None,
            output=self.out,
            cache=self.out / "cache",
            concurrency=1,
            resume=False,
            eval_settings=self.config,
            harness_settings={"model": "openai/test", "context_window_tokens": 262144},
            runtime_proxy=None,
            setup_proxy=None,
        )
        with (
            patch.dict(os.environ, {"BRAVE_API_KEY": "private-key"}),
            patch.object(GDPval, "generate", return_value=[]),
            patch("eval_anything.runner.evaluate") as evaluate,
        ):
            run(args)
            args.resume = True
            run(args)
            record = json.loads((self.out / "run.json").read_text())
            self.assertEqual(
                (record["search_backend"], record["fetch_backend"]), ("brave", "stirrup")
            )
            self.assertNotIn("private-key", json.dumps(record))
            os.environ["BRAVE_API_KEY"] = "different"
            with self.assertRaisesRegex(ValueError, "matching run"):
                run(args)
            self.assertEqual(evaluate.call_count, 2)

            path = self.out / "keys.txt"
            path.write_text("alpha-key\nbeta-key\n")
            args.benchmark_settings = {"search_backend": "serper", "serper_api_key_file": str(path)}
            args.output = self.out / "file-run"
            args.resume = False
            run(args)
            args.resume = True
            path.write_text("# ignored\nalpha-key\nalpha-key\nbeta-key\n")
            run(args)
            path.write_text("beta-key\nalpha-key\n")
            with self.assertRaisesRegex(ValueError, "matching run"):
                run(args)
            self.assertEqual(evaluate.call_count, 4)
            self.assertNotRegex(
                (args.output / "run.json").read_text(), r"alpha-key|beta-key|keys.txt"
            )

    @unittest.skipUnless(os.getenv("GDPVAL_TEST_IMAGE"), "requires GDPval Docker image")
    def test_web_agent_submits_via_sdk_entry_point(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        import envweaver as ew

        calls = []
        sessions = []

        class Model(BaseHTTPRequestHandler):
            def do_POST(self):
                calls.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                sessions.append(self.headers.get("X-Session-Id"))
                name, args = (
                    ("code_exec", {"cmd": "printf delivered > answer.txt"})
                    if len(calls) == 1
                    else ("finish", {"reason": "Done", "paths": ["answer.txt"]})
                )
                tool = {
                    "id": name,
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args)},
                }
                body = json.dumps({
                    "id": "chat-" + name,
                    "model": "mock",
                    "created": 1,
                    "object": "chat.completion",
                    "choices": [{
                        "index": 0,
                        "message": {"role": "assistant", "content": None, "tool_calls": [tool]},
                        "finish_reason": "tool_calls",
                    }],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
                }).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        ref = ew.RuntimeRef(
            "docker", os.environ["GDPVAL_TEST_IMAGE"],
            {"command": ["sleep", "infinity"], "network": "host"},
        )
        task = ew.Task(
            name="receipt", task_ref="gdpval/receipt", metadata={}, cwd="/home/user",
            task_runtime_ref=ref, verifier_runtime_ref=ref, context=[],
            goal=[{"type": "text", "text": "Submit answer.txt."}],
            verifier=ew.Verifier(
                entry=ASSETS / "receipt/run.py", runtime=ew.Runtime(),
                timeout=30, requires_task_instance=False,
            ),
        )
        with ThreadingHTTPServer(("127.0.0.1", 0), Model) as server:
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                agent = StirrupAgent(
                    model="openai/mock", context_window_tokens=8192, max_tokens=512,
                    submission_dir="/home/user", max_turns=3, web=True,
                    env={"OPENAI_API_KEY": "mock-key", "GDPVAL_SEARCH_BACKEND": "serper"},
                    client_kwargs={"api_base": f"http://127.0.0.1:{server.server_port}/v1"},
                )
                (result,) = ew.eval(
                    tasks=task, agent=agent, output_dir=self.out / "eval",
                    config=EvalConfig(agent_timeout=90, max_retries=0),
                )
            finally:
                server.shutdown()
                thread.join()
        self.assertEqual(result["agent_stop_reason"], "completed", result["errors"])
        self.assertTrue(result["score_valid"])
        metadata = result["agent_result"]["metadata"]
        self.assertEqual(sessions, [metadata["model_session_id"]] * 2)
        tools = {t["function"]["name"]: t["function"] for t in calls[0]["tools"]}
        self.assertIn("Serper", tools["web_search"]["description"])
        path = self.out / "eval/000001/agent" / metadata["submitted_files"]["answer.txt"]
        self.assertEqual(path.read_text(), "delivered")

    def test_real_container_tools_with_mock_providers(self):
        try:
            subprocess.run(
                ["docker", "image", "inspect", GDPval().image], check=True, capture_output=True
            )
        except (OSError, subprocess.CalledProcessError):
            self.skipTest("GDPval Docker image unavailable")
        script = (
            "import asyncio\n__name__='test'\n"
            + (ASSETS / "web_tools.py").read_text()
            + """
from stirrup.tools.web import WebSearchParams,FetchWebPageParams
async def test():
    async with GatewayTools() as tools:
        fetch,search=tools
        hits=await search.executor(WebSearchParams(query='sample'))
        assert hits.success and 'a&amp;b' in hits.content and hits.metadata.pages_returned==1,hits
        native=os.environ['GDPVAL_FETCH_BACKEND']=='stirrup'
        page=await fetch.executor(FetchWebPageParams(url='http://127.0.0.1' if native else 'https://example.org'))
        assert (not page.success if native else page.success and 'page text' in page.content),page
asyncio.run(test())
"""
        )
        row = {"title": "a&b", "link": "https://example.org", "url": "https://example.org"}
        self.client.request.return_value = reply(
            200, {"organic": [row], "web": {"results": [row]}, "markdown": "page text"}
        )
        root = self.out
        for search in ("brave", "serper"):
            for fetch in ("stirrup", "serper"):
                bench = GDPval(
                    search_backend=search,
                    fetch_backend=fetch,
                    brave_api_key="fake1",
                    serper_api_key="fake2",
                )
                self.out = root / (search + "-" + fetch)
                self.out.mkdir()
                with self.subTest(search=search, fetch=fetch), self.gateway(bench, bridge=True):
                    env = {**self.env, "GDPVAL_WEB_SESSION": "0" * 32}
                    subprocess.run(
                        [
                            "docker",
                            "run",
                            "--rm",
                            "--pull=never",
                            *[item for key in env for item in ("-e", key)],
                            "-i",
                            bench.image,
                            "python",
                            "-",
                        ],
                        env=os.environ | env,
                        input=script,
                        text=True,
                        timeout=45,
                        check=True,
                    )
                    metrics = json.loads((self.out / "web_metrics.json").read_text())
                    self.assertEqual(metrics["search"]["success"], 1)
                    self.assertEqual(metrics["fetch"]["requests"], 1)
                    self.assertEqual(metrics["fetch"]["success"], int(fetch == "serper"))
