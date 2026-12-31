import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call

import envweaver as ew

from eval_anything.benchmarks.terminal import TerminalBench
from eval_anything.benchmarks.terminal.dependencies import (
    INSTALL_UV,
    check_dependencies,
    dependency_commands,
)
from eval_anything.benchmarks.terminal.preparation import OFFLINE_WHEELS
from eval_anything.preflight import probe


class SourcesTests(unittest.TestCase):
    def rewrite(self, source, suffix="list", mirror="https://mirror.example"):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        apt = temp / "apt"
        (apt / "apt.conf.d").mkdir(parents=True)
        (apt / "sources.list.d").mkdir()
        path = apt / "sources.list.d" / ("debian." + suffix)
        path.write_text(source)
        cmd = TerminalBench(apt_mirror=mirror).network_command.copy()
        cmd[2] = (
            cmd[2]
            .replace("/etc/apt", str(apt))
            .replace("/etc/ssl/certs/ca-certificates.crt", str(path))
        )
        subprocess.run(cmd, check=True)
        first = path.read_text()
        subprocess.run(cmd, check=True)
        self.assertEqual(path.read_text(), first)
        return first

    def test_archive_routing_is_specific_to_repo_and_suite(self):
        before = """# deb http://deb.debian.org/debian-security bullseye-security main
deb [arch=amd64 signed-by=/keys/debian.gpg] http://security.debian.org/debian-security/ bullseye-security main
deb http://deb.debian.org/debian bullseye main
deb-src https://deb.debian.org/debian-security bookworm-security main
deb https://packages.example/debian-security bullseye-security main
deb http://archive.ubuntu.com/ubuntu noble main
"""
        actual = self.rewrite(before)
        self.assertIn(
            "signed-by=/keys/debian.gpg] https://archive.debian.org/debian-security bullseye-security main",
            actual,
        )
        self.assertIn("deb https://mirror.example/debian bullseye main", actual)
        self.assertIn(
            "deb-src https://mirror.example/debian-security bookworm-security main", actual
        )
        self.assertIn("deb https://mirror.example/ubuntu noble main", actual)
        self.assertIn(before.splitlines()[0], actual)
        self.assertIn(before.splitlines()[4], actual)

    def test_mixed_deb822_suites_keep_trust_and_components(self):
        actual = self.rewrite(
            """Types: deb deb-src
URIs: https://deb.debian.org/debian-security
Suites: bullseye-security
 bookworm-security
Components: main contrib
Signed-By: /keys/debian.gpg

Enabled: no
Types: deb
URIs: http://deb.debian.org/debian
Suites: buster
Components: main
""",
            "sources",
        )
        self.assertIn(
            "URIs: https://archive.debian.org/debian-security\nSuites: bullseye-security", actual
        )
        self.assertIn(
            "URIs: https://mirror.example/debian-security\nSuites: bookworm-security", actual
        )
        self.assertEqual(actual.count("Components: main contrib\nSigned-By: /keys/debian.gpg"), 2)
        self.assertIn("URIs: http://deb.debian.org/debian\nSuites: buster", actual)
        self.assertNotIn("Trusted: yes", actual)

    def test_archive_does_not_require_an_explicit_mirror(self):
        actual = self.rewrite(
            """deb http://deb.debian.org/debian buster main
deb http://security.debian.org/debian-security buster/updates main
deb http://deb.debian.org/debian bookworm main
""",
            mirror=None,
        )
        self.assertIn("https://archive.debian.org/debian buster main", actual)
        self.assertIn("https://archive.debian.org/debian-security buster/updates main", actual)
        self.assertIn("http://deb.debian.org/debian bookworm main", actual)


class DependencyTests(unittest.TestCase):
    uvx = "uvx -p 3.13 -w pytest==8.4.1 pytest --ctrf /logs/report.json /tests/test.py"

    def test_rebuild_only_dependency_steps(self):
        script = f"""apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y expect curl
{INSTALL_UV}
make all
{self.uvx}
echo 1 > /logs/reward.txt
"""
        steps = dependency_commands(script, {})
        self.assertIn("apt-get install -y expect curl", steps[1])
        self.assertIn(INSTALL_UV, steps)
        self.assertEqual(steps[-1], "uvx -p 3.13 -w pytest==8.4.1 pytest --version")
        for forbidden in ("make all", "/tests/", "reward.txt", "--ctrf"):
            self.assertNotIn(forbidden, " ".join(steps))
        prepared = {
            "prepared_grader": "export " + OFFLINE_WHEELS + "\n" + self.uvx,
            "prepared_index": "https://example.org/simple",
        }
        (offline,) = dependency_commands(script, prepared)
        self.assertIn("UV_OFFLINE=1", offline)
        self.assertIn(OFFLINE_WHEELS, offline)
        self.assertNotIn("apt-get", offline)

    def test_unexpected_installer_arguments_fail_closed(self):
        for bad in [
            "apt-get install -y curl; id",
            "pip install pytest==8.4.1 --target ./data",
            "uvx --index pytest --ctrf /out",
            "uvx -p 3.13 -w $(id) pytest --ctrf /out",
        ]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                dependency_commands(bad + "\npytest --ctrf /out", {})

    def test_dependency_failure_reports_error_and_releases_both_containers(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "tests").mkdir()
        (root / "tests/test.sh").write_text(
            "pip install pytest==8.4.2\npytest --ctrf /logs/report /tests/test.py"
        )
        (root / "settings.json").write_text(json.dumps({"timeout": 99}))
        runtime = Mock()
        runtime.start.side_effect = ["sandbox", "verifier"]
        runtime.exec.return_value = (1, "", "missing wheel")
        ref = ew.RuntimeRef("docker", "image")
        task = SimpleNamespace(
            task_runtime_ref=ref,
            verifier_runtime_ref=ref,
            context=[],
            setup=None,
            cwd="/work",
            verifier=SimpleNamespace(runtime=runtime, entry=root / "run.py"),
        )
        with self.assertRaisesRegex(ValueError, "missing wheel"):
            probe(task, ew.EvalConfig(), check_dependencies)
        self.assertEqual(runtime.close.call_args_list, [call("verifier"), call("sandbox")])
        runtime.exec.assert_called_once()
        options = runtime.exec.call_args.kwargs
        self.assertEqual(options["instance"], "sandbox")
        self.assertEqual(options["timeout"], 99)
        self.assertIn("pip install pytest==8.4.2\npytest --version", options["command"][2])
