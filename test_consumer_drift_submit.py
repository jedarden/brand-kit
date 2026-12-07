import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from tools import consumer_drift_submit, release_publish


COMMIT = "a" * 40
FORGEJO_TOKEN = "forgejo-test-token"
ARGO_READ_TOKEN = "argo-read-test-token"
ARGO_SUBMIT_TOKEN = "argo-submit-test-token"
ARGO_API_URL = "https://argo.example"


@pytest.fixture(autouse=True)
def configured_remote_roles(monkeypatch):
    """Keep submitter tests independent of Git metadata in archive extracts."""
    monkeypatch.setattr(
        release_publish,
        "validate_remote_roles",
        lambda *args, **kwargs: (
            release_publish.DEFAULT_CANONICAL_REPOSITORY,
            release_publish.DEFAULT_MIRROR_REPOSITORY,
        ),
    )
    submit = consumer_drift_submit.submit_consumer_drift

    def configured_submit(release_tag, **kwargs):
        kwargs.setdefault("argo_api_url", ARGO_API_URL)
        return submit(release_tag, **kwargs)

    monkeypatch.setattr(consumer_drift_submit, "submit_consumer_drift", configured_submit)
    main = consumer_drift_submit.main

    def configured_main(argv=None):
        arguments = list(argv) if argv is not None else []
        if "--argo-api-url" not in arguments:
            arguments.extend(("--argo-api-url", ARGO_API_URL))
        return main(arguments)

    monkeypatch.setattr(consumer_drift_submit, "main", configured_main)


def published(**overrides):
    record = {
        "tag_name": "v1.1.0",
        "draft": False,
        "prerelease": False,
        "target_commitish": COMMIT,
        "published_at": "2026-09-27T00:00:00Z",
    }
    record.update(overrides)
    return record


def existing_workflow(
    *,
    name="brand-kit-consumer-drift-existing",
    tag="v1.1.0",
    commit=COMMIT,
):
    return {
        "metadata": {
            "name": name,
            "labels": {
                "workflows.argoproj.io/workflow-template": "brand-kit-consumer-drift",
                consumer_drift_submit.RELEASE_TAG_LABEL: tag,
                consumer_drift_submit.RELEASE_COMMIT_LABEL: commit,
            },
        },
        "spec": {
            "workflowTemplateRef": {"name": "brand-kit-consumer-drift"},
            "arguments": {
                "parameters": [
                    {"name": "release-tag", "value": tag},
                    {"name": "release-commit", "value": commit},
                ]
            },
        },
    }


def _assert_submitter_argo_request(
    method, url, payload, kwargs, *, api_url, workflow_name, read_token, submit_token
):
    """Enforce the submitter's read-only reconciliation and one-write boundary."""
    expected_origin = urlsplit(api_url)
    parsed = urlsplit(url)
    assert (parsed.scheme, parsed.netloc) == (
        expected_origin.scheme,
        expected_origin.netloc,
    )
    assert parsed.username is None
    assert parsed.password is None
    assert not parsed.fragment

    workflow_list_path = "/api/v1/workflows/argo-workflows"
    if method == "GET":
        assert kwargs == {
            "token": read_token,
            "authorization_scheme": "Bearer",
            "service": "Argo API",
        }
        assert payload is None
        if parsed.path == workflow_list_path:
            query = parse_qs(parsed.query, keep_blank_values=True, strict_parsing=True)
            assert set(query) == {"labelSelector", "limit"}
            assert query["labelSelector"] == [
                "workflows.argoproj.io/workflow-template=brand-kit-consumer-drift"
            ]
            assert query["limit"] == ["1000"]
        else:
            assert parsed.path == f"{workflow_list_path}/{workflow_name}"
            assert not parsed.query
        return

    assert method == "POST"
    assert parsed.path == workflow_list_path
    assert not parsed.query
    assert kwargs == {
        "token": submit_token,
        "authorization_scheme": "Bearer",
        "service": "Argo API",
    }
    assert payload["workflow"]["spec"]["workflowTemplateRef"] == {
        "name": "brand-kit-consumer-drift"
    }


