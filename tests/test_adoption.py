import json
import stat
import sys

import httpx
import pytest

from page_archiver.capture import Outcome
from page_archiver.client import HubClient
from page_archiver.config import Settings
from page_archiver.main import main
from page_archiver.runner import Runner
from page_archiver.state import Store
from test_client import CAPS, SCOPES, SUB
from test_state import batch


@pytest.fixture
def existing_runner(monkeypatch, tmp_path):
    config = tmp_path / "config/page-archiver"
    config.mkdir(parents=True)
    declarative = tmp_path / "declarative.json"
    state = tmp_path / "runner"
    declarative.write_text(
        json.dumps(
            {
                "hub_url": "https://hub.test",
                "subscription_id": SUB,
                "capture_table": "captures",
                "artifact_prefix": "captures/",
                "state_dir": str(state),
                "retain_partial": True,
            }
        )
    )
    (config / "config.json").symlink_to(declarative)
    credential = [
        sys.executable,
        "-c",
        "print('fixture-secret-from-credential-command')",
    ]
    monkeypatch.setenv("PAGE_ARCHIVER_CREDENTIAL_COMMAND", json.dumps(credential))
    with Store(state) as store:
        store.bind_consumer("https://hub.test", SUB, "captures", "captures/")
        store.accept_batch({**batch(), "subscription_id": SUB})
        attempt = store.begin_attempt(store.jobs()[0]["capture_id"])
    spool = state / "spool" / attempt["id"]
    spool.mkdir(parents=True)
    (spool / "capture.json").write_text(Outcome(status="blocked").model_dump_json())
    return config, declarative, state, spool


def fixture_hub(monkeypatch, *, missing_scope=None, subscription_state="active", row_status=200):
    requests = []
    metadata = {}

    def respond(request):
        assert request.headers["Authorization"] == "Bearer fixture-secret-from-credential-command"
        path = request.url.path
        requests.append((request.method, path, request.content))
        if path == "/v1/session":
            return httpx.Response(
                200,
                json={
                    "capabilities": CAPS,
                    "scopes": [scope for scope in SCOPES if scope != missing_scope],
                },
            )
        if path == f"/v1/subscriptions/{SUB}":
            return httpx.Response(
                200,
                json={
                    "id": SUB,
                    "protocol": "durable-pull-v1",
                    "state": subscription_state,
                    "sources": [{"table": "articles", "columns": ["url"]}],
                },
            )
        if path == "/v1/rows/pull":
            row_id = json.loads(request.content).get("where", {}).get("id")
            rows = [metadata[row_id]] if row_id in metadata else []
            return httpx.Response(row_status, json={"rows": rows, "next_cursor": None})
        if path == f"/v1/subscriptions/{SUB}/ack":
            assert json.loads(request.content) == {"delivery_id": "delivery-1"}
            return httpx.Response(200, json={"acked_seq": "1"})
        if path == f"/v1/subscriptions/{SUB}/events":
            return httpx.Response(
                200,
                json={
                    "subscription_id": SUB,
                    "delivery_id": None,
                    "through_seq": "1",
                    "events": [],
                },
            )
        if path == "/v1/rows/insert":
            row = json.loads(request.content)["rows"][0]
            metadata[row["id"]] = row
            return httpx.Response(
                200, json={"inserted": [row["id"]], "existing": [], "rejected": []}
            )
        raise AssertionError(f"unexpected request {request.method} {path}")

    transport = httpx.MockTransport(respond)
    monkeypatch.setattr("page_archiver.main.HubClient", lambda s: HubClient(s, transport=transport))
    return requests


def invoke_adoption():
    try:
        return main(["adopt-config"])
    except SystemExit as error:
        return error.code


