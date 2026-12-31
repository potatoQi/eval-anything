"""Prepare blind comparisons with one shared resolution for the entire match."""

import hashlib
import json
import mimetypes
import shutil
import subprocess
import tempfile
from pathlib import Path
from zipfile import ZipFile, is_zipfile

from ...sources import checksum
from .preparation import ASSETS

EDGES = (2048, 1536, 1024)
DEFAULT_LIMITS = {
    "max_request_bytes": 32 << 20,
    "max_images": 100,
    "max_input_tokens": 180_000,
}


class CapacityError(ValueError):
    """The judge cannot see the complete comparison within its limits."""


def rendered(name, path, cache, image, edge):
    # Cache by content, logical filename, renderer implementation and immutable image ID.
    script = (ASSETS / "render.py").read_bytes()
    digest = checksum(path)
    key = hashlib.sha256(script + json.dumps([image, name, digest, edge]).encode()).hexdigest()
    record = cache / "rendered" / (key + ".jsonl")
    if not record.exists():
        record.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=record.parent, delete=False) as tmp:
            part = Path(tmp.name)
        try:
            with path.open("rb") as f, part.open("wb") as dest:
                proc = subprocess.run(
                    [
                        "docker",
                        "run",
                        "--rm",
                        "-i",
                        "--network",
                        "none",
                        "--read-only",
                        "--workdir",
                        "/tmp",
                        "--user",
                        "65534:65534",
                        "--cap-drop=ALL",
                        "--security-opt=no-new-privileges",
                        "--memory",
                        "3g",
                        "--pids-limit",
                        "192",
                        "--tmpfs",
                        "/tmp:rw,nosuid,size=1g",
                        "--entrypoint",
                        "python3",
                        image,
                        "-c",
                        script.decode(),
                        name,
                        str(edge),
                    ],
                    check=False,
                    stdin=f,
                    stdout=dest,
                    stderr=subprocess.PIPE,
                    timeout=300,
                )
            if proc.returncode:
                raise ValueError(
                    f"Cannot render {name}: {proc.stderr.decode(errors='replace')[-500:]}"
                )
            part.replace(record)
        finally:
            part.unlink(missing_ok=True)
    with record.open() as stream:
        for line in stream:
            item = json.loads(line)
            if item.get("complete"):
                return
            yield item
        raise ValueError(f"Incomplete render cache for {name}: {record.name}")


def unpack(sections, cache):
    """Discover media before picking a judge. Never extract to member-supplied paths."""
    remaining = 2 << 30
    members = 4096

    def expand(name, path, depth=0):
        nonlocal remaining, members
        if not (name.lower().endswith(".zip") or (not Path(name).suffix and is_zipfile(path))):
            mime = mimetypes.guess_type(name)[0] or ""
            yield name, path, mime if mime.startswith(("audio/", "video/")) else None
            return
        if depth >= 4:
            raise ValueError(f"Too many nested archives: {name}")
        root = cache / "archive-members"
        root.mkdir(parents=True, exist_ok=True)
        with ZipFile(path) as archive:
            entries = [item for item in archive.infolist() if not item.is_dir()]
            if not entries:
                raise ValueError(f"Empty archive: {name}")
            members -= len(entries)
            remaining -= sum(item.file_size for item in entries)
            if remaining < 0 or members < 0:
                raise CapacityError(f"Archive expansion exceeds 2 GiB or 4096 members: {name}")
            for item in entries:
                with tempfile.NamedTemporaryFile(dir=root, delete=False) as tmp:
                    part = Path(tmp.name)
                    try:
                        with archive.open(item) as src:
                            shutil.copyfileobj(src, tmp)
                        tmp.flush()
                        member = root / checksum(part)
                        part.replace(member)
                    finally:
                        part.unlink(missing_ok=True)
                yield from expand(f"{name}/{item.filename}", member, depth + 1)

    return [
        (
            label,
            text,
            [file for name, path in files.items() for file in expand(Path(name).name, path)],
        )
        for label, text, files in sections
    ]


def compose(sections, cache, image, edge, limits, audit):
    """Stream cached pages, failing before building a huge request in memory."""
    parts = []
    audit.update(edge=edge, files=[], images=0, text_bytes=0, pixels=0, inline_bytes=0)

    def add(part):
        if "text" in part:
            audit["text_bytes"] += len(part["text"].encode())
        elif "data" in part:
            audit["images"] += 1
            audit["pixels"] += part["width"] * part["height"]
            audit["inline_bytes"] += len(part["data"])
        # Estimate only. The gateway enforces its own tokenizer and media accounting.
        audit["estimated_tokens"] = (audit["text_bytes"] + 2) // 3 + (audit["pixels"] + 749) // 750
        if audit["images"] > limits["max_images"]:
            raise CapacityError(f"Exceeded max_images={limits['max_images']}")
        if audit["text_bytes"] + audit["inline_bytes"] > limits["max_request_bytes"]:
            raise CapacityError(f"Exceeded max_request_bytes={limits['max_request_bytes']}")
        if audit["estimated_tokens"] > limits["max_input_tokens"]:
            raise CapacityError(f"Exceeded estimated max_input_tokens={limits['max_input_tokens']}")
        parts.append(part)

    for label, text, files in sections:
        add({"text": f"[{label}]\n{text}"})
        for name, path, media in files:
            info = {
                "section": label,
                "name": name,
                "bytes": path.stat().st_size,
                "pages": 0,
                "text_chars": 0,
                "resized": False,
                "complete": False,
            }
            audit["files"].append(info)
            add({"text": "File: " + name})
            if media:
                info["media"] = media
                add({"mime": media, "path": path})
            else:
                for part in rendered(name, path, cache, image, edge):
                    if "text" in part:
                        info["text_chars"] += len(part["text"])
                    else:
                        info["pages"] += 1
                        info["resized"] |= part["resized"]
                        info["lower_resolution"] = edge < EDGES[0]
                    add(part)
            info["complete"] = True
            add({"text": "[End File]"})
        add({"text": f"[End {label}]"})
    add(
        {
            "text": "[Judgment Request]\nWhich submission better fulfills the original task? Return the requested verdict."
        }
    )
    return parts
