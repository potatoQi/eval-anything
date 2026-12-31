"""Prepare the pinned Terminal-Bench task environments before scheduling Eval."""

import hashlib
import json
import os
import re
import shlex
import shutil
import tempfile
from pathlib import Path
from urllib.parse import quote, urlsplit

from envweaver import DownloadCache

from ...sources import checksum
from ..docker import build_args, docker, present
from .downloads import ASSETS, DIGESTS, ORIGINS, RELEASE_ENV

QEMU = {"qemu-alpine-ssh", "qemu-startup"}
TORCH = {"pytorch-model-recovery", "torch-pipeline-parallelism", "torch-tensor-parallelism"}


VERIFIER_DATA = json.loads((ASSETS / "verifier-data.json").read_text())


def verifier_inputs(name):
    return [
        {key: value for key, value in item.items() if key != "url"}
        for item in VERIFIER_DATA.get(name, [])
    ]


def validate_package(task):
    folder = Path(task.verifier.entry).parent
    settings = json.loads((folder / "settings.json").read_text())
    if not (folder / "tests/test.sh").is_file():
        raise ValueError("missing verifier tests/test.sh")
    if (
        settings["cwd"] != task.cwd
        or settings["release_env"] != RELEASE_ENV
        or not settings["timeout"]
        or settings.get("resources", []) != verifier_inputs(task.name)
    ):
        raise ValueError("invalid verifier settings")


def missing_data(name, directory):
    for item in VERIFIER_DATA.get(name, []):
        path = directory / item["sha256"]
        if not path.is_file() or checksum(path) != item["sha256"]:
            yield item


def download(url, digest, target, proxy, direct_hosts):
    proxies = {"http": proxy, "https": proxy} if proxy else None
    if urlsplit(url).hostname in direct_hosts:
        proxies = {}
    DownloadCache().download(url=url, checksum=digest, target=target, proxies=proxies)


def prepare_data(name, directory, proxy, direct_hosts):
    for item in missing_data(name, directory):
        url = item["url"]
        if url.startswith("https://huggingface.co/") and os.environ.get("HF_ENDPOINT"):
            endpoint = os.environ["HF_ENDPOINT"].rstrip("/")
            url = endpoint + url.removeprefix("https://huggingface.co")
        digest = item["sha256"]
        download(url, "sha256:" + digest, directory / digest, proxy, direct_hosts)


