"""No provider credentials or network downloads required."""

import base64
import json
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

import envweaver as ew

from eval_anything.benchmarks.featurebench import FeatureBenchFast
from eval_anything.benchmarks.featurebench.agent import RESTRICTED, checked
from eval_anything.benchmarks.featurebench.network import (
    ModelServer,
    disconnect,
    local_docker,
    model_origin,
    model_proxy,
)
from eval_anything.benchmarks.featurebench.replay import CAPTURE
from eval_anything.runner import agent_class


class Echo(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        self.send_response(200)
        self.end_headers()
        self.wfile.write(f"{self.path} {self.headers['Host']} ".encode() + body)

    def log_message(self, *args):
        pass


class IsolationTests(unittest.TestCase):
    def serve(self, server):
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        return server.server_address

    def test_origin_and_preflight(self):
        self.assertEqual(model_origin({"model": "openai/m"}), ("https", "api.openai.com", 443))
        self.assertEqual(
            model_origin({"options": {"api_base": "http://Model:8080/v1"}}), ("http", "model", 8080)
        )
        for env in [
            {},
            {"OPENAI_API_BASE": "file:///test"},
            {"OPENAI_API_BASE": "http://user@host"},
            {"OPENAI_API_BASE": "https://model", "MSWEA_BASE_URL": "https://other"},
        ]:
            with self.subTest(env=env), self.assertRaises(ValueError):
                model_origin({"env": env})
        b = FeatureBenchFast()
        for config in [
            {"task_runtime_config": {"network": "host"}},
            {"verifier_runtime_config": {"network": "bridge"}},
        ]:
            with self.assertRaises(ValueError):
                b.runtime(output=None, proxy=None, config=config, agent={})
        adapter = agent_class(b, "MiniSweAgent")
        agent = adapter(model="openai/m", extra_args=["--environment-class", "local"])
        with self.assertRaises(ValueError):
            agent.preflight([{"type": "text", "text": "task"}])

    def test_mini_version_check_uses_agent_packages_outside_task_imports(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        repo, packages = root / "repo", root / "packages"
        repo.mkdir()
        (repo / "mcp.py").write_text("raise RuntimeError('imported task source')")
        (packages / "mcp").mkdir(parents=True)
        (packages / "mcp/__init__.py").touch()
        types = packages / "mcp/types.py"
        types.write_text("CacheableResult = object")
        metadata = packages / "mini_swe_agent-2.4.6.dist-info"
        metadata.mkdir()
        (metadata / "METADATA").write_text("Name: mini-swe-agent\nVersion: 2.4.6\n")
        agent = agent_class(FeatureBenchFast(), "MiniSweAgent")(model="openai/m")
        agent._python = sys.executable

        def probe():
            return subprocess.run(
                agent._version_command(),
                cwd=repo,
                env={"PYTHONPATH": str(packages)},
                capture_output=True,
                text=True,
                timeout=10,
            )

        result = probe()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "2.4.6")
        types.write_text("raise ImportError('broken agent dependency')")
        result = probe()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("broken agent dependency", result.stderr)

    def test_unexpected_or_remaining_network_fails_closed(self):
        inst = Mock(backend="docker", host=None, id="fake")
        for before in [{}, {"host": {}}, {"bridge": {}, "other": {}}]:
            with (
                patch(
                    "eval_anything.benchmarks.featurebench.network.local_docker",
                    return_value=json.dumps(before),
                ) as docker,
                self.assertRaises(RuntimeError),
            ):
                disconnect(inst)
            docker.assert_called_once()
        with (
            patch(
                "eval_anything.benchmarks.featurebench.network.local_docker",
                side_effect=['{"bridge":{"Gateway":"local"}}', "", '{"other":{}}'],
            ),
            self.assertRaises(RuntimeError),
        ):
            disconnect(inst)

    def test_http_post_and_https_tunnel_only_to_configured_origin(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _, port = self.serve(ThreadingHTTPServer(("127.0.0.1", 0), Echo))
        for scheme in ("http", "https"):
            address = self.serve(ModelServer(tmp / scheme, (scheme, "gateway", port), "gateway"))

            def request(line, address=address):
                sock = self.enterContext(socket.socket(socket.AF_UNIX))
                sock.settimeout(4)
                sock.connect(address)
                sock.sendall(
                    (
                        line + " HTTP/1.1\r\nHost: other.invalid\r\nContent-Length: 4\r\n\r\n"
                    ).encode()
                )
                return sock

            for line in [
                "GET http://other.invalid/path",
                "CONNECT other.invalid:443",
                f"POST http://gateway:{port + 1}/v1",
                f"CONNECT gateway:{port + 1}",
            ]:
                self.assertIn(b" 403 ", request(line).recv(1024))
            if scheme == "https":
                client = request(f"CONNECT gateway:{port}")
                self.assertIn(b" 200 ", client.recv(1024))
                client.sendall(
                    b"POST /v1 HTTP/1.1\r\nHost: secure\r\nContent-Length: 4\r\n\r\nping"
                )
                expected = b"/v1 secure ping"
            else:
                client = request(f"POST http://gateway:{port}/v1?q=1")
                client.sendall(b"ping")
                expected = f"/v1?q=1 gateway:{port} ping".encode()
            with client.makefile("rb") as stream:
                self.assertIn(expected, stream.read())

    def test_docker_restricted_workspace_and_cleanup(self):
        b = FeatureBenchFast()
        root = Path(".cache/eval-anything").resolve() / b.name / b.revision / b.pool_directory
        task_ref = root / "pypa__packaging.013f3b03.test_metadata.e00b5801.lv1" / "task.json"
        if not task_ref.is_file():
            self.skipTest("requires a prepared FeatureBench packaging task")
        runtime = ew.Runtime()
        task = ew.TaskPool(root=root, runtime=runtime).load(task_ref=task_ref)
        inst = runtime.start(ref=task.task_runtime_ref, context=task.context, setup=task.setup)
        self.addCleanup(runtime.close, inst)
        adapter = agent_class(b, "MiniSweAgent")
        agent = adapter(model="openai/m", env={"OPENAI_API_BASE": "http://model.invalid/v1"})
        agent.preflight(task.goal)
        # Substitute only the online pip installation and provider call.
        agent._remote = checked(runtime, inst, ["mktemp", "-d"]).strip()
        agent._python = inst.data["python"]
        agent._output = Mock(result={"metadata": {"model": "openai/m"}})
        args = {"runtime": runtime, "instance": inst, "output": agent._output, "cwd": task.cwd}
        with patch.object(ew.MiniSweAgent, "prepare"):
            agent.prepare(**args)
        cmd = agent._command("task", [])
        self.assertEqual(cmd[cmd.index("--environment-class") + 1], RESTRICTED)
        self.assertEqual(
            json.loads(
                local_docker("inspect", "-f", "{{json .NetworkSettings.Networks}}", inst.id)
            ),
            {},
        )
        checked(
            runtime,
            inst,
            [
                "setpriv",
                "--reuid=fbagent",
                "--regid=fbagent",
                "--init-groups",
                "--no-new-privs",
                "bash",
                "-ec",
                r"""
            test "$(id -un)" = fbagent
            test ! -r "$1/mini_swe.py"
            test ! -r /opt/featurebench-controller
            test ! -w /etc
            cd /testbed
            echo result > probe.txt
            git add probe.txt
        """,
                "probe",
                agent._remote,
            ],
        )
        code, out, err = runtime.exec(
            instance=inst, command=["bash", "-c", CAPTURE], cwd="/testbed"
        )
        self.assertEqual(code, 0, err)
        self.assertIn(b"+result", base64.b64decode(out))
        with (
            patch.object(ew.MiniSweAgent, "run", side_effect=InterruptedError("cancelled")),
            self.assertRaises(InterruptedError),
        ):
            agent.run(goal=task.goal, **args)
        proxy = agent._env["HTTP_PROXY"]
        self.assertEqual(agent._env["https_proxy"], proxy)
        # No listener after cancellation, and the next attempt can open its own.
        port = urlsplit(proxy).port
        checked(
            runtime,
            inst,
            [
                agent._python,
                "-c",
                f"import socket; assert socket.socket().connect_ex(('127.0.0.1',{port}))",
            ],
        )
        with model_proxy(inst, agent.bridge, agent.origin, agent.gateway) as proxy:
            self.assertEqual(urlsplit(proxy).hostname, "127.0.0.1")