@pytest.mark.parametrize(
    ("method", "url", "token"),
    [
        (
            "POST",
            "https://argo.example/api/v1/workflows/argo-workflows?unexpected=true",
            ARGO_SUBMIT_TOKEN,
        ),
        (
            "PATCH",
            "https://argo.example/api/v1/workflows/argo-workflows",
            ARGO_SUBMIT_TOKEN,
        ),
        (
            "PUT",
            "https://argo.example/api/v1/workflows/argo-workflows",
            ARGO_SUBMIT_TOKEN,
        ),
        (
            "DELETE",
            "https://argo.example/api/v1/workflows/argo-workflows",
            ARGO_SUBMIT_TOKEN,
        ),
        (
            "GET",
            "https://argo.example/api/v1/workflows/other-namespace",
            ARGO_READ_TOKEN,
        ),
        (
            "GET",
            "https://argo.example/api/v1/workflows/argo-workflows",
            ARGO_SUBMIT_TOKEN,
        ),
    ],
)
def test_submitter_argo_contract_rejects_unexpected_method_endpoint_or_credential(
    method, url, token
):
    with pytest.raises(AssertionError):
        _assert_submitter_argo_request(
            method,
            url,
            {},
            {
                "token": token,
                "authorization_scheme": "Bearer",
                "service": "Argo API",
            },
            api_url="https://argo.example",
            workflow_name=consumer_drift_submit.workflow_name(COMMIT),
            read_token=ARGO_READ_TOKEN,
            submit_token=ARGO_SUBMIT_TOKEN,
        )


def test_workflow_payload_propagates_the_exact_release_tag():
    payload = consumer_drift_submit.workflow_payload("v1.1.0", COMMIT)

    assert payload["workflow"]["spec"]["workflowTemplateRef"] == {
        "name": "brand-kit-consumer-drift"
    }
    assert payload["workflow"]["spec"]["arguments"] == {
        "parameters": [
            {"name": "release-tag", "value": "v1.1.0"},
            {"name": "release-commit", "value": COMMIT},
        ]
    }
    assert payload["workflow"]["metadata"]["name"] == consumer_drift_submit.workflow_name(COMMIT)
    assert payload["workflow"]["metadata"]["labels"] == {
        consumer_drift_submit.RELEASE_TAG_LABEL: "v1.1.0",
        consumer_drift_submit.RELEASE_COMMIT_LABEL: COMMIT,
    }


def test_submit_waits_for_mirror_before_posting_the_exact_tag(monkeypatch):
    events = []

    def get_release(*args, **kwargs):
        events.append("release")
        return published()

    def wait_for_mirror(tag, commit, **kwargs):
        events.append(("mirror", tag, commit))

    def request(method, url, payload=None, token=None, **kwargs):
        if method == "GET" and url.rsplit("/", 1)[-1].startswith(
            "brand-kit-consumer-drift-"
        ):
            raise release_publish.HttpFailure(404, "workflow not found", service="Argo API")
        if method == "GET":
            return {"items": []}
        events.append(("submit", method, url, payload, token, kwargs))
        return {"metadata": {"name": consumer_drift_submit.workflow_name(COMMIT)}}

    monkeypatch.setattr(release_publish, "get_release", get_release)
    monkeypatch.setattr(release_publish, "wait_for_mirror", wait_for_mirror)

    result = consumer_drift_submit.submit_consumer_drift(
        "v1.1.0",
        forgejo_token="forgejo-read-only",
        argo_token="argo-submit",
        argo_read_token="argo-read",
        argo_api_url="https://argo.example",
        request=request,
    )

    assert result["metadata"]["name"] == consumer_drift_submit.workflow_name(COMMIT)
    assert events[:2] == ["release", ("mirror", "v1.1.0", COMMIT)]
    submit = events[2]
    assert submit[0:3] == (
        "submit",
        "POST",
        "https://argo.example/api/v1/workflows/argo-workflows",
    )
    assert submit[4] == "argo-submit"
    assert submit[5] == {
        "authorization_scheme": "Bearer",
        "service": "Argo API",
    }
    assert submit[3]["workflow"]["spec"]["arguments"] == {
        "parameters": [
            {"name": "release-tag", "value": "v1.1.0"},
            {"name": "release-commit", "value": COMMIT},
        ]
    }


