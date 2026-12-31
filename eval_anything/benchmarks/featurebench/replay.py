"""Only the solver's Git diff crosses into the clean verifier."""

import base64
from pathlib import Path
from tempfile import TemporaryDirectory

import envweaver as ew
from envweaver.errors import VerifierError

# Capture committed, staged and untracked text changes against the initial commit.
# The encoded data crosses runtime.exec without UTF-8 loss or shell interpolation.
CAPTURE = r"""
set -euo pipefail
# Never execute Git in a solver-controlled working tree as a more privileged user.
if [ "$(id -u)" = 0 ] && id fbagent >/dev/null 2>&1; then
    exec setpriv --reuid=fbagent --regid=fbagent --init-groups --no-new-privs \
        env -i HOME=/home/fbagent PATH=/usr/bin:/bin bash -c "$BASH_EXECUTION_STRING"
fi
base=$(git rev-parse --verify 'refs/featurebench/base^{commit}')
find . -mindepth 2 -type d -name .git -prune -exec rm -rf -- {} +
git add -A
git diff --cached --numstat -z --no-renames "$base" |
while IFS= read -r -d '' record; do
    if [[ $record == $'-\t-\t'* ]]; then
        git reset -q "$base" -- "${record:4}"
    fi
done
git diff --no-ext-diff --no-color --cached "$base" | base64 -w0
"""


class PatchVerifier(ew.Verifier):
    def __init__(self, verifier, destination):
        super().__init__(verifier.entry, runtime=verifier.runtime, timeout=verifier.timeout)
        self.destination = destination

    def run(self, verifier_instance, *, task_instance=None, files=None, env=None):
        code, text, error = self.runtime.exec(
            instance=task_instance, command=["bash", "-c", CAPTURE], cwd="/testbed", timeout=120
        )
        if code:
            raise VerifierError(f"Failed to capture FeatureBench patch: {error[-1500:]}")
        patch = base64.b64decode(text, validate=True)
        self.destination.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=self.destination.parent) as temp:
            path = Path(temp) / "candidate.diff"
            path.write_bytes(patch)
            path.replace(self.destination)
        # No relay back to the agent while the submitted code is being tested.
        isolated = ew.Verifier(
            self.entry, runtime=self.runtime, timeout=self.timeout, requires_task_instance=False
        )
        return isolated.run(
            verifier_instance,
            files=[*(files or []), {"source": self.destination, "target": "candidate.diff"}],
            env=env,
        )
