"""Run the workflow's own shell blocks. The client has its tests where it is built."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = yaml.load(
    (ROOT / ".github/workflows/preflight.yml").read_text(encoding="utf-8"),
    Loader=yaml.BaseLoader,
)
FORK, REQUEST = WORKFLOW["jobs"]["fork"], WORKFLOW["jobs"]["preflight"]
SETUP, INSTALL, COMMAND = REQUEST["steps"]
HUB_KEY = "pyr_sk_synthetic-machine-key"
VERSION = INSTALL["env"]["CLIENT_VERSION"]

# Stands in for python3 and for the client. It writes down how it was called.
RECORDER = f"""#!{sys.executable}
import json, os, shutil, sys
from pathlib import Path
call = {{"argv": sys.argv[1:], "stdin": sys.stdin.read(), "env": dict(os.environ)}}
with open(os.environ["RECORD"], "a", encoding="utf-8") as record:
    record.write(json.dumps(call) + "\\n")
if sys.argv[1:-1] == ["-I", "-m", "venv"]:
    interpreter = Path(sys.argv[-1]) / "bin/python"
    interpreter.parent.mkdir(parents=True)
    shutil.copy(__file__, interpreter)
sys.exit(int(os.environ.get("EXIT", "0")))
"""


def command_env(*, measure):
    """The values GitHub puts in place of the expressions. A new one fails here."""
    values = {
        "${{ inputs.measure && '--measure' || '' }}": "--measure" if measure else "",
        "${{ inputs.tenant_id }}": "tnt_fixture",
        "${{ inputs.project_id }}": "proj_fixture",
        "${{ secrets.hub_machine_key }}": HUB_KEY,
    }
    return {name: values[value] for name, value in COMMAND["env"].items()}


class WorkflowTest(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.summary = self.temp / "summary.md"
        self.path_file = self.temp / "path"
        self.env = {
            "PATH": f"{self.temp / 'bin'}:/usr/bin:/bin",
            "HOME": str(self.temp),
            "RECORD": str(self.temp / "record"),
            "RUNNER_TEMP": str(self.temp),
            "GITHUB_PATH": str(self.path_file),
            "GITHUB_STEP_SUMMARY": str(self.summary),
        }

    def stand_in(self, name):
        program = self.temp / "bin" / name
        program.parent.mkdir(exist_ok=True)
        program.write_text(RECORDER, encoding="utf-8")
        program.chmod(0o755)

    def run_block(self, step, env=None):
        """What `shell: bash` does on a runner."""
        self.assertEqual(step["shell"], "bash")
        return subprocess.run(
            ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", step["run"]],
            env=self.env | (env or {}),
            cwd=self.temp,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
        )

    def calls(self):
        record = Path(self.env["RECORD"]).read_text(encoding="utf-8")
        return [json.loads(line) for line in record.splitlines()]

    def test_callers_keep_their_interface(self):
        self.assertEqual(set(WORKFLOW["on"]), {"workflow_call"})
        call = WORKFLOW["on"]["workflow_call"]
        self.assertEqual(set(call["inputs"]), {"project_id", "tenant_id", "measure"})
        self.assertEqual(call["inputs"]["measure"]["type"], "boolean")
        self.assertEqual(call["inputs"]["measure"]["default"], "false")
        self.assertEqual(set(call["secrets"]), {"hub_machine_key"})
        # Repositories require these checks by name.
        self.assertEqual(FORK["name"], "C0 preflight · fork PR")
        self.assertEqual(
            REQUEST["name"],
            "${{ inputs.measure && 'PRIF quality · report only' || "
            "'C0 preflight · check two version declarations' }}",
        )

    def test_only_a_pull_request_of_the_same_repository_gets_an_identity(self):
        self.assertEqual(WORKFLOW["permissions"], {})
        self.assertEqual(REQUEST["permissions"], {"id-token": "write"})
        self.assertNotIn("permissions", FORK)
        repositories = (
            "github.event.pull_request.base.repo.id {} "
            "github.event.pull_request.head.repo.id"
        )
        for job, comparison in ((FORK, "!="), (REQUEST, "==")):
            self.assertEqual(job["runs-on"], "ubuntu-24.04")
            self.assertIn("github.event_name == 'pull_request'", job["if"])
            self.assertIn(repositories.format(comparison), job["if"])

    def test_a_fork_is_recorded_without_a_call(self):
        (step,) = FORK["steps"]
        self.assertNotIn("uses", step)
        self.assertNotIn("env", step)
        self.assertEqual(self.run_block(step).returncode, 0)
        self.assertEqual(
            self.summary.read_text(encoding="utf-8"), "Pyrodit C0: no call (fork PR).\n"
        )

    def test_inputs_reach_a_shell_only_as_variables_and_the_key_only_the_client(self):
        for step in (*FORK["steps"], INSTALL, COMMAND):
            self.assertNotIn("${{", step["run"])
        for step in (*FORK["steps"], SETUP, INSTALL):
            self.assertNotIn("${{", str(step))
        self.assertRegex(SETUP["uses"], r"^actions/setup-python@[a-f0-9]{40}$")
        self.assertNotIn("uses", INSTALL)
        self.assertNotIn("uses", COMMAND)

    def test_install_asks_for_exactly_the_pinned_files(self):
        self.stand_in("python3")
        done = self.run_block(INSTALL, INSTALL["env"])
        self.assertEqual(done.returncode, 0, done.stderr)
        venv, install, check = self.calls()
        self.assertEqual(venv["argv"][:3], ["-I", "-m", "venv"])
        for option in ("--isolated", "--require-hashes", "--only-binary=:all:"):
            self.assertIn(option, install["argv"])
        self.assertEqual(install["argv"][-2:], ["-r", "/dev/stdin"])
        client, *dependencies = install["stdin"].split("\n")
        self.assertRegex(
            client,
            r"^pyrodit-evaluation-cli @ https://github\.com/pyrodit/"
            r"security-evaluation-workflows/releases/download/"
            rf"cli-v{VERSION}/pyrodit_evaluation_cli-{VERSION}-py3-none-any\.whl "
            r"--hash=sha256:[a-f0-9]{64}$",
        )
        for line in filter(None, dependencies):
            self.assertRegex(line, r"^[-a-z0-9]+==[\d.]+ --hash=sha256:[a-f0-9]{64}$")
        self.assertEqual(check["argv"], ["-I", "-m", "pip", "--isolated", "check"])
        self.assertEqual(
            self.path_file.read_text(encoding="utf-8"),
            f"{self.temp / 'pyrodit-evaluation' / 'bin'}\n",
        )

    def test_a_failed_install_ends_the_job(self):
        self.stand_in("python3")
        self.assertNotEqual(
            self.run_block(INSTALL, INSTALL["env"] | {"EXIT": "1"}).returncode, 0
        )
        self.assertFalse(self.path_file.exists())

    def test_the_client_is_called_once_and_never_sees_the_key_as_an_option(self):
        self.stand_in("pyrodit-evaluation")
        for measure in (False, True):
            with self.subTest(measure=measure):
                Path(self.env["RECORD"]).unlink(missing_ok=True)
                self.run_block(COMMAND, command_env(measure=measure))
                (call,) = self.calls()
                self.assertEqual(
                    call["argv"],
                    [
                        "github",
                        "--origin",
                        "https://security.pyrodit.com",
                        "--tenant=tnt_fixture",
                        "--project=proj_fixture",
                        *(["--measure"] if measure else []),
                    ],
                )
                self.assertEqual(call["env"]["PYRODIT_EVALUATION_HUB_KEY"], HUB_KEY)

    def test_an_input_cannot_become_an_option_or_a_command(self):
        self.stand_in("pyrodit-evaluation")
        odd = {"TENANT_ID": "--measure", "PROJECT_ID": "a b; $(touch x) `touch x`"}
        self.run_block(COMMAND, command_env(measure=False) | odd)
        (call,) = self.calls()
        self.assertEqual(
            call["argv"][-2:],
            [f"--tenant={odd['TENANT_ID']}", f"--project={odd['PROJECT_ID']}"],
        )
        self.assertFalse((self.temp / "x").exists())

    def test_the_exit_code_of_the_client_is_the_result_of_the_job(self):
        self.stand_in("pyrodit-evaluation")
        for code in range(4):
            with self.subTest(code=code):
                env = command_env(measure=True) | {"EXIT": str(code)}
                self.assertEqual(self.run_block(COMMAND, env).returncode, code)

    @unittest.skipUnless(
        os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted",
        "the packages are pinned for the runner of the workflow",
    )
    def test_the_published_client_installs_and_takes_these_options(self):
        env = {"PATH": os.environ["PATH"]}
        done = self.run_block(INSTALL, INSTALL["env"] | env)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        client = self.path_file.read_text(encoding="utf-8").strip()
        # Without the event of a pull request the client refuses before any request.
        done = self.run_block(
            COMMAND, command_env(measure=True) | {"PATH": f"{client}:/usr/bin:/bin"}
        )
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertIn("github_event_invalid", self.summary.read_text(encoding="utf-8"))
        self.assertNotIn(HUB_KEY, done.stdout + done.stderr)


if __name__ == "__main__":
    unittest.main()
