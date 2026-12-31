"""Only the configured model origin is reachable after Agent installation."""

import json
import os
import selectors
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import uuid
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlsplit

from ..docker import docker


def model_origin(config):
    env = config.get("env", {})
    urls = {
        env[key]
        for key in (
            "OPENAI_API_BASE",
            "OPENAI_BASE_URL",
            "MSWEA_BASE_URL",
            "ANTHROPIC_BASE_URL",
            "AZURE_API_BASE",
            "GOOGLE_GEMINI_BASE_URL",
        )
        if env.get(key)
    }
    if base := (config.get("options") or {}).get("api_base"):
        urls.add(base)
    if not urls:
        provider = (config.get("model") or "").partition("/")[0]
        default = {
            "openai": "api.openai.com",
            "anthropic": "api.anthropic.com",
            "google": "generativelanguage.googleapis.com",
            "gemini": "generativelanguage.googleapis.com",
            "openrouter": "openrouter.ai",
            "deepseek": "api.deepseek.com",
            "xai": "api.x.ai",
            "together": "api.together.xyz",
            "together_ai": "api.together.xyz",
            "mistral": "api.mistral.ai",
            "groq": "api.groq.com",
        }.get(provider)
        if default:
            urls.add("https://" + default)
    origins = set()
    for url in urls:
        parsed = urlsplit(url)
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.username is not None
            or parsed.port == 0
        ):
            raise ValueError("Invalid FeatureBench model API URL")
        origins.add(
            (
                parsed.scheme,
                parsed.hostname,
                parsed.port or (443 if parsed.scheme == "https" else 80),
            )
        )
    if len(origins) != 1:
        raise ValueError("Specify exactly one model API origin, e.g. env.OPENAI_API_BASE")
    return origins.pop()


def local_docker(*args, **kwargs):
    return docker("--context", "default", *args, timeout=30, **kwargs)


def disconnect(instance):
    if instance.backend != "docker" or instance.host:
        raise ValueError("FeatureBench isolation requires local Docker")

    def networks():
        return json.loads(
            local_docker("inspect", "--format", "{{json .NetworkSettings.Networks}}", instance.id)
        )

    before = networks()
    if set(before) != {"bridge"}:
        raise RuntimeError("Expected only the default setup bridge")
    local_docker("network", "disconnect", "bridge", instance.id)
    if networks():
        raise RuntimeError("Could not isolate the FeatureBench sandbox")
    return before["bridge"]["Gateway"]


class ModelRequest(BaseHTTPRequestHandler):
    """Forward to one fixed address, never to a client-supplied destination."""

    timeout = 20
    rbufsize = 0

    def handle(self):
        try:
            super().handle()
        except (ConnectionError, TimeoutError):
            # Cancellation closes the bridge while a model call can still be streaming.
            pass

    def log_message(self, *args):
        pass

    def forward(self):
        scheme, host, port = self.server.origin
        tunnel = self.command == "CONNECT"
        try:
            target = urlsplit("https://" + self.path if tunnel else self.path)
            address = (target.scheme, target.hostname, target.port or (443 if tunnel else 80))
        except ValueError:
            self.send_error(400)
            return
        if address != self.server.origin or tunnel != (scheme == "https"):
            self.send_error(403)
            return
        try:
            upstream = socket.create_connection((self.server.destination, port), timeout=15)
        except OSError:
            self.send_error(502)
            return
        with upstream:
            if tunnel:
                self.send_response_only(200)
                self.end_headers()
            else:
                path = (target.path or "/") + (("?" + target.query) if target.query else "")
                authority = f"[{host}]" if ":" in host else host
                headers = [f"{self.command} {path} HTTP/1.1", f"Host: {authority}:{port}"]
                for name, value in self.headers.items():
                    if name.lower() not in {
                        "host",
                        "connection",
                        "proxy-connection",
                        "proxy-authorization",
                    }:
                        headers.append(f"{name}: {value}")
                upstream.sendall(
                    ("\r\n".join(headers) + "\r\nConnection: close\r\n\r\n").encode("latin1")
                )
            with selectors.DefaultSelector() as selector:
                selector.register(upstream, selectors.EVENT_READ, self.connection)
                selector.register(self.connection, selectors.EVENT_READ, upstream)
                while ready := selector.select(1800):
                    for key, _ in ready:
                        chunk = key.fileobj.recv(65536)
                        if not chunk:
                            return
                        key.data.sendall(chunk)

    do_CONNECT = do_GET = do_POST = forward


class ModelServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True

    def __init__(self, path, origin, gateway):
        self.origin = origin
        host = origin[1]
        self.destination = "127.0.0.1" if host in (gateway, "host.docker.internal") else host
        super().__init__(str(path), ModelRequest)


@contextmanager
def model_proxy(instance, bridge, origin, gateway):
    # EnvWeaver rejects mounts on task containers. Share only the disconnected
    # network namespace with the official bridge. Sharing the solver PID namespace
    # makes the kernel reap the bridge if the solver exits during cancellation.
    name = "fb-bridge-" + uuid.uuid4().hex
    with (
        tempfile.TemporaryDirectory(prefix="fb-api-", dir="/tmp") as tmp,
        ModelServer(Path(tmp) / "api.sock", origin, gateway) as server,
    ):
        thread = threading.Thread(target=server.serve_forever, args=(0.1,), daemon=True)
        thread.start()
        try:
            local_docker(
                "run",
                "--rm",
                "-d",
                "--name",
                name,
                "--network",
                "container:" + instance.id,
                "--pid",
                "container:" + instance.id,
                "--cap-drop=ALL",
                "--security-opt=no-new-privileges",
                "--user",
                f"{os.getuid()}:{os.getgid()}",
                "--mount",
                f"type=bind,source={tmp},target=/bridge,readonly",
                "--entrypoint",
                instance.data["python"],
                instance.data["ref"]["image"],
                "-I",
                "-c",
                bridge,
                "--socket",
                "/bridge/api.sock",
                "--port-file",
                "/tmp/port",
            )
            port = int(
                local_docker(
                    "exec",
                    name,
                    "sh",
                    "-ec",
                    "for i in $(seq 100); do "
                    "if [ -s /tmp/port ]; then cat /tmp/port; exit; fi; "
                    "sleep .05; done; exit 1",
                )
            )
            yield f"http://127.0.0.1:{port}"
        finally:
            primary = sys.exception()
            server.shutdown()
            thread.join()
            try:
                local_docker("rm", "-f", name, stderr=subprocess.PIPE)
            except (OSError, subprocess.SubprocessError) as error:
                if not (
                    isinstance(error, subprocess.CalledProcessError)
                    and "No such container" in (error.stderr or "")
                ):
                    if primary is None:
                        raise
                    primary.add_note(f"Could not clean up {name}: {error}")
