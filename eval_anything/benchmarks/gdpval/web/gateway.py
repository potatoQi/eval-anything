import json
import re
import secrets
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import urllib3

from ...docker import docker
from .keys import KeyPool
from .metrics import Metrics
from .retry import forward
from .serper import page_url


@contextmanager
def gateway(output, env, network, proxy, routes, keys):
    host = (
        "127.0.0.1"
        if network == "host"
        else docker("network", "inspect", "--format", "{{(index .IPAM.Config 0).Gateway}}", network)
    )
    if not host or host in ("0.0.0.0", "<no value>"):
        raise ValueError("GDPval web tools require a reachable Docker gateway")
    token = secrets.token_hex(32)
    pools = {name: KeyPool(output, name, values) for name, values in keys.items()}
    metrics = Metrics(output, routes)
    http = urllib3.ProxyManager(proxy) if proxy else urllib3.PoolManager()

    class Handler(BaseHTTPRequestHandler):
        timeout = 10

        def log_message(self, *args):
            pass

        def respond(self, status, body):
            encoded = json.dumps(body).encode()
            try:
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_POST(self):
            if not secrets.compare_digest(
                self.headers.get("Authorization", "").encode(), f"Bearer {token}".encode()
            ):
                return self.respond(403, "forbidden")
            action = self.path.removeprefix("/")
            if action not in routes:
                return self.respond(404, "unknown_tool")
            backend = routes[action]
            start = time.monotonic()
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 65536:
                    raise ValueError
                data = json.loads(self.rfile.read(size))
                if not isinstance(data, dict) or not re.fullmatch("[a-f0-9]{32}", data["session"]):
                    raise ValueError
                if backend == "stirrup" and (
                    type(data["success"]) is not bool
                    or type(data["latency_ms"]) is not int
                    or not 0 <= data["latency_ms"] <= 3600000
                ):
                    raise ValueError
            except (ValueError, TypeError, KeyError):
                return self.respond(400, "invalid_input")
            event = {
                "action": action,
                "backend": backend,
                "session": data["session"],
                "attempts": 0,
                "retries": 0,
                "key_rotations": 0,
            }
            if backend == "stirrup":
                # Only timing and outcome cross the bridge for native fetch.
                event.update(
                    status=200 if data["success"] else 502,
                    latency_ms=data["latency_ms"],
                    attempts=1,
                )
                if not data["success"]:
                    event["error"] = "native_fetch"
                status, body = 200, None
            else:
                try:
                    value = data["value"]
                    if not isinstance(value, str) or not value.strip():
                        raise ValueError
                    if action == "fetch":
                        value = page_url(value)
                except (KeyError, ValueError):
                    status, body = 400, "invalid_input"
                else:
                    status, body = forward(http, pools[backend], action, value, event)
                event.update(status=status, latency_ms=round((time.monotonic() - start) * 1000))
                if status != 200:
                    event["error"] = body
            metrics.record(event)
            self.respond(status, body)

    class Server(ThreadingHTTPServer):
        # Finish in-flight journal writes before releasing the output lock.
        daemon_threads = False
        request_queue_size = 128

    with http, Server((host, 0), Handler) as server:
        env.update(GDPVAL_WEB_URL=f"http://{host}:{server.server_port}", GDPVAL_WEB_TOKEN=token)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield {}
        finally:
            server.shutdown()
            thread.join()
