import copy
import json
from datetime import datetime
from pathlib import Path
import subprocess
import sys

import pytest
from jsonschema import Draft202012Validator, FormatChecker
import yaml

from tools import brand_kit_ci_failure_watch
from tools import ci_failure_watch_report
from tools import release_publish


ROOT = Path(__file__).resolve().parent
FIXTURE_ROOT = ROOT / "tests/fixtures/ci-failure-watch"
REPORT_SCHEMA_PATH = ROOT / "ci-failure-watch-report.schema.json"
ATTESTATION_SCHEMA_PATH = ROOT / "ci-attestations.schema.json"


def _fixture(name):
    return json.loads((FIXTURE_ROOT / name).read_text(encoding="utf-8"))


@pytest.fixture(autouse=True)
def configured_evidence_endpoint(monkeypatch):
    """Use an explicit test endpoint for retained retired-watcher contracts."""
    run_watch = brand_kit_ci_failure_watch.run_watch

    def configured_run_watch(token, **kwargs):
        kwargs.setdefault("evidence_api_url", "https://argo.example")
        return run_watch(token, **kwargs)

    monkeypatch.setattr(brand_kit_ci_failure_watch, "run_watch", configured_run_watch)


@pytest.fixture(scope="module")
def report_validator():
    schema = _fixture_schema(REPORT_SCHEMA_PATH)
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema, format_checker=FormatChecker())


@pytest.fixture(scope="module")
def attestations_validator():
    schema = _fixture_schema(ATTESTATION_SCHEMA_PATH)
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema, format_checker=FormatChecker())


def _fixture_schema(path):
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    "name",
    (
        "pass-report.json",
        "fail-report.json",
        "incomplete-pagination-report.json",
        "preflight-error-report.json",
    ),
)
def test_versioned_report_fixtures_satisfy_json_schema_and_runtime_contract(
    name, report_validator
):
    report = _fixture(name)
    assert list(report_validator.iter_errors(report)) == []
    assert ci_failure_watch_report.validate_report(report) is report


def test_older_v1_report_without_count_cap_metadata_remains_readable(report_validator):
    report = _fixture("pass-report.json")
    del report["cutoff"]["argo_failed_workflow_limit"]
    del report["cutoff"]["argo_errored_workflow_limit"]

    assert list(report_validator.iter_errors(report)) == []
    assert ci_failure_watch_report.validate_report(report) is report


def test_durable_attestation_fixture_satisfies_both_contracts(attestations_validator):
    document = _fixture("attestations.json")
    assert list(attestations_validator.iter_errors(document)) == []
    assert ci_failure_watch_report.validate_attestations(document) is document


@pytest.mark.parametrize(
    "mutate",
    (
        lambda document: document.pop("schema"),
        lambda document: document.pop("watcher_workflow_uid"),
        lambda document: document.pop("attestations"),
        lambda document: document.update(unexpected=True),
        lambda document: document["attestations"][0].pop("finished_at"),
        lambda document: document["attestations"][0].update(
            finished_at="2026-09-27T12:45:00+00:00"
        ),
        lambda document: document["attestations"][0].update(unexpected=True),
    ),
)
def test_durable_attestation_schema_rejects_missing_unknown_and_non_utc_fields(
    mutate, attestations_validator
):
    document = _fixture("attestations.json")
    mutate(document)

    assert list(attestations_validator.iter_errors(document))
    with pytest.raises(ci_failure_watch_report.ReportContractError):
        ci_failure_watch_report.validate_attestations(document)


@pytest.mark.parametrize("field", ("schema", "watcher_workflow_uid", "observed_at", "cutoff"))
def test_report_schema_requires_attestation_linkage_and_window_metadata(
    field, report_validator
):
    report = _fixture("pass-report.json")
    report.pop(field)

    assert list(report_validator.iter_errors(report))
    with pytest.raises(ci_failure_watch_report.ReportContractError):
        ci_failure_watch_report.validate_report(report)


@pytest.mark.parametrize(
    "mutate",
    (
        lambda report: report["cutoff"].pop("at"),
        lambda report: report["cutoff"].update(lookback_minutes=119),
        lambda report: report["cutoff"].update(argo_failure_retention_seconds=7199),
        lambda report: report["cutoff"].update(argo_failed_workflow_limit=19),
        lambda report: report["cutoff"].update(argo_errored_workflow_limit=9),
        lambda report: report["cutoff"].update(at="2026-09-27T11:00:00+00:00"),
        lambda report: report.update(observed_at="2026-09-27T13:00:00+00:00"),
    ),
)
def test_report_schema_rejects_unsafe_or_non_utc_window_metadata(mutate, report_validator):
    report = _fixture("pass-report.json")
    mutate(report)

    assert list(report_validator.iter_errors(report))
    with pytest.raises(ci_failure_watch_report.ReportContractError):
        ci_failure_watch_report.validate_report(report)