def test_submitter_allowlists_one_workflowtemplate_post_and_read_reconciliation(
    monkeypatch,
):
    _prepare_submit_gates(monkeypatch)
    calls = []
    workflow_name = consumer_drift_submit.workflow_name(COMMIT)
    exact_url = (
        "https://argo.example/api/v1/workflows/argo-workflows/"
        f"{workflow_name}"
    )
    list_url = (
        "https://argo.example/api/v1/workflows/argo-workflows?"
        "labelSelector=workflows.argoproj.io%2Fworkflow-template%3D"
        "brand-kit-consumer-drift&limit=1000"
    )
    submit_url = "https://argo.example/api/v1/workflows/argo-workflows"

    def request(method, url, payload=None, token=None, **kwargs):
        calls.append((method, url, payload, token, kwargs))
        _assert_submitter_argo_request(
            method,
            url,
            payload,
            {"token": token, **kwargs},
            api_url="https://argo.example",
            workflow_name=workflow_name,
            read_token=ARGO_READ_TOKEN,
            submit_token=ARGO_SUBMIT_TOKEN,
        )
        if method == "GET" and url == exact_url:
            raise release_publish.HttpFailure(404, "workflow not found", service="Argo API")
        if method == "GET" and url == list_url:
            return {"items": []}
        if method == "POST" and url == submit_url:
            return {"metadata": {"name": workflow_name}}
        pytest.fail(f"unexpected consumer submitter request: {method} {url}")

    result = consumer_drift_submit.submit_consumer_drift(
        "v1.1.0",
        forgejo_token=FORGEJO_TOKEN,
        argo_token=ARGO_SUBMIT_TOKEN,
        argo_read_token=ARGO_READ_TOKEN,
        argo_api_url="https://argo.example",
        request=request,
    )

    assert result["metadata"]["name"] == workflow_name
    assert [(method, url) for method, url, *_ in calls] == [
        ("GET", exact_url),
        ("GET", list_url),
        ("POST", submit_url),
    ]
    assert [token for _, _, _, token, _ in calls[:2]] == [
        ARGO_READ_TOKEN,
        ARGO_READ_TOKEN,
    ]
    assert calls[2][3] == ARGO_SUBMIT_TOKEN
    assert all(
        call[4] == {"authorization_scheme": "Bearer", "service": "Argo API"}
        for call in calls
    )
    assert calls[0][2] is None
    assert calls[1][2] is None
    assert calls[2][2]["workflow"]["spec"]["workflowTemplateRef"] == {
        "name": "brand-kit-consumer-drift"
    }


def test_ambiguous_submit_reconciles_with_read_token_without_reposting(monkeypatch):
    _prepare_submit_gates(monkeypatch)
    calls = []
    workflow_name = consumer_drift_submit.workflow_name(COMMIT)
    exact_url = (
        "https://argo.example/api/v1/workflows/argo-workflows/"
        f"{workflow_name}"
    )
    list_url = (
        "https://argo.example/api/v1/workflows/argo-workflows?"
        "labelSelector=workflows.argoproj.io%2Fworkflow-template%3D"
        "brand-kit-consumer-drift&limit=1000"
    )
    submit_url = "https://argo.example/api/v1/workflows/argo-workflows"
    reconciled = existing_workflow(name=workflow_name)
    exact_reads = 0

    def request(method, url, payload=None, token=None, **kwargs):
        nonlocal exact_reads
        calls.append((method, url, payload, token, kwargs))
        _assert_submitter_argo_request(
            method,
            url,
            payload,
            {"token": token, **kwargs},
            api_url="https://argo.example",
            workflow_name=workflow_name,
            read_token=ARGO_READ_TOKEN,
            submit_token=ARGO_SUBMIT_TOKEN,
        )
        if method == "GET" and url == exact_url:
            exact_reads += 1
            if exact_reads == 1:
                raise release_publish.HttpFailure(
                    404, "workflow not found", service="Argo API"
                )
            return reconciled
        if method == "GET" and url == list_url:
            return {"items": []}
        if method == "POST" and url == submit_url:
            raise release_publish.HttpFailure(
                503, "submission outcome is ambiguous", service="Argo API"
            )
        pytest.fail(f"unexpected consumer submitter request: {method} {url}")

    result = consumer_drift_submit.submit_consumer_drift(
        "v1.1.0",
        forgejo_token=FORGEJO_TOKEN,
        argo_token=ARGO_SUBMIT_TOKEN,
        argo_read_token=ARGO_READ_TOKEN,
        argo_api_url="https://argo.example",
        request=request,
    )

    assert result == reconciled
    assert [(method, url) for method, url, *_ in calls] == [
        ("GET", exact_url),
        ("GET", list_url),
        ("POST", submit_url),
        ("GET", exact_url),
    ]
    assert sum(method == "POST" for method, *_ in calls) == 1
    assert [token for method, _, _, token, _ in calls if method == "GET"] == [
        ARGO_READ_TOKEN,
        ARGO_READ_TOKEN,
        ARGO_READ_TOKEN,
    ]
    post = next(call for call in calls if call[0] == "POST")
    assert post[3] == ARGO_SUBMIT_TOKEN
    assert post[2]["workflow"]["spec"]["workflowTemplateRef"] == {
        "name": "brand-kit-consumer-drift"
    }
    assert all(
        call[4] == {"authorization_scheme": "Bearer", "service": "Argo API"}
        for call in calls
    )


