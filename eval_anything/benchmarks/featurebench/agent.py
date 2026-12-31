"""FeatureBench's model-only network and official Mini command environment."""

import envweaver as ew

from .network import disconnect, model_origin, model_proxy

PRIVATE = "/opt/featurebench-controller"
RESTRICTED = "mini_swe.RestrictedLocalEnvironment"


def checked(runtime, instance, command):
    code, stdout, stderr = runtime.exec(instance=instance, command=command, timeout=120)
    if code:
        raise RuntimeError(f"FeatureBench isolation setup failed: {stderr[-1000:]}")
    return stdout


def restrict_commands(runtime, instance, remote):
    checked(
        runtime,
        instance,
        [
            "bash",
            "-ec",
            r"""
            groupadd --system fbagent
            useradd --system --gid fbagent --create-home --shell /bin/bash fbagent
            chown -Rh fbagent:fbagent /testbed
            chmod 700 "$1"
            setpriv --reuid=fbagent --regid=fbagent --init-groups --no-new-privs \
                bash -ec 'test "$(id -un)" = fbagent && test -w /testbed &&
                          test ! -r "$1" && test ! -r "$2"' check "$1" "$2"
        """,
            "setup",
            remote,
            PRIVATE,
        ],
    )


def sandbox_bridge(runtime, instance):
    gateway = disconnect(instance)
    bridge = checked(runtime, instance, ["cat", PRIVATE + "/proxy_bridge.py"])
    return bridge, gateway


def verify_isolation(task, instance):
    """Probe the real boundary without downloading a harness or calling a model."""
    runtime = task.verifier.runtime
    remote = checked(runtime, instance, ["mktemp", "-d"]).strip()
    restrict_commands(runtime, instance, remote)
    bridge, gateway = sandbox_bridge(runtime, instance)
    with model_proxy(instance, bridge, ("https", "model.invalid", 443), gateway) as proxy:
        checked(
            runtime,
            instance,
            [
                instance.data["python"],
                "-I",
                "-c",
                """
import http.client
import socket
import sys
if set(name for _, name in socket.if_nameindex()) != {"lo"}:
    raise RuntimeError("Expected only the loopback interface")
conn = http.client.HTTPConnection(sys.argv[1], timeout=5)
conn.request("GET", "http://denied.invalid/")
if conn.getresponse().status != 403:
    raise RuntimeError("Expected the model proxy to deny other origins")
""",
                proxy.removeprefix("http://"),
            ],
        )


class ModelOnly:
    """Each SDK attempt gets its own disconnected sandbox and model bridge."""

    def preflight(self, goal):
        super().preflight(goal)
        self.origin = model_origin(self.config)

    def prepare(self, *, runtime, instance, output, cwd):
        super().prepare(runtime=runtime, instance=instance, output=output, cwd=cwd)
        self.bridge, self.gateway = sandbox_bridge(runtime, instance)

    def run(self, *, runtime, instance, output, cwd, goal):
        with model_proxy(instance, self.bridge, self.origin, self.gateway) as proxy:
            self._env.update(
                http_proxy=proxy,
                https_proxy=proxy,
                HTTP_PROXY=proxy,
                HTTPS_PROXY=proxy,
                no_proxy="localhost,127.0.0.1,::1",
                NO_PROXY="localhost,127.0.0.1,::1",
                ALL_PROXY="",
                all_proxy="",
                LITELLM_LOCAL_MODEL_COST_MAP="True",
            )
            return super().run(
                runtime=runtime, instance=instance, output=output, cwd=cwd, goal=goal
            )


class RestrictedMini(ew.MiniSweAgent):
    def _version_command(self):
        # Keep the SDK's PYTHONPATH, but don't let the task checkout shadow Mini's imports.
        python, *args = super()._version_command()
        return [python, "-P", *args]

    def prepare(self, *, runtime, instance, output, cwd):
        super().prepare(runtime=runtime, instance=instance, output=output, cwd=cwd)
        restrict_commands(runtime, instance, self._remote)
        # Keep the SDK's runner, dependency path, capture and credential redaction.
        # The official environment module must be imported from a root-owned directory.
        checked(runtime, instance, ["cp", PRIVATE + "/mini_swe.py", self._remote + "/mini_swe.py"])

    def _command(self, prompt, images):
        command = super()._command(prompt, images)
        index = command.index("--environment-class") + 1
        if command[index] != "local":
            raise RuntimeError("Unexpected Mini execution environment")
        command[index] = RESTRICTED
        return command


def adapt_agent_class(cls):
    from envweaver.agents.adapters._cli import CliAgent

    if not issubclass(cls, CliAgent):
        raise TypeError("FeatureBench isolation requires a sandbox CLI agent")
    base = RestrictedMini if cls is ew.MiniSweAgent else cls
    return type("Isolated" + cls.__name__, (ModelOnly, base), {"__module__": __name__})
