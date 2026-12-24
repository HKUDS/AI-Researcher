"""Offline integration tests for the optional Gradio Web GUI."""

import importlib
import json
import logging
import threading
from types import SimpleNamespace

import pytest
from dotenv import dotenv_values

import global_state
import main_ai_researcher as launcher
import paper_agent
import research_agent
from research_agent.token_budget import get_active_tracker

gr = pytest.importorskip("gradio")
web = importlib.import_module("web_ai_researcher")
App = importlib.import_module("gradio.routes").App
TestClient = importlib.import_module("starlette.testclient").TestClient

LOG_START = """************************ Receive Task ************************
[2026-01-01 12:00:00]
Receiveing the task:
Implement the approved idea.
********************** Assistant Message *********************
[2026-01-01 12:00:01]
Prepare Agent: Plan ready
"""
LOG_END = """More detail from the same message.
************************* Tool Calls *************************
[2026-01-01 12:00:02]
write_file(path='result.py')
*********************** Tool Execution ***********************
[2026-01-01 12:00:03]
tool execution: write_file
Result:
---
File saved.
---
************************** End Turn **************************
[2026-01-01 12:00:04]
Ending turn.
"""


@pytest.fixture
def ui(monkeypatch, tmp_path):
    project = tmp_path / "checkout"
    (project / "research_agent").mkdir(parents=True)
    (project / "benchmark" / "final" / "vq").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GRADIO_ANALYTICS_ENABLED", "False")
    monkeypatch.setattr(web, "PROJECT_DIR", project)
    monkeypatch.setattr(web, "ENV_FILE", project / ".env")
    monkeypatch.setattr(web, "LOG_DIR", project / "logs" / "webui")
    monkeypatch.setattr(web, "LOG_FILE", None)
    monkeypatch.setattr(web, "PAPER_LOG", None)
    monkeypatch.setattr(launcher, "PROJECT_DIR", project)
    monkeypatch.setattr(launcher, "ENV_FILE", web.ENV_FILE)
    for key in (
        "CATEGORY",
        "INSTANCE_ID",
        "EXECUTION_MODE",
        "COMPLETION_MODEL",
        "MAX_TOKENS_BUDGET",
        "MAX_COST_USD",
        "TOKEN_USAGE_REPORT_PATH",
        "TOKEN_USAGE_LOG",
    ):
        monkeypatch.delenv(key, raising=False)

    app = web.create_ui()
    assert not web.ENV_FILE.exists()
    app.allowed_paths, app.blocked_paths = web.file_access_paths()

    with TestClient(App.create_app(app)) as client:
        yield app, client


def call(client, name, *data, session="offline-ui"):
    return client.post(
        f"/gradio_api/run/{name}", json={"data": data, "session_hash": session}
    )


def test_routes_components_and_examples(ui):
    _, client = ui
    page = client.get("/")
    assert page.status_code == 200
    assert "AI-Researcher" in page.text and "data:image/png;base64," in page.text
    config = client.get("/config")
    assert config.status_code == 200
    components = config.json()["components"]
    assert {c["props"]["label"] for c in components if c["type"] == "tabitem"} == {
        "Conversation Record",
        "Environment Variable Management",
    }
    assert (
        next(c for c in components if c["type"] == "chatbot")["props"]["type"]
        == "messages"
    )
    assert all(
        isinstance(c["props"]["scale"], int)
        for c in components
        if c["type"] == "column"
    )
    api = client.get("/gradio_api/info")
    assert api.status_code == 200
    assert "/process_with_live_logs" in api.json()["named_endpoints"]
    assert client.get("/gradio_api/openapi.json").status_code == 200

    for mode, description in web.MODULE_DESCRIPTIONS.items():
        response = call(client, "update_module_description", mode)
        assert response.status_code == 200
        assert response.json()["data"] == [description]

    dataset = next(c for c in components if c["type"] == "dataset")
    assert dataset["props"]["samples"] == web.EXAMPLES
    example_event = next(
        event
        for event in config.json()["dependencies"]
        if [dataset["id"], "click"] in event["targets"]
    )
    for index, example in enumerate(web.EXAMPLES):
        response = client.post(
            "/gradio_api/run/predict",
            json={"fn_index": example_event["id"], "data": [index]},
        )
        assert response.status_code == 200
        assert [item["value"] for item in response.json()["data"]] == example
        assert web.validate_input(*example) is None
    assert web.validate_input("idea only", "", launcher.REFERENCE_IDEA_MODE)
    assert web.validate_input("", "", launcher.PAPER_MODE) is None