def identifier(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()[:24]


def network(apt_mirror, direct_hosts, retries, timeout):
    if not isinstance(direct_hosts, list) or any(
        not isinstance(host, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]*", host)
        for host in direct_hosts
    ):
        raise ValueError("direct_hosts must be a list of hostnames")
    if any(type(n) is not int or n < minimum for n, minimum in [(retries, 0), (timeout, 1)]):
        raise ValueError("retries must be a nonnegative integer and timeout a positive integer")
    if apt_mirror is not None and (
        not isinstance(apt_mirror, str)
        or not re.fullmatch(r"https?://[A-Za-z0-9.-]+(:[0-9]+)?(/[A-Za-z0-9._/-]*)?", apt_mirror)
    ):
        raise ValueError("apt_mirror must be an HTTP(S) mirror root without credentials")
    return [
        "sh",
        "-c",
        (ASSETS / "network.sh")
        .read_text()
        .replace("@APT_SOURCES@", shlex.quote((ASSETS / "apt-sources.awk").read_text())),
        "tb-network",
        (apt_mirror or "").rstrip("/"),
        str(retries),
        str(timeout),
        *direct_hosts,
    ]


def torch_grader(script):
    before, marker, after = script.partition("source $HOME/.local/bin/env\n")
    commands = [
        line.strip() for line in before.splitlines() if line.strip() and not line.startswith("#")
    ]
    if not marker or commands != [
        "apt-get update",
        "apt-get install -y curl",
        "curl -LsSf https://astral.sh/uv/0.9.5/install.sh | sh",
    ]:
        raise ValueError("Unexpected Terminal-Bench verifier bootstrap")
    return marker + after


def uvx_command(test_script, *, prepared=True):
    match = re.search(
        r"^uvx\s+(.+?)\s+pytest --ctrf ", test_script.replace("\\\n", " "), re.MULTILINE
    )
    args = shlex.split(match[1]) if match else []
    # Image builds have a stricter contract: fixed interpreter and index.
    offset = 0
    if not prepared and args[:1] == ["--index"]:
        if (
            len(args) < 4
            or not re.fullmatch(r"https://[a-zA-Z0-9./_-]+", args[1])
            or args[2:4]
            != [
                "--index-strategy",
                "unsafe-best-match",
            ]
        ):
            raise ValueError("Unexpected uvx index settings")
        offset = 4
    python = args[offset : offset + 2]
    packages = args[offset + 2 :]
    if (
        len(python) != 2
        or python[0] != "-p"
        or not re.fullmatch(r"3\.\d+", python[1])
        or (prepared and python[1] != "3.13")
        or len(packages) < 2
        or len(packages) % 2
    ):
        raise ValueError("Unrecognized verifier uvx command")
    for i in range(offset + 2, len(args), 2):
        package = args[i + 1]
        if not prepared and re.fullmatch(r"git\+https://[\w./-]+@\$\{COMMIT_HASH\}", package):
            commit = re.search(r"^COMMIT_HASH='([0-9a-f]{40})'$", test_script, re.MULTILINE)
            if not commit:
                raise ValueError("Unpinned verifier dependency")
            args[i + 1] = package.split("@")[0] + "@" + commit[1]
        elif not re.fullmatch(r"[a-z0-9-]+==[0-9.]+", package):
            raise ValueError("Unexpected verifier package")
        if args[i] != "-w":
            raise ValueError("Unexpected uvx option")
    executable = "/root/.local/bin/uvx" if prepared else "uvx"
    return shlex.join([executable, *args, "pytest", "--version"])


OFFLINE_WHEELS = "UV_NO_INDEX=1 UV_FIND_LINKS=/opt/tb21-wheels"


def wheel_manifest(artifacts):
    manifest = artifacts / "wheels/sha256.json"
    if not manifest.exists():
        return {}
    wheels = json.loads(manifest.read_text())
    if (
        not isinstance(wheels, dict)
        or not wheels
        or any(
            not re.fullmatch(r"[A-Za-z0-9_.+-]+\.whl", filename)
            or not isinstance(digest, str)
            or not re.fullmatch(r"[0-9a-f]{64}", digest)
            for filename, digest in wheels.items()
        )
    ):
        raise ValueError(f"Invalid wheel manifest: {manifest}")
    return wheels


def copy_verified(source, target, digest):
    shutil.copyfile(source, target)
    if checksum(target) != digest:
        target.unlink()
        raise ValueError(f"Local artifact checksum mismatch: {source}")


def prepared_image(task, proxy, index, direct_hosts, retries, timeout, artifacts, wheels):
    name = task.folder.name
    arch = docker("image", "inspect", "-f", "{{.Architecture}}", task.image)
    machine = {"amd64": "x86_64", "arm64": "aarch64"}[arch]
    torch = name in TORCH
    version = "3.13.9" if torch else "3.12.12"
    py = f"python/20251014/cpython-{version}+20251014-{machine}-unknown-linux-gnu-install_only_stripped.tar.gz"
    files = {"python.tar.gz": py}
    destination = (
        f"/root/.local/share/uv/python/cpython-{version}-linux-{machine}-gnu"
        if torch
        else "/opt/tb21-python"
    )
    recipe = [
        f"FROM {task.image}",
        f"RUN --mount=type=bind,source=python.tar.gz,target=/tmp/python.tgz mkdir -p {destination} && tar xzf /tmp/python.tgz -C {destination} --strip-components=1"
        + (
            f" && ln -sf {destination}/bin/python3 /usr/local/bin/python3"
            if not torch
            else f" && (command -v python3 || ln -s {destination}/bin/python3 /usr/local/bin/python3)"
        ),
    ]
    if torch:
        files["uv.tar.gz"] = f"uv/uv-{machine}-unknown-linux-gnu.tar.gz"
        command = uvx_command((task.folder / "tests/test.sh").read_text())
        recipe += [
            f"RUN if [ ! -s /etc/ssl/certs/ca-certificates.crt ]; then mkdir -p /etc/ssl/certs && cp {destination}/lib/python3.13/site-packages/pip/_vendor/certifi/cacert.pem /etc/ssl/certs/ca-certificates.crt; fi",
            "RUN --mount=type=bind,source=uv.tar.gz,target=/tmp/uv.tgz mkdir -p /root/.local/bin && tar xzf /tmp/uv.tgz -C /root/.local/bin --strip-components=1 && echo 'export PATH=\"$HOME/.local/bin:$PATH\"' > /root/.local/bin/env",
        ]
        if wheels:
            recipe += [
                "COPY wheels/ /opt/tb21-wheels/",
                f"RUN --network=none {OFFLINE_WHEELS} UV_OFFLINE=1 {command}",
            ]
        else:
            cache_id = "tb21-uv-" + identifier([machine, index, command])
            recipe += [
                (
                    f"RUN --mount=type=cache,id={cache_id},target=/root/.cache/uv,sharing=locked "
                    f"export UV_DEFAULT_INDEX={shlex.quote(index)} UV_HTTP_RETRIES={retries} UV_HTTP_TIMEOUT={timeout} UV_CONCURRENT_DOWNLOADS=2; "
                    f"(UV_OFFLINE=1 {command} || {command}) && cp -a /root/.cache/uv /opt/tb21-uv-cache"
                ),
                "RUN mkdir -p /root/.cache && if [ -d /root/.cache/uv ]; then rmdir /root/.cache/uv; fi && ln -s /opt/tb21-uv-cache /root/.cache/uv",
                f"RUN --network=none UV_OFFLINE=1 UV_DEFAULT_INDEX={shlex.quote(index)} {command}",
            ]
    else:
        recipe.append("RUN --network=none python3 -c 'import ssl, json'")
    recipe = "\n".join(recipe) + "\n"
    image = "eval-anything/tb21:" + identifier([task.image_id, files, recipe, wheels])
    if not present(image):
        print(f"Preparing {name} dependencies before Eval", flush=True)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            if wheels:
                (root / "wheels").mkdir()
                for wheel, digest in wheels.items():
                    copy_verified(artifacts / "wheels" / wheel, root / "wheels" / wheel, digest)
            for local, key in files.items():
                digest = DIGESTS[key].removeprefix("sha256:")
                cached = artifacts / "releases" / digest
                if cached.is_file():
                    copy_verified(cached, root / local, digest)
                    continue
                kind, filename = key.split("/", 1)
                url = ORIGINS[kind] + quote(filename, safe="/")
                download(url, DIGESTS[key], root / local, proxy, direct_hosts)
            (root / "Dockerfile").write_text(recipe)
            args = build_args(proxy)
            if direct_hosts:
                args.extend(["--build-arg", "NO_PROXY=" + ",".join(direct_hosts)])
            docker("build", *args, "-t", image, root)
    return docker("image", "inspect", "-f", "{{.Id}}", image)
