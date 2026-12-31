import shutil
import subprocess
import tempfile
from importlib.metadata import version
from pathlib import Path
from urllib.parse import urlsplit

SDK_VERSION = version("envweaver")


def docker(*args, **kwargs):
    return subprocess.check_output(["docker", *map(str, args)], text=True, **kwargs).strip()


def present(image):
    return bool(docker("image", "ls", "--quiet", "--no-trunc", image))


def build_args(proxy):
    return (
        ["--build-arg", f"HTTPS_PROXY={proxy}", "--build-arg", f"HTTP_PROXY={proxy}"]
        if proxy
        else []
    )


def build(image, recipe, proxy, *, files=()):
    with tempfile.TemporaryDirectory() as root:
        for file in files:
            shutil.copyfile(file, Path(root) / file.name)
        (Path(root) / "Dockerfile").write_text(recipe)
        docker("build", *build_args(proxy), "-t", image, root)


def endpoint_hosts(value):
    if isinstance(value, str) and value.startswith(("http://", "https://")):
        yield urlsplit(value).hostname
    elif isinstance(value, (list, dict)):
        for item in value.values() if isinstance(value, dict) else value:
            yield from endpoint_hosts(item)


def runtime_proxy(resources, proxy, agent, direct_hosts=()):
    env = resources.setdefault("env", {})
    skip = [
        "localhost",
        "127.0.0.1",
        "0.0.0.0",
        "::1",
        *endpoint_hosts(agent),
        *direct_hosts,
        env.get("no_proxy"),
        env.get("NO_PROXY"),
    ]
    bypass = ",".join(dict.fromkeys(filter(None, skip)))
    env.update(
        http_proxy=proxy,
        https_proxy=proxy,
        HTTP_PROXY=proxy,
        HTTPS_PROXY=proxy,
        NO_PROXY=bypass,
        no_proxy=bypass,
    )