def test_env_table_round_trip_masks_credentials_and_preserves_dotenv(
    ui, caplog, monkeypatch
):
    _, client = ui
    original = "# Keep this comment\nexport OTHER_VAR='old # value'\nLLM_API_KEY='offline-only-secret'\n"
    web.ENV_FILE.write_text(original, encoding="utf-8")
    monkeypatch.setenv("TAVILY_API_KEY", "shell-only-secret")
    assert web.init_env_file().read_text() == original
    assert web.get_env_var_value("TAVILY_API_KEY") == "shell-only-secret"

    response = call(client, "refresh_env_table")
    assert response.status_code == 200
    table = response.json()["data"][0]
    assert table["headers"] == web.ENV_HEADERS
    assert ["LLM_API_KEY", web.MASKED, web.get_api_guide("LLM_API_KEY")] in table[
        "data"
    ]
    for secret in ("offline-only-secret", "shell-only-secret"):
        assert secret not in response.text
        assert secret not in client.get("/config").text

    values = {
        "LLM_PROVIDER": "openai_compatible",
        "API_BASE_URL": "http://127.0.0.1:8000/v1",
        "SEARCH_PROVIDER": "tavily,arxiv",
        "TAVILY_API_KEY": "file-only-secret",
        "SERPER_API_KEY": "  quotes ' # \\ and\nline breaks ",
        "EXECUTION_MODE": "local",
        "MAX_TOKENS_BUDGET": "123",
        "MAX_COST_USD": "0.25",
    }
    for key in values:
        assert web.is_api_related(key) and web.get_api_guide(key)
    table["data"] = [row for row in table["data"] if row[0] != "OTHER_VAR"]
    table["data"] += [[key, value, ""] for key, value in values.items()]
    with caplog.at_level(logging.INFO):
        response = call(client, "save_and_refresh_env_table", table, None)
    assert response.status_code == 200
    assert "Settings saved" in response.json()["data"][0]
    assert dotenv_values(web.ENV_FILE, interpolate=False) == {
        "LLM_API_KEY": "offline-only-secret",
        **values,
    }
    assert web.ENV_FILE.read_text().startswith("# Keep this comment\n")
    assert web.get_env_var_value("TAVILY_API_KEY") == "shell-only-secret"
    for secret in ("offline-only-secret", "file-only-secret", "shell-only-secret"):
        assert secret not in caplog.text + response.text

    saved = web.ENV_FILE.read_bytes()
    table["data"].append(["INVALID NAME", "value", ""])
    assert "Save failed" in call(client, "save_and_refresh_env_table", table, None).text
    assert web.ENV_FILE.read_bytes() == saved
    assert web.add_env_var("USER_OPTION", "new value")[0]
    assert web.delete_env_var("USER_OPTION")[0]
    assert "USER_OPTION" not in dotenv_values(web.ENV_FILE)


def test_log_and_pdf_downloads_use_real_file_routes(ui):
    app, client = ui
    endpoints = ("return_log_file", "return_paper_log_file", "return_paper_file")
    for endpoint in endpoints:
        response = call(client, endpoint)
        assert response.status_code == 500
        assert response.json()["error"]
    assert web.ENV_FILE.is_file()
    app.has_launched = True
    web.LOG_FILE = web._new_run_log(launcher.DETAILED_IDEA_MODE)
    web.PAPER_LOG = web._new_run_log(launcher.PAPER_MODE)
    pdf = (
        web.PROJECT_DIR
        / "vq"
        / "target_sections"
        / "one_layer_vq"
        / "iclr2025_conference.pdf"
    )
    pdf.parent.mkdir(parents=True)
    for endpoint, path, contents in zip(
        endpoints,
        (web.LOG_FILE, web.PAPER_LOG, pdf),
        (b"Research log", b"Paper log", b"%PDF-1.4\n"),
        strict=True,
    ):
        path.write_bytes(contents)
        file = call(client, endpoint).json()["data"][0]
        assert file["orig_name"] == path.name
        assert client.get(file["url"]).content == contents
        assert client.get(f"/gradio_api/file={path}").content == contents
    assert client.get(f"/gradio_api/file={web.ENV_FILE}").status_code == 403


