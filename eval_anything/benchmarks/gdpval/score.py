import fcntl
import hashlib
import json
import os
import random
import subprocess
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit
from zipfile import BadZipFile

import urllib3

from ...sources import checksum
from .data import GOLD, Dataset
from .judge import PANEL, JudgeError, judge, judge_identity
from .materials import DEFAULT_LIMITS, EDGES, CapacityError, compose, unpack
from .report import summarize
from .submissions import EXCLUDED_SUBMISSIONS, load_source


def dump(path, value):
    part = path.with_suffix(".tmp")
    part.write_text(json.dumps(value, ensure_ascii=False, indent=2))
    part.replace(path)


def evaluate_pair(sections, slot, config, cache, image, result):
    """Only reduce image size. Keep the same judge, order and all materials."""
    attempt = result["attempts"][-1]
    if any(media for _, _, files in sections for _, _, media in files):
        slot = "gemini"
    limits = config[slot]["limits"]
    for edge in EDGES:
        audit = {}
        attempt["renders"].append(audit)
        try:
            parts = compose(sections, cache, image, edge, limits, audit)

            result["judge"] = judge_identity(slot, config[slot])
            return judge(config, slot, parts, attempt["requests"])
        except CapacityError as exc:
            audit["error"] = str(exc)
            if edge == EDGES[-1] or not audit["images"] or audit["images"] > limits["max_images"]:
                raise