def test_submit_requires_dedicated_argo_submit_credential(monkeypatch):
    monkeypatch.setenv("FORGEJO_TOKEN", FORGEJO_TOKEN)
    monkeypatch.setenv("ARGO_TOKEN", "read-only-token-must-not-be-reused")
    monkeypatch.delenv("ARGO_SUBMIT_TOKEN", raising=False)
    monkeypatch.setattr(
        consumer_drift_submit,
        "submit_consumer_drift",
        lambda *args, **kwargs: pytest.fail("submission must stop at credential validation"),
    )

    result = consumer_drift_submit.main(["--release-tag", "v1.1.0"])

    assert result == 1


def test_submit_requires_canonical_environment_tokens_not_legacy_aliases(
    monkeypatch, capsys
):
    legacy_forgejo_token = "legacy-forgejo-submit-value"
    legacy_argo_token = "legacy-argo-submit-value"
    for name in ("FORGEJO_TOKEN", "ARGO_TOKEN", "ARGO_SUBMIT_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("FORGEJO_API_TOKEN", legacy_forgejo_token)
    monkeypatch.setenv("ARGO_API_TOKEN", legacy_argo_token)
    monkeypatch.setattr(
        consumer_drift_submit,
        "submit_consumer_drift",
        lambda *args, **kwargs: pytest.fail("submission must reject legacy aliases"),
    )

    result = consumer_drift_submit.main(["--release-tag", "v1.1.0"])

    diagnostic = capsys.readouterr().err
    assert result == 1
    assert "FORGEJO_TOKEN" in diagnostic
    assert legacy_forgejo_token not in diagnostic
    assert legacy_argo_token not in diagnostic


@pytest.mark.parametrize(
    "token_option",
    (
        "--token",
        "--forgejo-token",
        "--forgejo-api-token",
        "--argo-token",
        "--argo-api-token",
        "--argo-submit-token",
        "--github-token",
        "--gh-token",
        "--token=cli-token-value",
    ),
)
def test_submit_rejects_cli_token_options_without_echoing_values(token_option, capsys):
    token = "consumer-submit-cli-secret-value"
    option = token_option.replace("cli-token-value", token)
    arguments = ["--release-tag", "v1.1.0"]
    if "=" in option:
        arguments.append(option)
    else:
        arguments.extend((option, token))

    with pytest.raises(SystemExit) as error:
        consumer_drift_submit.main(arguments)

    diagnostic = capsys.readouterr().err
    assert error.value.code == 2
    assert "token options are not supported" in diagnostic
    assert token not in diagnostic


def test_submit_does_not_log_environment_credentials_on_success(monkeypatch, capsys):
    forgejo_token = "consumer-submit-forgejo-secret-value"
    argo_read_token = "consumer-submit-argo-read-secret-value"
    argo_submit_token = "consumer-submit-argo-write-secret-value"
    observed = {}
    monkeypatch.setenv("FORGEJO_TOKEN", forgejo_token)
    monkeypatch.setenv("ARGO_TOKEN", argo_read_token)
    monkeypatch.setenv("ARGO_SUBMIT_TOKEN", argo_submit_token)

    def submit(*args, **kwargs):
        observed.update(
            forgejo_token=kwargs["forgejo_token"],
            argo_read_token=kwargs["argo_read_token"],
            argo_submit_token=kwargs["argo_token"],
        )
        return {"metadata": {"name": "brand-kit-consumer-drift-test"}}

    monkeypatch.setattr(consumer_drift_submit, "submit_consumer_drift", submit)

    result = consumer_drift_submit.main(["--release-tag", "v1.1.0"])

    captured = capsys.readouterr()
    assert result == 0
    assert observed == {
        "forgejo_token": forgejo_token,
        "argo_read_token": argo_read_token,
        "argo_submit_token": argo_submit_token,
    }
    for token in (forgejo_token, argo_read_token, argo_submit_token):
        assert token not in captured.out + captured.err
        assert token not in " ".join(sys.argv)


def test_submit_retries_until_canonical_and_mirror_tags_agree(monkeypatch):
    events = []
    observed_commits = iter([COMMIT, None, COMMIT, COMMIT])

    monkeypatch.setattr(
        release_publish,
        "get_release",
        lambda *args, **kwargs: published(),
    )

    def remote_tag_commit(remote, tag, root=release_publish.ROOT):
        events.append((remote, tag))
        return next(observed_commits)

    monkeypatch.setattr(release_publish, "remote_tag_commit", remote_tag_commit)
    monkeypatch.setattr(
        release_publish,
        "remote_branch_commit",
        lambda *args, **kwargs: COMMIT,
    )

    def request(method, url, payload=None, **kwargs):
        if method == "GET" and url.rsplit("/", 1)[-1].startswith(
            "brand-kit-consumer-drift-"
        ):
            raise release_publish.HttpFailure(404, "workflow not found", service="Argo API")
        if method == "GET":
            return {"items": []}
        events.append(("submit", method, payload))
        return {
            "metadata": {"name": consumer_drift_submit.workflow_name(COMMIT)},
        }

    result = consumer_drift_submit.submit_consumer_drift(
        "v1.1.0",
        forgejo_token=FORGEJO_TOKEN,
        argo_token=ARGO_SUBMIT_TOKEN,
        argo_read_token=ARGO_READ_TOKEN,
        timeout=1,
        interval=0,
        sleep=lambda delay: events.append(("sleep", delay)),
        request=request,
    )

    assert result["metadata"]["name"] == consumer_drift_submit.workflow_name(COMMIT)
    assert events[:5] == [
        ("origin", "v1.1.0"),
        ("github", "v1.1.0"),
        ("sleep", 0),
        ("origin", "v1.1.0"),
        ("github", "v1.1.0"),
    ]
    assert events[5][0:2] == ("submit", "POST")


def _prepare_submit_gates(monkeypatch):
    monkeypatch.setattr(
        release_publish,
        "get_release",
        lambda *args, **kwargs: published(),
    )
    monkeypatch.setattr(
        release_publish,
        "wait_for_mirror",
        lambda *args, **kwargs: None,
    )


def test_existing_release_run_is_reused_without_a_post(monkeypatch):
    _prepare_submit_gates(monkeypatch)
    calls = []
    accepted = existing_workflow(name="brand-kit-consumer-drift-release-old")

    def request(method, url, **kwargs):
        calls.append((method, url, kwargs))
        if method == "GET" and url.rsplit("/", 1)[-1].startswith(
            "brand-kit-consumer-drift-"
        ):
            raise release_publish.HttpFailure(404, "workflow not found", service="Argo API")
        if method == "GET":
            return {"items": [accepted]}
        pytest.fail("an existing workflow must prevent POST")

    result = consumer_drift_submit.submit_consumer_drift(
        "v1.1.0",
        forgejo_token=FORGEJO_TOKEN,
        argo_token=ARGO_SUBMIT_TOKEN,
        argo_read_token=ARGO_READ_TOKEN,
        request=request,
    )

    assert result == accepted
    assert [call[0] for call in calls] == ["GET", "GET"]
    assert all(call[2]["token"] == ARGO_READ_TOKEN for call in calls)


def test_completed_daily_fallback_run_is_matched_by_selected_output(monkeypatch):
    _prepare_submit_gates(monkeypatch)
    accepted = existing_workflow(name="brand-kit-consumer-drift-cron-123")
    accepted["metadata"]["labels"].pop(consumer_drift_submit.RELEASE_TAG_LABEL)
    accepted["metadata"]["labels"].pop(consumer_drift_submit.RELEASE_COMMIT_LABEL)
    accepted["spec"]["arguments"]["parameters"] = [
        {"name": "release-tag", "value": ""},
        {"name": "release-commit", "value": ""},
    ]
    accepted["status"] = {
        "outputs": {
            "parameters": [
                {"name": "selected-release-tag", "value": "v1.1.0"},
                {"name": "selected-release-commit", "value": COMMIT},
            ]
        }
    }

    def request(method, url, **kwargs):
        if method == "GET" and url.rsplit("/", 1)[-1].startswith(
            "brand-kit-consumer-drift-"
        ):
            raise release_publish.HttpFailure(404, "workflow not found", service="Argo API")
        if method == "GET":
            return {"items": [accepted]}
        pytest.fail("a completed daily fallback must prevent POST")

    result = consumer_drift_submit.submit_consumer_drift(
        "v1.1.0",
        forgejo_token=FORGEJO_TOKEN,
        argo_token=ARGO_SUBMIT_TOKEN,
        argo_read_token=ARGO_READ_TOKEN,
        request=request,
    )

    assert result == accepted


def test_same_commit_reuses_the_deterministic_workflow_name_without_listing(monkeypatch):
    _prepare_submit_gates(monkeypatch)
    accepted = existing_workflow(
        name=consumer_drift_submit.workflow_name(COMMIT),
    )
    calls = []

    def request(method, url, **kwargs):
        calls.append((method, url, kwargs))
        if method == "GET":
            return accepted
        pytest.fail("an existing workflow must prevent POST")

    result = consumer_drift_submit.submit_consumer_drift(
        "v1.1.0",
        forgejo_token=FORGEJO_TOKEN,
        argo_token=ARGO_SUBMIT_TOKEN,
        argo_read_token=ARGO_READ_TOKEN,
        request=request,
    )

    assert result == accepted
    assert len(calls) == 1
    assert calls[0][0] == "GET"
    assert calls[0][2]["token"] == ARGO_READ_TOKEN


def test_lost_post_response_is_reconciled_without_a_second_post(monkeypatch):
    _prepare_submit_gates(monkeypatch)
    accepted = existing_workflow(name=consumer_drift_submit.workflow_name(COMMIT))
    calls = []
    post_count = 0

    def request(method, url, **kwargs):
        nonlocal post_count
        calls.append((method, url, kwargs))
        if method == "GET":
            if len([call for call in calls if call[0] == "GET"]) == 1:
                raise release_publish.HttpFailure(404, "workflow not found", service="Argo API")
            if url.rsplit("/", 1)[-1].startswith("brand-kit-consumer-drift-"):
                return accepted
            return {"items": []}
        post_count += 1
        raise release_publish.HttpFailure(502, "response lost", service="Argo API")

    result = consumer_drift_submit.submit_consumer_drift(
        "v1.1.0",
        forgejo_token=FORGEJO_TOKEN,
        argo_token=ARGO_SUBMIT_TOKEN,
        argo_read_token=ARGO_READ_TOKEN,
        request=request,
    )

    assert result == accepted
    assert post_count == 1
    assert [call[2]["token"] for call in calls if call[0] == "GET"] == [
        ARGO_READ_TOKEN,
        ARGO_READ_TOKEN,
        ARGO_READ_TOKEN,
    ]
    assert calls[-1][0] == "GET"


def test_ambiguous_post_without_a_matching_run_stops_without_repeating(monkeypatch):
    _prepare_submit_gates(monkeypatch)
    calls = []

    def request(method, url, **kwargs):
        calls.append((method, url, kwargs))
        if method == "GET":
            if url.rsplit("/", 1)[-1].startswith("brand-kit-consumer-drift-"):
                raise release_publish.HttpFailure(404, "workflow not found", service="Argo API")
            return {"items": []}
        raise release_publish.HttpFailure(503, "ambiguous timeout", service="Argo API")

    with pytest.raises(release_publish.ReleaseError, match="do not retry"):
        consumer_drift_submit.submit_consumer_drift(
            "v1.1.0",
            forgejo_token=FORGEJO_TOKEN,
            argo_token=ARGO_SUBMIT_TOKEN,
            argo_read_token=ARGO_READ_TOKEN,
            request=request,
        )

    assert sum(call[0] == "POST" for call in calls) == 1
    assert all(
        call[2]["token"] == ARGO_READ_TOKEN
        for call in calls
        if call[0] == "GET"
    )


@pytest.mark.parametrize(
    ("record", "message"),
    [
        (None, "no published release record"),
        (published(draft=True), "not published"),
        (published(prerelease=True), "stable published release"),
        (published(target_commitish="main"), "no verifiable target commit"),
        (published(tag_name="v1.0.0"), "names"),
    ],
)
def test_failed_or_unverifiable_release_never_submits(
    monkeypatch, record, message
):
    submits = []

    def get_release(*args, **kwargs):
        if record is None:
            return None
        return release_publish.validate_release_record(record, "v1.1.0")

    monkeypatch.setattr(release_publish, "get_release", get_release)
    monkeypatch.setattr(
        release_publish,
        "wait_for_mirror",
        lambda *args, **kwargs: pytest.fail("mirror must not be checked"),
    )

    with pytest.raises(release_publish.ReleaseError, match=message):
        consumer_drift_submit.submit_consumer_drift(
            "v1.1.0",
            forgejo_token=FORGEJO_TOKEN,
            argo_token=ARGO_SUBMIT_TOKEN,
            argo_read_token=ARGO_READ_TOKEN,
            request=lambda *args, **kwargs: submits.append(args),
        )

    assert submits == []


def test_forgejo_api_failure_never_checks_tags_or_submits(monkeypatch):
    submits = []

    def request_json(*args, **kwargs):
        raise release_publish.HttpFailure(503, "temporarily unavailable")

    monkeypatch.setattr(release_publish, "request_json", request_json)
    monkeypatch.setattr(
        release_publish,
        "wait_for_mirror",
        lambda *args, **kwargs: pytest.fail("mirror must not be checked"),
    )

    with pytest.raises(release_publish.ReleaseError, match="cannot read Forgejo release"):
        consumer_drift_submit.submit_consumer_drift(
            "v1.1.0",
            forgejo_token=FORGEJO_TOKEN,
            argo_token=ARGO_SUBMIT_TOKEN,
            argo_read_token=ARGO_READ_TOKEN,
            request=lambda *args, **kwargs: submits.append(args),
        )

    assert submits == []


def test_canonical_tag_mismatch_never_submits(monkeypatch):
    submits = []
    monkeypatch.setattr(
        release_publish,
        "get_release",
        lambda *args, **kwargs: published(),
    )
    monkeypatch.setattr(
        release_publish,
        "remote_tag_commit",
        lambda *args, **kwargs: "b" * 40,
    )
    monkeypatch.setattr(
        release_publish,
        "remote_branch_commit",
        lambda *args, **kwargs: COMMIT,
    )

    with pytest.raises(release_publish.ReleaseError, match="origin .* expected"):
        consumer_drift_submit.submit_consumer_drift(
            "v1.1.0",
            forgejo_token=FORGEJO_TOKEN,
            argo_token=ARGO_SUBMIT_TOKEN,
            argo_read_token=ARGO_READ_TOKEN,
            request=lambda *args, **kwargs: submits.append(args),
        )

    assert submits == []


def test_mirror_timeout_never_submits(monkeypatch):
    submits = []
    observed = iter([COMMIT, None])
    monkeypatch.setattr(
        release_publish,
        "get_release",
        lambda *args, **kwargs: published(),
    )
    monkeypatch.setattr(
        release_publish,
        "remote_tag_commit",
        lambda *args, **kwargs: next(observed),
    )
    monkeypatch.setattr(
        release_publish,
        "remote_branch_commit",
        lambda *args, **kwargs: COMMIT,
    )

    with pytest.raises(release_publish.ReleaseError, match="has not caught up"):
        consumer_drift_submit.submit_consumer_drift(
            "v1.1.0",
            forgejo_token=FORGEJO_TOKEN,
            argo_token=ARGO_SUBMIT_TOKEN,
            argo_read_token=ARGO_READ_TOKEN,
            timeout=0,
            interval=0,
            request=lambda *args, **kwargs: submits.append(args),
        )

    assert submits == []


def test_argo_api_failure_is_reported_after_all_read_only_gates(monkeypatch):
    submits = []
    monkeypatch.setattr(
        release_publish,
        "get_release",
        lambda *args, **kwargs: published(),
    )
    monkeypatch.setattr(
        release_publish,
        "wait_for_mirror",
        lambda *args, **kwargs: None,
    )

    def request(*args, **kwargs):
        method, url = args[:2]
        if method == "GET" and url.rsplit("/", 1)[-1].startswith(
            "brand-kit-consumer-drift-"
        ):
            raise release_publish.HttpFailure(404, "workflow not found", service="Argo API")
        if method == "GET":
            return {"items": []}
        submits.append((args, kwargs))
        raise release_publish.HttpFailure(502, "upstream unavailable", service="Argo API")

    with pytest.raises(
        release_publish.ReleaseError,
        match=r"consumer-drift POST for v1\.1\.0.*HTTP 502",
    ):
        consumer_drift_submit.submit_consumer_drift(
            "v1.1.0",
            forgejo_token=FORGEJO_TOKEN,
            argo_token=ARGO_SUBMIT_TOKEN,
            argo_read_token=ARGO_READ_TOKEN,
            request=request,
        )

    assert len(submits) == 1


def test_malformed_argo_success_response_fails_closed(monkeypatch):
    monkeypatch.setattr(
        release_publish,
        "get_release",
        lambda *args, **kwargs: published(),
    )
    monkeypatch.setattr(
        release_publish,
        "wait_for_mirror",
        lambda *args, **kwargs: None,
    )

    def request(method, url, **kwargs):
        if method == "GET" and url.rsplit("/", 1)[-1].startswith(
            "brand-kit-consumer-drift-"
        ):
            raise release_publish.HttpFailure(404, "workflow not found", service="Argo API")
        if method == "GET":
            return {"items": []}
        return {"metadata": {}}

    with pytest.raises(release_publish.ReleaseError, match="do not retry"):
        consumer_drift_submit.submit_consumer_drift(
            "v1.1.0",
            forgejo_token=FORGEJO_TOKEN,
            argo_token=ARGO_SUBMIT_TOKEN,
            argo_read_token=ARGO_READ_TOKEN,
            request=request,
        )


def test_mirror_failure_never_submits(monkeypatch):
    submits = []
    monkeypatch.setattr(
        release_publish, "get_release", lambda *args, **kwargs: published()
    )
    monkeypatch.setattr(
        release_publish,
        "wait_for_mirror",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            release_publish.ReleaseError("mirror has not caught up")
        ),
    )

    with pytest.raises(release_publish.ReleaseError, match="mirror has not caught up"):
        consumer_drift_submit.submit_consumer_drift(
            "v1.1.0",
            forgejo_token=FORGEJO_TOKEN,
            argo_token=ARGO_SUBMIT_TOKEN,
            argo_read_token=ARGO_READ_TOKEN,
            request=lambda *args, **kwargs: submits.append(args),
        )

    assert submits == []


