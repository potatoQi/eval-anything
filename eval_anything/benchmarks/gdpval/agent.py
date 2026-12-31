from pathlib import Path

from envweaver import StirrupAgent as NativeStirrupAgent

from ..session import start_model_session


class StirrupAgent(NativeStirrupAgent):
    def _identity(self):
        # The gateway gets a new token and port on every resume.
        identity = super()._identity()
        for name in ("GDPVAL_WEB_TOKEN", "GDPVAL_WEB_URL"):
            identity["config"]["env"].pop(name, None)
        return identity

    def prepare(self, *, runtime, instance, output, cwd):
        super().prepare(runtime=runtime, instance=instance, output=output, cwd=cwd)
        runtime.upload(
            instance=instance,
            source=Path(__file__).parent / "assets/web_tools.py",
            target=f"{self._remote}/web_tools.py",
        )

    def _command(self, prompt, images):
        # Eval creates a separate agent for each attempt. Stirrup reuses these
        # client settings for every model call in that attempt.
        options = self._config["client_kwargs"] or {}
        headers = (options.pop("headers", None) or {}) | (options.get("extra_headers") or {})
        options["extra_headers"] = {k: v for k, v in headers.items() if k.lower() != "x-session-id"}
        session = start_model_session(self._output)
        options["extra_headers"]["X-Session-Id"] = session
        self._env["GDPVAL_WEB_SESSION"] = session
        self._config["client_kwargs"] = options
        command = super()._command(prompt, images)
        if command[1] != self._remote + "/stirrup_runner.py":
            raise RuntimeError("Unexpected EnvWeaver Stirrup entry point")
        command[1] = self._remote + "/web_tools.py"
        return command