def test_adoption_preserves_pending_receipt_and_spool_across_restart(
    existing_runner, monkeypatch, capsys
):
    config, declarative, state, spool = existing_runner
    requests = fixture_hub(monkeypatch)
    original = declarative.read_bytes()
    assert invoke_adoption() == 0, capsys.readouterr().err

    adopted = config / "adopted.json"
    record = json.loads(adopted.read_bytes())
    assert record["subscription_id"] == SUB
    assert record["retain_partial"] is True
    assert {"hub_token", "credential_command"}.isdisjoint(record)
    assert stat.S_IMODE(adopted.stat().st_mode) == 0o600
    assert declarative.read_bytes() == original and (config / "config.json").is_symlink()
    assert [(method, path) for method, path, _ in requests] == [
        ("GET", "/v1/session"),
        ("GET", f"/v1/subscriptions/{SUB}"),
        ("POST", "/v1/rows/pull"),
    ]
    assert json.loads(requests[-1][2]) == {"table": "captures", "columns": ["id"], "limit": 1}
    assert spool.is_dir()
    with Store(state) as store:
        assert store.pending_ack(SUB) == {"delivery_id": "delivery-1", "through_seq": "1"}

    declarative.write_text("{}")
    assert Settings().subscription_id == SUB

    async def no_recapture(*_):
        pytest.fail("the staged attempt should be recovered from its spool")

    monkeypatch.setattr(
        "page_archiver.main.Runner", lambda s, db, h: Runner(s, db, h, capture_fn=no_recapture)
    )
    assert main(["run-once"]) == 0
    assert not any(path.endswith("/events") for _, path, _ in requests)
    assert main(["run-once"]) == 0
    assert [path for method, path, _ in requests if method == "POST"].count(
        f"/v1/subscriptions/{SUB}/ack"
    ) == 1
    assert sum(path.endswith("/events") for _, path, _ in requests) == 1
    [insert] = [body for _, path, body in requests if path == "/v1/rows/insert"]
    assert json.loads(insert)["rows"][0]["id"] == spool.name
    with Store(state) as store:
        assert store.status()["failed"] == 1
        assert store.pending_ack(SUB) is None

    declarative.write_text(json.dumps({**json.loads(original), "retain_partial": False}))
    assert Settings().subscription_id == SUB
    assert Settings().retain_partial is False


@pytest.mark.parametrize(
    "failure",
    ["different_scope", "retired_subscription", "missing_table", "another_local_binding"],
)
def test_failed_validation_leaves_existing_config_and_queue_unchanged(
    existing_runner, monkeypatch, failure
):
    config, declarative, state, spool = existing_runner
    original = declarative.read_bytes()
    requests = fixture_hub(
        monkeypatch,
        missing_scope="files:write:captures/" if failure == "different_scope" else None,
        subscription_state="retired" if failure == "retired_subscription" else "active",
        row_status=400 if failure == "missing_table" else 200,
    )
    if failure == "another_local_binding":
        with Store(state) as store:
            store.move_hub("https://other.test", SUB, "captures", "captures/")
    assert invoke_adoption() == 78
    if failure == "another_local_binding":
        assert requests == []
    assert declarative.read_bytes() == original
    assert not (config / "adopted.json").exists()
    with Store(state) as store:
        assert store.pending_ack(SUB)["through_seq"] == "1"
    assert spool.is_dir()


def test_existing_adopted_settings_are_never_overwritten(existing_runner, monkeypatch):
    config, _, _, _ = existing_runner
    fixture_hub(monkeypatch)
    assert invoke_adoption() == 0
    saved = config / "adopted.json"
    before = saved.read_bytes()
    assert invoke_adoption() == 0
    monkeypatch.setenv("PAGE_ARCHIVER_RETAIN_PARTIAL", "false")
    assert invoke_adoption() == 78
    assert saved.read_bytes() == before


def test_interrupted_publication_leaves_no_partial_file(existing_runner, monkeypatch):
    config, declarative, _, _ = existing_runner
    fixture_hub(monkeypatch)

    def failed_publish(*_):
        raise OSError("fixture write failure")

    monkeypatch.setattr("page_archiver.config.os.link", failed_publish)
    assert invoke_adoption() == 1
    assert list(config.iterdir()) == [config / "config.json"]
    assert json.loads(declarative.read_bytes())["subscription_id"] == SUB