def test_watcher_accepts_an_attestation_at_the_inclusive_cutoff(report_validator):
    observed_at = datetime.fromisoformat("2026-09-27T13:00:00+00:00")
    report = brand_kit_ci_failure_watch.run_watch(
        "watcher-token",
        now=observed_at,
        request=lambda *args, **kwargs: {
            "items": [
                {
                    "metadata": {
                        "name": "brand-kit-ci-at-cutoff",
                        "uid": "uid-brand-kit-ci-at-cutoff",
                    },
                    "status": {
                        "phase": "Succeeded",
                        "finishedAt": "2026-09-27T11:00:00Z",
                        "outputs": {
                            "parameters": [{"name": "commit", "value": "a" * 40}]
                        },
                    },
                }
            ]
        },
    )

    assert report["cutoff"] == {
        "at": "2026-09-27T11:00:00Z",
        "lookback_minutes": 120,
        "argo_failure_retention_seconds": 7200,
        "argo_failed_workflow_limit": 20,
        "argo_errored_workflow_limit": 10,
    }
    assert len(report["attestations"]) == 1
    assert list(report_validator.iter_errors(report)) == []
    assert ci_failure_watch_report.validate_report(report) is report


def test_attestation_writer_binds_the_envelope_to_the_producing_watcher(tmp_path):
    report = _fixture("pass-report.json")
    watcher_uid = "watcher-producing-workflow"
    report["watcher_workflow_uid"] = watcher_uid
    report["attestations_url"] = ci_failure_watch_report.attestation_url(watcher_uid)
    path = tmp_path / "attestations.json"

    brand_kit_ci_failure_watch.write_attestations(
        report, path, watcher_workflow_uid=watcher_uid
    )
    document = json.loads(path.read_text(encoding="utf-8"))
    assert document["watcher_workflow_uid"] == watcher_uid
    with pytest.raises(release_publish.ReleaseError, match="producing workflow"):
        brand_kit_ci_failure_watch.write_attestations(
            report, path, watcher_workflow_uid="another-watcher"
        )


@pytest.mark.parametrize(
    ("mutate", "reason", "schema_rejects"),
    (
        (
            lambda report: report["failures"].append(
                copy.deepcopy(_fixture("fail-report.json")["failures"][0])
            ),
            "discard partial evidence",
            True,
        ),
        (
            lambda report: report.update(
                cutoff={**report["cutoff"], "at": "2026-09-27T10:59:00Z"}
            ),
            "cutoff.at must match",
            False,
        ),
        (
            lambda report: report.update(
                attestations_url=report["attestations_url"] + "?token=unsafe"
            ),
            "attestations_url",
            True,
        ),
        (
            lambda report: report.update(
                observed_at="2026-09-27T13:00:00+00:00"
            ),
            "UTC ISO-8601",
            True,
        ),
    ),
)
def test_incomplete_or_misleading_results_fail_closed(
    mutate, reason, schema_rejects, report_validator
):
    report = _fixture("incomplete-pagination-report.json")
    mutate(report)

    with pytest.raises(ci_failure_watch_report.ReportContractError, match=reason):
        ci_failure_watch_report.validate_report(report)
    assert bool(list(report_validator.iter_errors(report))) is schema_rejects


@pytest.mark.parametrize(
    "mutate",
    (
        lambda document: document.update(watcher_workflow_uid=""),
        lambda document: document["attestations"][0].update(phase="Failed"),
        lambda document: document["attestations"][0].update(
            finished_at="2026-09-27T12:45:00"
        ),
        lambda document: document["attestations"][0].update(unexpected=True),
    ),
)
def test_malformed_attestation_fixtures_are_rejected(mutate, attestations_validator):
    document = _fixture("attestations.json")
    mutate(document)

    with pytest.raises(ci_failure_watch_report.ReportContractError):
        ci_failure_watch_report.validate_attestations(document)
    assert list(attestations_validator.iter_errors(document))


def test_report_writer_refuses_an_invalid_partial_snapshot(tmp_path):
    report = _fixture("incomplete-pagination-report.json")
    report["attestations"].append(_fixture("attestations.json")["attestations"][0])
    path = tmp_path / "report.json"

    with pytest.raises(ci_failure_watch_report.ReportContractError):
        brand_kit_ci_failure_watch.write_report(report, path)
    assert not path.exists()


