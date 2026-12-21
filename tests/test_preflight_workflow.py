"""Exercise the workflow's real run block, not a parallel client."""

import io
import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from urllib.request import HTTPSHandler, ProxyHandler, Request, build_opener
from urllib.response import addinfourl

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_PATH = ROOT / ".github" / "workflows" / "preflight.yml"
WORKFLOW = yaml.load(WORKFLOW_PATH.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
SETUP, INSTALL, PREFLIGHT_STEP = WORKFLOW["jobs"]["preflight"]["steps"]
SCRIPT = PREFLIGHT_STEP["run"]
FIXTURE = json.loads(
    (ROOT / "tests/fixtures/github-evaluation-audience.json").read_text(
        encoding="utf-8"
    )
)
EVENT, TENANT, PROJECT = FIXTURE["event"], FIXTURE["tenant_id"], FIXTURE["project_id"]
GITHUB_URL = "https://vstoken.actions.githubusercontent.com/_apis/oidc?api-version=2.0"
SECURITY_URL = f"https://security.pyrodit.com/api/evaluations/{PROJECT}/preflight"
GITHUB_CREDENTIAL = "synthetic-runner-credential"
HUB_KEY = "pyr_sk_synthetic-machine-key"
ID_TOKEN = "synthetic.test.jwt"
CHECK_ID = "0123456789abcdef" * 2
MEASURE = {"PYRODIT_MEASURE": "true"}
RECEIPT = {
    "check_id": CHECK_ID,
    "project_id": PROJECT,
    "base_sha": EVENT["base_sha"],
    "head_sha": EVENT["head_sha"],
    "evaluation_id": "pair_fixture",
    "baseline_run_id": "sr_fixture_a",
    "candidate_run_id": "sr_fixture_b",
}


def script_namespace():
    first, *lines, last = SCRIPT.splitlines()
    if first != "python3 -I - <<'PY'" or last != "PY":
        raise AssertionError("Test must execute the workflow's exact Python source")
    namespace = {"__name__": "workflow_under_test"}
    # Only the repository's own run block is executed. Events are data fixtures.
    exec(compile("\n".join(lines), str(WORKFLOW_PATH), "exec"), namespace)  # noqa: S102
    return namespace


class Response(io.BytesIO):
    def __init__(self, value, check_id=None):
        super().__init__(json.dumps(value).encode("utf-8"))
        self.status = 200
        self.headers = Message()
        if check_id is not None:
            self.headers["X-Evaluation-Check-Id"] = check_id


class Opener:
    def __init__(self, *responses):
        self.requests = []
        self.responses = iter(responses)

    def open(self, request, *, timeout):
        self.requests.append((request, timeout))
        response = next(self.responses)
        if isinstance(response, Exception):
            raise response
        return response


class SyntheticRedirects(HTTPSHandler):
    """Let urllib process real redirect responses with no network transport."""

    def __init__(self, code):
        self.code = code
        self.urls = []
        super().__init__()

    def https_open(self, request):
        self.urls.append(request.full_url)
        headers = Message()
        headers["Location"] = "https://external.invalid/"
        response = addinfourl(io.BytesIO(), headers, request.full_url, self.code)
        response.msg = "Redirect"
        return response


class PreflightWorkflowTest(unittest.TestCase):
    def setUp(self):
        self.namespace = script_namespace()
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.event_path = Path(directory) / "event.json"
        self.summary_path = Path(directory) / "summary.md"
        self.github_event = {
            "repository": {"id": int(EVENT["base_repository_id"])},
            "pull_request": {
                "number": EVENT["pull_request_number"],
                "base": {
                    "repo": {"id": int(EVENT["base_repository_id"])},
                    "sha": EVENT["base_sha"],
                },
                "head": {
                    "repo": {"id": int(EVENT["head_repository_id"])},
                    "sha": EVENT["head_sha"],
                },
            },
        }
        self.env = {
            **WORKFLOW["jobs"]["preflight"]["env"],
            "GITHUB_EVENT_NAME": "pull_request",
            "GITHUB_REF": "refs/pull/27/merge",
            "GITHUB_SHA": EVENT["merge_sha"],
            "GITHUB_EVENT_PATH": str(self.event_path),
            "GITHUB_STEP_SUMMARY": str(self.summary_path),
            "RUNNER_ENVIRONMENT": "github-hosted",
            "PYRODIT_TENANT_ID": TENANT,
            "PYRODIT_PROJECT_ID": PROJECT,
            "PYRODIT_HUB_MACHINE_KEY": HUB_KEY,
            "ACTIONS_ID_TOKEN_REQUEST_TOKEN": GITHUB_CREDENTIAL,
            "ACTIONS_ID_TOKEN_REQUEST_URL": GITHUB_URL,
        }
        self.result = {
            "check_id": CHECK_ID,
            "project_id": PROJECT,
            "base_sha": EVENT["base_sha"],
            "head_sha": EVENT["head_sha"],
            "status": "customer_declarations_matched",
            "execution_authorized": False,
        }

    def execute(self, opener, override=None):
        self.event_path.write_text(json.dumps(self.github_event), encoding="utf-8")
        with redirect_stdout(io.StringIO()) as log:
            status = self.namespace["main"](self.env | (override or {}), opener)
        output = log.getvalue()
        summary = self.summary_path.read_text(encoding="utf-8")
        self.assertTrue(summary.endswith(output))
        for secret in (GITHUB_CREDENTIAL, HUB_KEY, ID_TOKEN):
            self.assertNotIn(secret, output)
            self.assertNotIn(secret, summary)
        return status, output

    def test_job_boundary_and_fork_summary_shell(self):
        inputs = WORKFLOW["on"]["workflow_call"]["inputs"]
        self.assertEqual(set(inputs), {"project_id", "tenant_id", "measure"})
        self.assertEqual(inputs["measure"]["type"], "boolean")
        self.assertEqual(inputs["measure"]["default"], "false")
        self.assertEqual(
            PREFLIGHT_STEP["env"]["PYRODIT_MEASURE"], "${{ inputs.measure }}"
        )
        fork, request = WORKFLOW["jobs"]["fork"], WORKFLOW["jobs"]["preflight"]
        self.assertEqual(set(WORKFLOW["on"]), {"workflow_call"})
        self.assertEqual(WORKFLOW["permissions"], {})
        self.assertEqual(request["permissions"], {"id-token": "write"})
        self.assertNotIn("permissions", fork)
        for job in (fork, request):
            self.assertEqual(job["runs-on"], "ubuntu-24.04")
            self.assertIn("github.event_name == 'pull_request'", job["if"])
        self.assertEqual(len(fork["steps"]), 1)
        self.assertNotIn("uses", fork["steps"][0])
        self.assertIn("C0 preflight · check two version declarations", request["name"])
        for step in (SETUP, INSTALL):
            self.assertEqual(step["if"], "inputs.measure")
            self.assertNotIn("secrets.", str(step))
        self.assertRegex(SETUP["uses"], r"^actions/setup-python@[a-f0-9]{40}$")
        self.assertEqual(SETUP["with"]["python-version"], "3.13")
        self.assertNotIn("uses", PREFLIGHT_STEP)
        self.assertNotIn("${{", INSTALL["run"])
        self.assertIn("--require-hashes", INSTALL["run"])
        self.assertIn("--only-binary=:all:", INSTALL["run"])
        self.assertRegex(INSTALL["env"]["CLI_SHA256"], "^[a-f0-9]{64}$")
        for line in INSTALL["env"]["DEPENDENCIES"].splitlines():
            self.assertRegex(line, r"^[-a-z0-9]+==[\d.]+ --hash=sha256:[a-f0-9]{64}$")
        subprocess.run(["bash", "-n"], input=INSTALL["run"], text=True, check=True)
        repo_comparison = "github.event.pull_request.base.repo.id {} github.event.pull_request.head.repo.id"
        self.assertIn(repo_comparison.format("!="), fork["if"])
        self.assertIn(repo_comparison.format("=="), request["if"])
        self.assertNotIn("env", fork["steps"][0])
        self.assertNotIn("${{", SCRIPT)
        subprocess.run(
            ["bash", "-n"],
            input=SCRIPT,
            text=True,
            check=True,
        )
        subprocess.run(
            ["bash", "-eu", "-c", fork["steps"][0]["run"]],
            env={"GITHUB_STEP_SUMMARY": str(self.summary_path)},
            check=True,
        )
        self.assertEqual(
            self.summary_path.read_text(encoding="utf-8"),
            "Pyrodit C0: no call (fork PR).\n",
        )

    def test_audience_matches_hub_vector_and_binds_scope_and_event(self):
        audience = self.namespace["evaluation_audience"]
        self.assertEqual(audience(TENANT, PROJECT, EVENT), FIXTURE["audience"])
        self.assertNotEqual(audience("tnt_other", PROJECT, EVENT), FIXTURE["audience"])
        self.assertNotEqual(audience(TENANT, "proj_other", EVENT), FIXTURE["audience"])
        changed = EVENT | {"head_sha": "d" * 40}
        self.assertNotEqual(audience(TENANT, PROJECT, changed), FIXTURE["audience"])

    def test_fork_makes_no_call_even_if_a_key_was_supplied(self):
        self.github_event["pull_request"]["head"]["repo"]["id"] = 456
        for hub_key in (HUB_KEY, ""):
            with self.subTest(has_key=bool(hub_key)):
                opener = Opener()
                status, log = self.execute(opener, {"PYRODIT_HUB_MACHINE_KEY": hub_key})
                self.assertEqual(status, 0)
                self.assertIn("no call (fork PR)", log)
                self.assertEqual(opener.requests, [])

    def test_preflight_uses_one_post_and_binds_exact_typed_event(self):
        opener = Opener(Response({"value": ID_TOKEN}), Response(self.result, CHECK_ID))
        status, log = self.execute(opener)
        self.assertEqual(status, 0)
        (oidc, oidc_timeout), (security, security_timeout) = opener.requests
        self.assertEqual((oidc_timeout, security_timeout), (10, 10))
        self.assertEqual(oidc.get_method(), "GET")
        self.assertEqual(
            oidc.get_header("Authorization"), f"Bearer {GITHUB_CREDENTIAL}"
        )
        self.assertTrue(oidc.full_url.startswith(f"{GITHUB_URL}&audience="))
        self.assertEqual(
            parse_qs(urlsplit(oidc.full_url).query)["audience"], [FIXTURE["audience"]]
        )
        self.assertIsNone(oidc.data)
        self.assertIsNone(oidc.get_header("User-agent"))
        self.assertEqual(security.get_method(), "POST")
        self.assertEqual(security.full_url, SECURITY_URL)
        self.assertEqual(security.get_header("Authorization"), f"Bearer {HUB_KEY}")
        self.assertEqual(security.get_header("Content-type"), "application/json")
        self.assertEqual(security.get_header("User-agent"), "Pyrodit-Evaluation-Preflight/1.0")
        self.assertEqual(
            json.loads(security.data),
            {"tenant_id": TENANT, "github": {"id_token": ID_TOKEN, "event": EVENT}},
        )
        self.assertIn(CHECK_ID, log)
        self.assertIn(f"Base SHA: `{EVENT['base_sha']}`", log)
        self.assertIn(f"Head SHA: `{EVENT['head_sha']}`", log)
        self.assertIn("no evaluation launched", log)

    def test_measure_submits_once_and_only_passes_receipt_to_cli(self):
        self.namespace["require_cli"] = lambda _: None
        for code in (0, 1, 2):
            with self.subTest(code=code), patch("subprocess.run") as run:
                run.return_value = subprocess.CompletedProcess(
                    [], code, b"Masked report\n", HUB_KEY.encode()
                )
                opener = Opener(
                    Response({"value": ID_TOKEN}), Response(RECEIPT, CHECK_ID)
                )
                status, log = self.execute(opener, MEASURE)
                self.assertEqual(status, int(bool(code)))
                (oidc, oidc_timeout), (security, post_timeout) = opener.requests
                self.assertEqual((oidc_timeout, post_timeout), (10, 30))
                self.assertEqual(oidc.get_method(), "GET")
                self.assertEqual(
                    parse_qs(urlsplit(oidc.full_url).query)["audience"],
                    [FIXTURE["audience"]],
                )
                self.assertEqual(security.get_method(), "POST")
                self.assertEqual(
                    security.full_url,
                    f"https://security.pyrodit.com/api/evaluations/{PROJECT}/measurements",
                )
                self.assertEqual(
                    json.loads(security.data),
                    {
                        "tenant_id": TENANT,
                        "github": {"event": EVENT, "id_token": ID_TOKEN},
                    },
                )
                run.assert_called_once()
                argv = run.call_args.args[0]
                self.assertIn("--receipt-stdin", argv)
                self.assertNotIn("--definition", argv)
                self.assertNotIn(HUB_KEY, argv)
                self.assertEqual(argv[argv.index("--format") + 1], "summary")
                self.assertEqual(json.loads(run.call_args.kwargs["input"]), RECEIPT)
                self.assertEqual(
                    run.call_args.kwargs["env"], {"PYRODIT_EVALUATION_HUB_KEY": HUB_KEY}
                )
                self.assertIn(CHECK_ID, log)
                self.assertEqual("Masked report" in log, code != 2)

    def test_failed_measurement_never_starts_result_polling(self):
        self.namespace["require_cli"] = lambda _: None
        headers = Message()
        headers["X-Evaluation-Check-Id"] = CHECK_ID
        refusal = HTTPError(SECURITY_URL, 409, HUB_KEY, headers, io.BytesIO())
        opener = Opener(Response({"value": ID_TOKEN}), refusal)
        with patch("subprocess.run") as run:
            status, log = self.execute(opener, MEASURE)
            run.assert_not_called()
        self.assertEqual(status, 1)
        self.assertIn("Security measurement returned HTTP 409", log)
        self.assertIn(CHECK_ID, log)
        self.assertEqual(len(opener.requests), 2)

    def test_interrupted_report_does_not_resubmit_or_print_partial_data(self):
        self.namespace["require_cli"] = lambda _: None
        opener = Opener(Response({"value": ID_TOKEN}), Response(RECEIPT, CHECK_ID))
        error = subprocess.TimeoutExpired("report", 330, output=HUB_KEY.encode())
        with patch("subprocess.run", side_effect=error) as run:
            status, log = self.execute(opener, MEASURE)
            run.assert_called_once()
        self.assertEqual(status, 1)
        self.assertIn("the pair was not resubmitted", log)
        self.assertIn(CHECK_ID, log)
        self.assertEqual(len(opener.requests), 2)

    def test_no_network_for_missing_cli_bad_mode_or_measurement_fork(self):
        opener = Opener()
        with patch.dict("sys.modules", {"redteam_sdk": None}):
            self.assertEqual(self.execute(opener, MEASURE)[0], 1)
        with (
            patch.dict(
                "sys.modules",
                {
                    "redteam_sdk.evaluation": SimpleNamespace(
                        read_receipt=lambda: None
                    ),
                    "redteam_sdk.evaluation_cli": SimpleNamespace(main=lambda: 0),
                },
            ),
            patch.dict(self.namespace, {"version": lambda _: "0.3.0"}),
        ):
            self.assertEqual(self.execute(opener, MEASURE)[0], 1)
        self.assertEqual(self.execute(opener, {"PYRODIT_MEASURE": "yes"})[0], 1)
        self.github_event["pull_request"]["head"]["repo"]["id"] = 456
        self.assertEqual(self.execute(opener, MEASURE)[0], 0)
        self.assertFalse(opener.requests)

    def test_cli_receives_the_original_bytes_for_duplicate_detection(self):
        self.namespace["require_cli"] = lambda _: None
        raw = b'{"project_id":"another",' + json.dumps(RECEIPT).encode()[1:]
        response = Response(RECEIPT, CHECK_ID)
        response.write(raw)
        response.seek(0)
        with patch("subprocess.run") as run:
            run.return_value = subprocess.CompletedProcess([], 2, b"", b"")
            self.assertEqual(
                self.execute(Opener(Response({"value": ID_TOKEN}), response), MEASURE)[
                    0
                ],
                1,
            )
            self.assertEqual(run.call_args.kwargs["input"], raw)

    def test_mismatched_launch_never_reads_or_resubmits(self):
        self.namespace["require_cli"] = lambda _: None
        for key, value in (
            ("check_id", "a" * 32),
            ("project_id", "other"),
            ("base_sha", EVENT["head_sha"]),
            ("head_sha", EVENT["base_sha"]),
        ):
            with self.subTest(key=key), patch("subprocess.run") as run:
                opener = Opener(
                    Response({"value": ID_TOKEN}),
                    Response(RECEIPT | {key: value}, CHECK_ID),
                )
                self.assertEqual(self.execute(opener, MEASURE)[0], 1)
                self.assertEqual(len(opener.requests), 2)
                run.assert_not_called()

    def test_large_runner_credential_goes_only_to_github(self):
        marker = "synthetic-large-runner-credential"
        for length in (5000, 16384):
            with self.subTest(length=length):
                credential = marker.ljust(length, "x")
                opener = Opener(Response({"value": ID_TOKEN}), Response(self.result, CHECK_ID))
                status, log = self.execute(
                    opener, {"ACTIONS_ID_TOKEN_REQUEST_TOKEN": credential}
                )
                self.assertEqual(status, 0)
                oidc, security = [request for request, _ in opener.requests]
                self.assertEqual(oidc.get_header("Authorization"), f"Bearer {credential}")
                self.assertEqual(security.get_header("Authorization"), f"Bearer {HUB_KEY}")
                self.assertNotIn(marker.encode("ascii"), security.data)
                self.assertNotIn(marker, log)
                self.assertNotIn(marker, self.summary_path.read_text(encoding="utf-8"))

    def test_runner_credential_rejections_are_distinct_and_have_no_network(self):
        marker = "synthetic-invalid-runner-credential"
        cases = [
            ("", "GitHub runner OIDC credential is missing (0 characters). Check id-token: write."),
            (marker.ljust(16385, "x"), "GitHub runner OIDC credential: 16385 characters > 16384."),
        ]
        for invalid in (" ", ",", "\r", "\n", "\x7f", "\u00e9"):
            credential = marker + invalid
            cases.append((
                credential,
                "GitHub runner OIDC credential contains disallowed characters "
                f"({len(credential)} characters).",
            ))
        for credential, message in cases:
            with self.subTest(message=message):
                opener = Opener()
                status, log = self.execute(
                    opener, {"ACTIONS_ID_TOKEN_REQUEST_TOKEN": credential}
                )
                self.assertEqual(status, 1)
                self.assertEqual(log, f"Pyrodit C0: {message}\n")
                self.assertNotIn(marker, self.summary_path.read_text(encoding="utf-8"))
                self.assertEqual(opener.requests, [])

    def test_hub_key_limit_remains_4096(self):
        opener = Opener()
        status, log = self.execute(
            opener, {"PYRODIT_HUB_MACHINE_KEY": HUB_KEY.ljust(4097, "x")}
        )
        self.assertEqual(status, 1)
        self.assertIn("Configure the hub_machine_key secret", log)
        self.assertEqual(opener.requests, [])

    def test_invalid_context_or_missing_credentials_has_no_network(self):
        for override in (
            {"GITHUB_EVENT_NAME": "pull_request_target"},
            {"GITHUB_REF": "refs/pull/42/merge"},
            {"GITHUB_SHA": "not-a-sha"},
            {"RUNNER_ENVIRONMENT": "self-hosted"},
            {"PYRODIT_PROJECT_ID": "../wrong"},
            {"PYRODIT_HUB_MACHINE_KEY": ""},
            {"GITHUB_EVENT_PATH": ""},
        ):
            with self.subTest(override=override):
                opener = Opener()
                self.assertEqual(self.execute(opener, override)[0], 1)
                self.assertEqual(opener.requests, [])

    def test_wrong_event_repository_or_missing_head_has_no_network(self):
        self.github_event["repository"]["id"] = 456
        opener = Opener()
        self.assertEqual(self.execute(opener)[0], 1)
        self.github_event["pull_request"]["head"]["repo"] = None
        self.assertEqual(self.execute(opener)[0], 1)
        self.assertEqual(opener.requests, [])

    def test_untrusted_oidc_url_is_rejected_before_use(self):
        for url in (
            "https://vstoken.actions.githubusercontent.com.external.invalid",
            "http://vstoken.actions.githubusercontent.com/",
            "https://user@vstoken.actions.githubusercontent.com/",
            "https://vstoken.actions.githubusercontent.com:8443/",
            f"{GITHUB_URL}&audience=already-present",
        ):
            with self.subTest(url=url):
                opener = Opener()
                status, log = self.execute(
                    opener, {"ACTIONS_ID_TOKEN_REQUEST_URL": url}
                )
                self.assertEqual(status, 1)
                self.assertIn("Invalid GitHub runner OIDC endpoint", log)
                self.assertEqual(opener.requests, [])

    def test_invalid_or_oversize_oidc_token_only_reports_reason_and_bytes(self):
        for token, message in (
            (None, "GitHub did not return an OIDC token (0 token bytes)."),
            ("not-a-jwt", "GitHub OIDC token: 9 bytes; invalid JWT format."),
            ("\u00e9", "GitHub OIDC token: 2 bytes; invalid JWT format."),
            ("\ud800", "GitHub OIDC token: 3 bytes; invalid JWT format."),
            ("a." + "b" * 4093 + ".c", "GitHub OIDC token: 4097 bytes > 4096."),
        ):
            with self.subTest(message=message):
                opener = Opener(Response({"value": token}))
                status, log = self.execute(opener)
                self.assertEqual(status, 1)
                self.assertEqual(log, f"Pyrodit C0: {message}\n")
                self.assertEqual(len(opener.requests), 1)

    def test_security_body_limit_counts_serialized_bytes(self):
        envelope = {"tenant_id": TENANT, "github": {"id_token": "", "event": EVENT}}
        overhead = len(json.dumps(envelope, separators=(",", ":")).encode("ascii"))
        for size in (4096, 4097):
            with self.subTest(size=size):
                token = "a." + "b" * (size - overhead - 4) + ".c"
                opener = Opener(Response({"value": token}), Response(self.result, CHECK_ID))
                status, log = self.execute(opener)
                if size == 4096:
                    self.assertEqual(status, 0)
                    self.assertEqual(len(opener.requests), 2)
                    self.assertEqual(len(opener.requests[1][0].data), 4096)
                else:
                    self.assertEqual(status, 1)
                    self.assertEqual(
                        log,
                        "Pyrodit C0: Security preflight request: 4097 bytes > 4096. No POST was sent.\n",
                    )
                    self.assertEqual(len(opener.requests), 1)

    def test_unavailable_oidc_has_no_security_post(self):
        error = HTTPError(GITHUB_URL, 503, GITHUB_CREDENTIAL, Message(), io.BytesIO())
        opener = Opener(error)
        status, log = self.execute(opener)
        self.assertEqual(status, 1)
        self.assertEqual(len(opener.requests), 1)
        self.assertIn("GitHub OIDC returned HTTP 503", log)

    def test_http_rejections_do_not_retry_and_only_print_safe_correlation(self):
        for code in (403, 409, 429, 503):
            with self.subTest(code=code):
                headers = Message()
                if code != 429:
                    headers["X-Evaluation-Check-Id"] = CHECK_ID
                error = HTTPError(
                    SECURITY_URL,
                    code,
                    f"private detail {HUB_KEY}",
                    headers,
                    io.BytesIO(),
                )
                opener = Opener(Response({"value": ID_TOKEN}), error)
                status, log = self.execute(opener)
                self.assertEqual(status, 1)
                self.assertEqual(len(opener.requests), 2)
                self.assertIn(f"HTTP {code}", log)
                self.assertEqual(CHECK_ID in log, code != 429)
                self.assertNotIn("private detail", log)

    def test_partial_or_inconsistent_success_is_a_failure(self):
        for change, header in (
            ({"execution_authorized": True}, CHECK_ID),
            ({"execution_authorized": 0}, CHECK_ID),
            ({"head_sha": "d" * 40}, CHECK_ID),
            ({}, None),
        ):
            with self.subTest(change=change, header=header):
                opener = Opener(
                    Response({"value": ID_TOKEN}),
                    Response(self.result | change, header),
                )
                status, log = self.execute(opener)
                self.assertEqual(status, 1)
                self.assertNotIn("declarations matched", log)

    def test_ambiguous_check_id_and_oversize_response_are_rejected(self):
        ambiguous = Response(self.result, CHECK_ID)
        ambiguous.headers["X-Evaluation-Check-Id"] = "a" * 32
        oversize = Response(self.result | {"extra": " " * 16384}, CHECK_ID)
        for response in (ambiguous, oversize):
            with self.subTest(response=response):
                opener = Opener(Response({"value": ID_TOKEN}), response)
                self.assertEqual(self.execute(opener)[0], 1)
                self.assertEqual(len(opener.requests), 2)

    def test_http_client_refuses_redirects_in_both_methods(self):
        for method, code in (("GET", 302), ("POST", 307), ("POST", 303)):
            with self.subTest(method=method, code=code):
                handler = SyntheticRedirects(code)
                opener = build_opener(
                    ProxyHandler({}), self.namespace["NoRedirect"](), handler
                )
                request = Request(GITHUB_URL, method=method)
                with self.assertRaisesRegex(
                    self.namespace["PreflightError"], f"HTTP {code}"
                ):
                    self.namespace["request_json"](opener, request)
                self.assertEqual(handler.urls, [GITHUB_URL])


if __name__ == "__main__":
    unittest.main()