def test_remote_identity_failure_never_submits_a_consumer_workflow(monkeypatch):
    submits = []
    monkeypatch.setattr(
        release_publish,
        "get_release",
        lambda *args, **kwargs: published(),
    )
    monkeypatch.setattr(
        release_publish,
        "validate_remote_roles",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            release_publish.ReleaseError("github remote is not the expected repository identity")
        ),
    )
    monkeypatch.setattr(
        release_publish,
        "wait_for_mirror",
        lambda *args, **kwargs: pytest.fail("mirror propagation must not run after identity failure"),
    )

    with pytest.raises(release_publish.ReleaseError, match="repository identity"):
        consumer_drift_submit.submit_consumer_drift(
            "v1.1.0",
            forgejo_token=FORGEJO_TOKEN,
            argo_token=ARGO_SUBMIT_TOKEN,
            argo_read_token=ARGO_READ_TOKEN,
            request=lambda *args, **kwargs: submits.append(args),
        )

    assert submits == []


def test_workflow_template_is_release_triggerable_and_cron_is_the_fallback():
    template = Path(
        "automation/brand-kit-consumer-drift-workflowtemplate.yml"
    ).read_text(encoding="utf-8")
    cron = Path("automation/brand-kit-consumer-drift-cronworkflow.yml").read_text(
        encoding="utf-8"
    )

    assert "kind: WorkflowTemplate" in template
    assert "name: brand-kit-consumer-drift" in template
    assert 'TAG="{{workflow.parameters.release-tag}}"' in template
    assert 'EXPECTED_COMMIT="{{workflow.parameters.release-commit}}"' in template
    assert "git ls-remote --exit-code" in template
    assert "sleep 10" in template
    assert 'git -C /release checkout --detach --quiet "$TAG"' in template
    assert '--release-tag "$TAG"' in template
    assert "--source-root /release" in template
    assert "FORGEJO_TOKEN" in template

    assert "kind: CronWorkflow" in cron
    assert '    - "17 6 * * *"' in cron
    assert "workflowTemplateRef:" in cron
    assert "name: brand-kit-consumer-drift" in cron
    assert 'name: release-tag\n          value: ""' in cron
    assert 'name: release-commit\n          value: ""' in cron


def test_submission_documentation_names_the_release_handoff():
    publication = Path("docs/notes/release-publication.md").read_text(
        encoding="utf-8"
    )
    consumer = Path("docs/notes/post-tag-consumer-update.md").read_text(
        encoding="utf-8"
    )

    command = "tools/consumer_drift_submit.py"
    assert command in publication
    assert command in consumer
    assert '--release-tag "$VERSION"' in publication
    assert '--release-tag "$VERSION"' in consumer
    assert "Forgejo release" in publication
    assert "published" in publication
    assert "waits for the canonical and read-only mirror tags" in consumer
    assert "deterministic Argo Workflow name" in consumer
    assert "one non-retryable `POST`" in consumer