def test_run_streams_logs_usage_and_errors_through_gradio_queue(ui, monkeypatch):
    _, client = ui
    web.ENV_FILE.write_text("EXECUTION_MODE=local\n", encoding="utf-8")
    assert client.get("/gradio_api/startup-events").status_code == 200
    release = threading.Event()
    outcomes = iter(("success", "error", "budget", "success", "success"))
    received = []

    def record(args, question, reference):
        outcome = next(outcomes)
        received.append((args.execution_mode, question, reference))
        tracker = get_active_tracker()
        assert global_state.START_FLAG is True
        with open(args.log_path, "a", encoding="utf-8") as stream:
            stream.write(LOG_START)
            stream.flush()
            tracker.record_response(
                {
                    "usage": {
                        "prompt_tokens": 7,
                        "completion_tokens": 3,
                        "total_tokens": 10,
                    }
                },
                model="offline",
                cost_usd=0.002,
            )
            if len(received) == 1:
                assert release.wait(timeout=4)
            stream.write(LOG_END)
        if outcome == "error":
            raise RuntimeError("failed <during setup>")
        if outcome == "budget":
            tracker.check_budget()

    monkeypatch.setattr(
        research_agent, "run_infer_plan", SimpleNamespace(main=record), raising=False
    )
    monkeypatch.setattr(
        research_agent,
        "run_infer_idea",
        SimpleNamespace(main=lambda args, reference: record(args, None, reference)),
        raising=False,
    )

    def paper_runner(*_):
        logging.getLogger("paper_agent.writing").info("Writing a paper offline")

    async def write(*args):
        paper_runner(*args)

    monkeypatch.setattr(
        paper_agent, "writing", SimpleNamespace(writing=write), raising=False
    )

    def stream(inputs, *, unblock=False):
        started = client.post(
            "/gradio_api/call/process_with_live_logs", json={"data": inputs}
        )
        assert started.status_code == 200
        event_id = started.json()["event_id"]
        if unblock:
            # Release the worker as soon as the generator has observed live usage.
            original = web.get_latest_logs

            def get_logs(*args, **kwargs):
                result = original(*args, **kwargs)
                release.set()
                return result

            monkeypatch.setattr(web, "get_latest_logs", get_logs)
        response = client.get(f"/gradio_api/call/process_with_live_logs/{event_id}")
        assert response.status_code == 200
        return [
            json.loads(line[6:])
            for line in response.text.splitlines()
            if line.startswith("data: [")
        ]

    updates = stream(web.EXAMPLES[0], unblock=True)
    assert "Processing..." in updates[0][0]
    assert any("Processing... | Prompt tokens: 7" in status for status, _ in updates)
    assert "status-success" in updates[-1][0]
    content = [message["content"] for message in updates[-1][1]]
    assert len(content) == 4
    assert "More detail from the same message." in content[1]
    assert "write_file(path=" in content[2]
    assert "File saved." in content[3]
    assert "Prompt tokens: 7" in updates[-1][0]
    assert global_state.START_FLAG is False

    failed = stream(["idea", "", launcher.DETAILED_IDEA_MODE])
    assert (
        "status-error" in failed[-1][0]
        and "failed &lt;during setup&gt;" in failed[-1][0]
    )
    assert global_state.START_FLAG is False
    web.ENV_FILE.write_text(
        "EXECUTION_MODE=local\nMAX_TOKENS_BUDGET=10\n", encoding="utf-8"
    )
    stopped = stream(["idea", "", launcher.DETAILED_IDEA_MODE])
    assert "status-error" in stopped[-1][0] and "100% used" in stopped[-1][0]
    assert global_state.START_FLAG is False
    assert not global_state.RUN_LOCK.locked()

    web.ENV_FILE.write_text("EXECUTION_MODE=local\n", encoding="utf-8")
    for example in web.EXAMPLES[1:]:
        assert "status-success" in stream(example)[-1][0]
        assert received[-1] == ("local", None, example[1])
    assert global_state.START_FLAG is False
    assert (
        "Writing a paper offline"
        in stream(["", "", launcher.PAPER_MODE])[-1][1][0]["content"]
    )
    assert global_state.START_FLAG is False