def test_preupload_validator_checks_both_files_and_fails_closed(tmp_path):
    report_path = tmp_path / "report.json"
    attestations_path = tmp_path / "attestations.json"
    report_path.write_text(json.dumps(_fixture("pass-report.json")), encoding="utf-8")
    attestations_path.write_text(json.dumps(_fixture("attestations.json")), encoding="utf-8")

    valid = subprocess.run(
        [
            sys.executable,
            str(ROOT / "tools/validate_ci_failure_watch_artifacts.py"),
            "--report",
            str(report_path),
            "--attestations",
            str(attestations_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert valid.returncode == 0, valid.stderr

    report_path.write_text(
        json.dumps(_fixture("incomplete-pagination-report.json") | {"complete": True}),
        encoding="utf-8",
    )
    invalid = subprocess.run(
        [
            sys.executable,
            str(ROOT / "tools/validate_ci_failure_watch_artifacts.py"),
            "--report",
            str(report_path),
            "--attestations",
            str(attestations_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert invalid.returncode == 1
    assert "complete must match" in invalid.stderr


def test_main_persists_incomplete_pagination_without_partial_results(
    tmp_path, monkeypatch, capsys, report_validator, attestations_validator
):
    report_path = tmp_path / "report.json"
    attestations_path = tmp_path / "attestations.json"
    token = "watcher-pagination-token"
    pages = iter(
        [
            {
                "items": [
                    {
                        "metadata": {
                            "name": "brand-kit-ci-failed",
                            "uid": "uid-brand-kit-ci-failed",
                            "creationTimestamp": "2026-09-27T12:30:00Z",
                        },
                        "status": {"phase": "Failed", "finishedAt": "2026-09-27T12:45:00Z"},
                    }
                ],
                "metadata": {"continue": "next-page"},
            },
            {"metadata": {"continue": "must-not-be-followed"}},
        ]
    )
    real_run_watch = brand_kit_ci_failure_watch.run_watch

    def request(*args, **kwargs):
        return next(pages)

    def run_watch(token_arg, **kwargs):
        kwargs["request"] = request
        return real_run_watch(token_arg, **kwargs)

    service_account_dir = tmp_path / "serviceaccount"
    service_account_dir.mkdir()
    (service_account_dir / "token").write_text(token, encoding="utf-8")
    monkeypatch.setattr(
        brand_kit_ci_failure_watch.kubernetes_api,
        "DEFAULT_SERVICE_ACCOUNT_DIR",
        service_account_dir,
    )
    monkeypatch.setattr(
        brand_kit_ci_failure_watch.kubernetes_api,
        "request_function",
        lambda directory=None: request,
    )
    monkeypatch.setattr(brand_kit_ci_failure_watch, "run_watch", run_watch)
    exit_code = brand_kit_ci_failure_watch.main(
        [
            "--report",
            str(report_path),
            "--attestations",
            str(attestations_path),
            "--watcher-workflow-uid",
            "watcher-incomplete-case",
        ]
    )
    report = json.loads(report_path.read_text(encoding="utf-8"))
    attestations = json.loads(attestations_path.read_text(encoding="utf-8"))
    capsys.readouterr()

    assert exit_code == 2
    assert report["status"] == "incomplete"
    assert report["pagination"] == {
        "status": "incomplete",
        "pages_read": 1,
        "error": {"code": "missing_items", "page": 2},
    }
    assert report["failures"] == []
    assert report["attestations"] == []
    assert list(report_validator.iter_errors(report)) == []
    assert list(attestations_validator.iter_errors(attestations)) == []
    assert ci_failure_watch_report.validate_report(report) is report
    assert ci_failure_watch_report.validate_attestations(attestations) is attestations


def test_workflow_preflight_fallback_is_a_valid_error_artifact(tmp_path):
    workflow = yaml.safe_load(
        (ROOT / "automation/brand-kit-ci-failure-watch-workflowtemplate.yml").read_text(
            encoding="utf-8"
        )
    )
    script = workflow["spec"]["templates"][0]["container"]["args"][0]
    start = script.index("write_fallback_evidence() {")
    stop = script.index("\nwrite_fallback_evidence \\", start)
    function = script[start:stop].replace("{{workflow.uid}}", "fallback-watcher-uid")
    report_path = tmp_path / "fallback-report.json"
    attestations_path = tmp_path / "fallback-attestations.json"
    result = subprocess.run(
        [
            "bash",
            "-c",
            "set -euo pipefail\n"
            + function
            + "\nwrite_fallback_evidence \"$1\" \"$2\" \"setup failed\"\n",
            "fallback-test",
            str(report_path),
            str(attestations_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    report = json.loads(report_path.read_text(encoding="utf-8"))
    attestations = json.loads(attestations_path.read_text(encoding="utf-8"))
    assert ci_failure_watch_report.validate_report(report) is report
    assert ci_failure_watch_report.validate_attestations(attestations) is attestations


def test_watcher_success_and_failure_results_match_the_report_schema(report_validator):
    observed_at = datetime.fromisoformat("2026-09-27T13:00:00+00:00")
    reports = [
        brand_kit_ci_failure_watch.run_watch(
            "watcher-token",
            now=observed_at,
            request=lambda *args, **kwargs: {"items": []},
        ),
        brand_kit_ci_failure_watch.run_watch(
            "watcher-token",
            now=observed_at,
            request=lambda *args, **kwargs: {
                "items": [
                    {
                        "metadata": {
                            "name": "brand-kit-ci-failed",
                            "uid": "uid-brand-kit-ci-failed",
                            "creationTimestamp": "2026-09-27T12:30:00Z",
                        },
                        "status": {
                            "phase": "Failed",
                            "startedAt": "2026-09-27T12:31:00Z",
                            "finishedAt": "2026-09-27T12:45:00Z",
                            "message": "failure fixture",
                        },
                    }
                ]
            },
        )
    ]
    assert [report["status"] for report in reports] == ["pass", "fail"]
    for report in reports:
        assert list(report_validator.iter_errors(report)) == []
        assert ci_failure_watch_report.validate_report(report) is report
        assert report["pagination"] == {
            "status": "complete",
            "pages_read": 1,
            "error": None,
        }
