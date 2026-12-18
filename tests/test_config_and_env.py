import os
import runpy
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock

import dotenv

import main_ai_researcher as launcher
import paper_agent

ROOT = Path(__file__).resolve().parents[1]


def test_launcher_reads_root_env_from_another_directory(monkeypatch, tmp_path):
    assert launcher.ENV_FILE == ROOT / ".env"
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    env_file = project_dir / ".env"
    env_file.write_text("CATEGORY=rec\nINSTANCE_ID=file-instance\n", encoding="utf-8")
    launch_dir = tmp_path / "launch"
    launch_dir.mkdir()
    (launch_dir / ".env").write_text("CATEGORY=gnn\n", encoding="utf-8")

    monkeypatch.chdir(launch_dir)
    monkeypatch.setattr(launcher, "PROJECT_DIR", project_dir)
    monkeypatch.setattr(launcher, "ENV_FILE", env_file)
    monkeypatch.setattr(launcher.global_state, "INIT_FLAG", False)
    monkeypatch.setattr(os, "environ", {"INSTANCE_ID": "environment-instance"})

    async def check_working_directory(*_args):
        assert Path.cwd() == project_dir

    write_paper = AsyncMock(side_effect=check_working_directory)
    monkeypatch.setattr(paper_agent, "writing", SimpleNamespace(writing=write_paper), raising=False)

    launcher.main_ai_researcher("", "", "Paper Generation Agent")

    write_paper.assert_awaited_once_with("rec", "environment-instance")
    assert Path.cwd() == launch_dir
    assert launcher.global_state.INIT_FLAG is False


def test_research_constants_use_environment(monkeypatch):
    monkeypatch.setattr(dotenv, "load_dotenv", lambda: False)
    monkeypatch.setenv("COMPLETION_MODEL", "offline-test-model")
    monkeypatch.setenv("EVAL_MODE", " YeS ")
    monkeypatch.setenv("DEFAULT_LOG", "true")
    monkeypatch.setenv("FN_CALL", "off")

    config = runpy.run_path(str(ROOT / "research_agent" / "constant.py"))

    assert config["COMPLETION_MODEL"] == "offline-test-model"
    assert config["EVAL_MODE"] is True
    assert config["DEFAULT_LOG"] is False
    assert config["FN_CALL"] is False


def test_web_config_uses_existing_env_file(monkeypatch, tmp_path):
    env_file = tmp_path / ".env"
    original = "CATEGORY=rec\n"
    env_file.write_text(original, encoding="utf-8")
    monkeypatch.setattr(launcher, "ENV_FILE", env_file)
    monkeypatch.setattr(os, "environ", {"CATEGORY": "gnn", "INSTANCE_ID": "test-instance"})
    monkeypatch.setitem(sys.modules, "gradio", ModuleType("gradio"))

    web = runpy.run_path(str(ROOT / "web_ai_researcher.py"))
    settings = web["load_env_vars"]()

    assert settings["CATEGORY"] == ("rec", ".env file")
    assert settings["INSTANCE_ID"] == ("test-instance", "System")
    assert os.environ["CATEGORY"] == "rec"
    assert env_file.read_text(encoding="utf-8") == original


def test_section_composer_falls_back_to_bundled_template(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "path", sys.path.copy())
    client_module = ModuleType("benchmark_collection.utils.openai_utils")
    client_module.GPTClient = object
    monkeypatch.setitem(sys.modules, client_module.__name__, client_module)
    section = runpy.run_path(str(ROOT / "paper_agent" / "section_composer.py"))

    monkeypatch.setattr(section["random"], "choice", min)
    composer = SimpleNamespace(research_field="vq", section_name="abstract")
    template_dir = ROOT / "paper_agent" / "vq" / "writing_templates" / "abstract"
    expected = min(template_dir.glob("*_template.txt")).read_text(encoding="utf-8")

    assert expected.strip()
    assert section["SectionComposer"].get_random_template(composer) == expected


def test_platform_and_timeout_defaults_preserve_the_bundled_image(monkeypatch):
    monkeypatch.setattr(dotenv, "load_dotenv", lambda: False)
    for key in ("BASE_IMAGES", "PLATFORM", "COMMAND_TIMEOUT"):
        monkeypatch.delenv(key, raising=False)

    constants_path = str(ROOT / "research_agent" / "constant.py")
    config = runpy.run_path(constants_path)
    assert config["PLATFORM"] == "linux/amd64"
    assert config["BASE_IMAGES"] == "tjbtech1/airesearcher:v1"
    assert config["COMMAND_TIMEOUT"] == 600

    monkeypatch.setenv("PLATFORM", "")
    monkeypatch.setenv("COMMAND_TIMEOUT", "12.5")
    config = runpy.run_path(constants_path)
    assert config["PLATFORM"] == ""
    assert config["COMMAND_TIMEOUT"] == 12.5