def score(args):
    from ...runner import expand

    config = expand(args.judges, os.environ)
    if not isinstance(config, dict) or set(config) != set(PANEL):
        raise ValueError("Provide gpt, claude, and gemini endpoints in --judges")
    public_judges = {}
    for slot in PANEL:
        cfg = config[slot]
        if not isinstance(cfg, dict) or not all(
            isinstance(cfg.get(k), str) and cfg[k].strip() for k in ("base_url", "api_key")
        ):
            raise ValueError(f"Provide base_url and api_key for {slot}")
        if cfg.keys() - {"base_url", "api_key", "limits", "model", "reasoning_effort"}:
            raise ValueError(f"Unknown judge setting for {slot}")
        limits = cfg.get("limits", {})
        if (
            not isinstance(limits, dict)
            or limits.keys() - DEFAULT_LIMITS.keys()
            or any(type(v) is not int or v < 1 for v in limits.values())
        ):
            raise ValueError(f"Provide positive integer limits for {slot}: {list(DEFAULT_LIMITS)}")
        cfg["limits"] = DEFAULT_LIMITS | limits
        url = urlsplit(cfg["base_url"])
        if (
            url.scheme not in {"http", "https"}
            or not url.hostname
            or url.username
            or url.password
            or url.query
            or url.fragment
        ):
            raise ValueError(f"Provide a service base URL without credentials or query for {slot}")
        public_judges[slot] = [*judge_identity(slot, cfg), cfg["base_url"], cfg["limits"]]
    if args.left == args.right:
        raise ValueError("Choose two distinct submission sources")
    if args.concurrency < 1:
        raise ValueError("--concurrency must be positive")
    root = args.output.resolve()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (root / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if not args.resume and any(p.name != ".lock" for p in root.iterdir()):
            raise ValueError("Score output exists; use --resume or a new --output")
        left, dl = load_source(args.left, args.cache, args.setup_proxy)
        right, dr = load_source(args.right, args.cache, args.setup_proxy)
        gold = Dataset(args.cache, GOLD, args.setup_proxy)
        if (left.keys() | right.keys()) - gold.rows.keys():
            raise ValueError("Unknown GDPval task ID in submissions")
        ids = left.keys() & right.keys()
        requested = set(args.task) if args.task else left.keys() | right.keys()
        excluded = set().union(
            *(EXCLUDED_SUBMISSIONS.get(side, ()) for side in (args.left, args.right))
        )
        skipped = requested & excluded
        if args.task:
            if requested - skipped - ids:
                raise ValueError("Requested task missing on one or both sides")
            ids &= requested
        ids = sorted(ids)
        if not ids and not skipped:
            raise ValueError("No comparable tasks")
        for source in (dl, dr):
            if source:
                source.preload("deliverable_files", ids)
        image = None
        if any(left[i]["status"] == right[i]["status"] == "submitted" for i in ids):
            image = subprocess.check_output(
                ["docker", "image", "inspect", "--format", "{{.Id}}", args.renderer_image],
                text=True,
            ).strip()

        # Include actual bytes, so replacing a submission at the same path cannot reuse a vote.
        def identify(entry):
            files = {name: checksum(path) for name, path in entry["files"].items()}
            return {"text": entry["text"], "status": entry["status"], "files": files}

        protocol = hashlib.sha256(
            b"".join(
                (Path(__file__).parent / name).read_bytes()
                for name in (
                    "score.py",
                    "judge.py",
                    "materials.py",
                    "office.py",
                    "assets/render.py",
                    "submissions.py",
                )
            )
        ).hexdigest()
        descriptor = {
            "protocol": protocol,
            "gold_revision": GOLD[1],
            "left": args.left,
            "right": args.right,
            "seed": args.seed,
            "judges": public_judges,
            "image": image,
            "inputs": {i: [identify(left[i]), identify(right[i])] for i in ids},
            "skipped_tasks": sorted(skipped),
        }
        fingerprint = hashlib.sha256(json.dumps(descriptor, sort_keys=True).encode()).hexdigest()
        settings = root / "match.json"
        if args.resume:
            if json.loads(settings.read_text())["sha256"] != fingerprint:
                raise ValueError("Score inputs or settings changed; choose a new output")
        else:
            dump(settings, {"sha256": fingerprint, **descriptor})
        (root / "votes").mkdir(exist_ok=True)
        rng = random.Random(args.seed)
        order = ids.copy()
        rng.shuffle(order)
        slots = list(PANEL)
        rng.shuffle(slots)
        schedule = {
            task: (slots[n % len(slots)], bool(rng.randrange(2))) for n, task in enumerate(order)
        }

        def compare(task):
            record = root / "votes" / (task + ".json")
            attempts = []
            if args.resume and record.exists():
                existing = json.loads(record.read_text())
                if existing["outcome"] != "error":
                    return existing
                attempts = existing["attempts"]
            slot, swap = schedule[task]
            start = time.monotonic()
            attempt = {"requests": [], "renders": []}
            attempts.append(attempt)
            result = {
                "task_id": task,
                "a_source": "right" if swap else "left",
                "attempts": attempts,
            }
            stage = "generation"
            try:
                lhs, rhs = left[task], right[task]
                if "error" in (lhs["status"], rhs["status"]):
                    raise ValueError("Generation error; repair the run before comparing")
                if "empty" in (lhs["status"], rhs["status"]):
                    outcome = (
                        "tie"
                        if lhs["status"] == rhs["status"]
                        else ("right" if lhs["status"] == "empty" else "left")
                    )
                    result["reason"] = "No files submitted"
                else:
                    a, b = (rhs, lhs) if swap else (lhs, rhs)
                    row = gold.rows[task]
                    stage = "reference"
                    references = {n: gold.reference(n) for n in row["reference_files"]}
                    stage = "render"
                    sections = unpack(
                        [
                            ("Task Description", row["prompt"], {}),
                            ("Reference Files", "", references),
                            ("Submission A", a["text"], a["files"]),
                            ("Submission B", b["text"], b["files"]),
                        ],
                        args.cache,
                    )
                    decision = evaluate_pair(sections, slot, config, args.cache, image, result)
                    choice = decision["winner"]
                    outcome = (
                        "tie"
                        if choice == "tie"
                        else ("left" if (choice == "A") != swap else "right")
                    )
                    result.update(decision)
                result["outcome"] = outcome
            except (
                BadZipFile,
                zlib.error,
                RuntimeError,
                OSError,
                ValueError,
                KeyError,
                TypeError,
                IndexError,
                subprocess.SubprocessError,
                urllib3.exceptions.HTTPError,
            ) as exc:
                if isinstance(exc, CapacityError):
                    stage = "capacity"
                elif isinstance(exc, JudgeError):
                    stage = exc.kind
                elif attempt["requests"]:
                    stage = "judge"
                attempt.update(error=str(exc), error_kind=stage)
                result.update(outcome="error", error=str(exc), error_kind=stage)
            attempt["seconds"] = round(time.monotonic() - start, 4)
            dump(record, result)
            return result

        with ThreadPoolExecutor(args.concurrency) as pool:
            votes = list(pool.map(compare, ids))
        summary = {
            **summarize(votes, gold.rows),
            "skipped_tasks": sorted(skipped),
            "missing_left": len(gold.rows.keys() - left.keys()),
            "missing_right": len(gold.rows.keys() - right.keys()),
        }
        dump(root / "summary.json", summary)
        print(
            json.dumps(
                {k: v for k, v in summary.items() if not k.startswith("by_")}, ensure_ascii=False
            )
        )
        if summary["errors"]:
            raise ValueError("Some comparisons failed; see votes/ and retry with --resume")
