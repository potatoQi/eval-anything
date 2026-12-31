"""Measure actual SDK slot occupancy, including retries and late worker exits."""

import json
import threading
import warnings
from contextlib import contextmanager
from time import monotonic

from envweaver.evaluation import runner

_session_lock = threading.Lock()


class _Slot:
    def __init__(self, native, lock):
        self.native = native
        self.lock = lock
        self.active = self.peak = self.count = 0
        self.busy = self.wait = 0.0
        self.updated = monotonic()

    def _advance(self, now):
        self.busy += self.active * (now - self.updated)
        self.updated = now

    def acquire(self, *args, **kwargs):
        start = monotonic()
        acquired = self.native.acquire(*args, **kwargs)
        elapsed = monotonic() - start
        with self.lock:
            self.wait += elapsed
            if acquired:
                self._advance(monotonic())
                self.active += 1
                self.count += 1
                self.peak = max(self.active, self.peak)
        return acquired

    def release(self):
        with self.lock:
            self._advance(monotonic())
            self.native.release()
            self.active -= 1

    def snapshot(self, now, elapsed):
        self._advance(now)
        return {
            "started": self.count,
            "active": self.active,
            "peak": self.peak,
            "mean_concurrency": self.busy / elapsed if elapsed else 0,
            "execution_seconds": self.busy,
            "wait_seconds": self.wait,
        }


@contextmanager
def record_stages(path):
    # EnvWeaver 0.0.5 has no public stage callback. Observe its semaphores only
    # for the batch constructed on this thread. Leave all scheduling to the SDK.
    with _session_lock:
        owner = threading.current_thread()
        native = runner._Concurrency
        lock = threading.Lock()
        slots = {}
        start = monotonic()
        stop = threading.Event()

        def observe(limits):
            scheduler = native(limits)
            if threading.current_thread() is owner:
                with lock:
                    for name, semaphore in scheduler.slots.items():
                        slots[name] = scheduler.slots[name] = _Slot(semaphore, lock)
            return scheduler

        def save():
            with lock:
                now = monotonic()
                elapsed = now - start
                stats = {name: slot.snapshot(now, elapsed) for name, slot in slots.items()}
            tmp = path.with_suffix(".tmp")
            try:
                tmp.write_text(json.dumps({"elapsed_seconds": elapsed, "stages": stats}, indent=2))
                tmp.replace(path)
            except OSError as error:
                warnings.warn(f"Unable to save stage metrics: {error}", stacklevel=2)

        def report():
            while not stop.wait(1):
                save()

        if path.exists():
            path.rename(path.with_name(f"{path.stem}-{path.stat().st_mtime_ns}.json"))
        thread = threading.Thread(target=report, daemon=True)
        thread.start()
        runner._Concurrency = observe
        try:
            yield
        finally:
            runner._Concurrency = native
            stop.set()
            thread.join()
            save()
