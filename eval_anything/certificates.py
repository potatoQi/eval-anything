"""Pass host CA certificates to Docker tasks through EnvWeaver's context API."""

import ssl
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

from envweaver.runtime.docker import DockerBackend

CA_ENV = ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "PIP_CERT", "GIT_SSL_CAINFO")
CA_TARGET = "/tmp/eval-anything-ca-bundle.pem"
APT_TARGET = "/tmp/eval-anything-apt.conf"


@contextmanager
def task_ca_bundle(path, config):
    """Keep one stable, certificate-only snapshot for every task and retry."""
    overrides = config.get("task_runtime_config", {}).get("env", {})
    if not path or "SSL_CERT_FILE" in overrides:
        yield None
        return

    # Never forward an arbitrary host file, PEM comments or private keys.
    store = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    try:
        if not Path(path).is_file():
            raise ValueError(f"SSL_CERT_FILE is not a file: {path}")
        store.load_verify_locations(cafile=path)
    except OSError as exc:
        raise ValueError(f"Cannot load SSL_CERT_FILE {path}: {exc}") from exc
    certs = store.get_ca_certs(binary_form=True)
    if not certs:
        raise ValueError(f"No CA certificates in SSL_CERT_FILE: {path}")
    with TemporaryDirectory(prefix="eval-anything-ca-") as temp:
        bundle = Path(temp) / "ca-bundle.pem"
        bundle.write_text("".join(ssl.DER_cert_to_PEM_cert(c) for c in sorted(certs)), "ascii")
        bundle.chmod(0o644)
        files = {}
        if "APT_CONFIG" not in overrides:
            apt = bundle.with_name("apt.conf")
            apt.write_text(f'Acquire::https::CaInfo "{CA_TARGET}";\n', "ascii")
            apt.chmod(0o644)
            files[APT_TARGET] = apt
        files[CA_TARGET] = bundle
        yield files


def _needs_ca(task):
    ref = task.task_runtime_ref
    return ref.backend == "docker" and "SSL_CERT_FILE" not in ref.config.get("env", {})


def with_task_ca(task, bundle):
    """Add runtime defaults without modifying the task pool or verifier."""
    if not bundle or not _needs_ca(task):
        return task
    ref = task.task_runtime_ref
    env = ref.config.get("env", {})
    files = bundle.copy()
    defaults = dict.fromkeys(CA_ENV, CA_TARGET)
    if "APT_CONFIG" in env:
        files.pop(APT_TARGET, None)
    if APT_TARGET in files:
        defaults["APT_CONFIG"] = APT_TARGET
    for item in task.context:
        if (target := item["target"]) in files:
            raise ValueError(f"{task.name}: conflicting task context target {target}")
    context = task.context + [{"source": str(src), "target": dst} for dst, src in files.items()]
    config = {**ref.config, "env": defaults | env}
    return replace(task, task_runtime_ref=replace(ref, config=config), context=context)


def register_ca_bootstrap(tasks, bundle):
    """Install trust before EnvWeaver bootstraps Python on minimal Docker images."""
    if bundle is None:
        return

    class BootstrapDocker(DockerBackend):
        # In EnvWeaver 0.0.5, start() runs APT before uploading task.context.
        # Use its Docker transport so host selection and failed-start cleanup stay intact.
        def _docker(self, command, *args, **kwargs):
            result = super()._docker(command, *args, **kwargs)
            if command != "run" or f"SSL_CERT_FILE={CA_TARGET}" not in args:
                return result
            check = (
                "if ! command -v python3 >/dev/null && command -v apt-get >/dev/null; "
                "then echo apt; fi"
            )
            if super()._docker("exec", result, "/bin/sh", "-c", check, **kwargs) == "apt":
                for target, source in bundle.items():
                    if target == APT_TARGET and f"APT_CONFIG={target}" not in args:
                        continue
                    super()._docker("cp", source, f"{result}:{target}", **kwargs)
            return result

    for runtime in {task.verifier.runtime for task in tasks if _needs_ca(task)}:
        runtime.register("docker", BootstrapDocker)
