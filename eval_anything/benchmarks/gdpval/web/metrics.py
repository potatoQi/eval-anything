"""One sanitized event per logical tool request; the journal survives resume."""

import json
import threading
from collections import Counter


class Metrics:
    def __init__(self, output, routes):
        self.path = output / "web_requests.jsonl"
        self.summary = output / "web_metrics.json"
        self.lock = threading.Lock()
        self.routes = routes
        self.counts = {op: Counter() for op in routes}
        self.errors = {op: Counter() for op in routes}
        self.upstream = {op: Counter() for op in routes}
        if self.path.exists():
            with self.path.open("rb+") as log:
                while line := log.readline():
                    if not line.endswith(b"\n"):
                        log.truncate(log.tell() - len(line))
                        break
                    self.add(json.loads(line))
        self.publish()

    def add(self, event):
        action = event["action"]
        if event["backend"] != self.routes[action]:
            raise ValueError("Web request history has different backends")
        counts = self.counts[action]
        counts["requests"] += 1
        counts["success" if event["status"] == 200 else "failed"] += 1
        if "error" in event:
            self.errors[action][event["error"]] += 1
        for failure in event.get("upstream_failures", ()):
            self.upstream[action][failure["reason"]] += 1
        for name in ("attempts", "retries", "key_rotations", "latency_ms"):
            counts[name] += event[name]

    def publish(self):
        report = {}
        for action, counts in self.counts.items():
            report[action] = {
                "backend": self.routes[action],
                **{
                    key: counts[key]
                    for key in (
                        "requests",
                        "success",
                        "failed",
                        "attempts",
                        "retries",
                        "key_rotations",
                    )
                },
                "avg_latency_ms": round(counts["latency_ms"] / max(counts["requests"], 1), 2),
                "errors": dict(self.errors[action]),
                "upstream_failures": dict(self.upstream[action]),
            }
        tmp = self.summary.with_suffix(".tmp")
        tmp.write_text(json.dumps(report, indent=2) + "\n")
        tmp.replace(self.summary)

    def record(self, event):
        with self.lock:
            with self.path.open("a") as log:
                log.write(json.dumps(event) + "\n")
            self.add(event)
            self.publish()
