import json
import os
import runpy
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path
from unittest.mock import Mock

import pytest
from test_agent_resilience import ROOT, stub

import global_state
import main_ai_researcher as launcher
from paper_agent import cli as paper_cli
from paper_agent import harness_paper, tex_writer
from paper_agent.harness_paper import (
    PaperGenerationRequest,
    find_latest_harness_workspace,
    generate_paper_with_harness,
    parse_repair_attempts,
    resolve_paper_workspace,
)
from paper_agent.tex_writer import LatexCompileResult, compile_latex_detailed
from research_agent import cli as research_cli
from research_agent.checkpoints import CheckpointStore, compute_run_fingerprint
from research_agent.harness import CodexCliHarness, HarnessConfig
from research_agent.token_budget import (
    BudgetExceededError,
    TokenBudgetTracker,
    use_tracker,
)

CANARY = "paper-secret-canary/42"


def _which_with_latex(real_which):
    def _which(name, *, path=None):
        if name in {"pdflatex", "bibtex"}:
            return f"/usr/bin/{name}"
        return real_which(name, path=path)

    return _which


def _make_fake_codex(tmp_path: Path, body: str) -> Path:
    binary = tmp_path / "codex"
    binary.write_text(f"#!{sys.executable}\n" + textwrap.dedent(body), encoding="utf-8")
    binary.chmod(0o700)
    return binary


def _make_workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "workspace"
    (ws / "stages").mkdir(parents=True)
    (ws / "research_report.md").write_text(
        f"# Report\n\nObserved accuracy: 0.9280 ({CANARY}).\n", encoding="utf-8"
    )
    (ws / "experiment_results.md").write_text(
        "| Method | Acc |\n|---|---|\n| Baseline | 0.9280 |\n", encoding="utf-8"
    )
    (ws / "results.json").write_text('{"accuracy": 0.9280}\n', encoding="utf-8")
    (ws / "stages" / "survey.md").write_text("Survey notes.\n", encoding="utf-8")
    (ws / "plot.png").write_bytes(b"\x89PNG\r\n\x1a\nfake")
    (ws / ".env").write_text(f"OPENAI_API_KEY={CANARY}\n", encoding="utf-8")
    return ws


def test_parse_repair_attempts_validation():
    assert parse_repair_attempts(None) == 2
    assert parse_repair_attempts("") == 2
    assert parse_repair_attempts("0") == 0
    assert parse_repair_attempts("5") == 5
    for bad in ("-1", "6", "two"):
        with pytest.raises(ValueError, match="PAPER_MAX_REPAIR_ATTEMPTS"):
            parse_repair_attempts(bad)


def test_compile_latex_detailed_handles_preflight_bibtex_and_errors(tmp_path, monkeypatch):
    missing = compile_latex_detailed(tmp_path, "missing.tex")
    assert not missing.ok and missing.step == "preflight"

    tex = tmp_path / "paper.tex"
    tex.write_text(r"\documentclass{article}\begin{document}Hi\end{document}", encoding="utf-8")
    monkeypatch.setattr(tex_writer.shutil, "which", lambda _: None)
    no_tex = compile_latex_detailed(tmp_path, "paper.tex")
    assert not no_tex.ok and "pdflatex is required" in no_tex.error

    monkeypatch.setattr(tex_writer.shutil, "which", lambda name: f"/usr/bin/{name}")
    calls = []

    def fake_run(cmd, *, cwd, capture_output, text, errors, timeout):
        calls.append(cmd[0])
        if cmd[0] == "pdflatex":
            out_dir = Path(next(a for a in cmd if a.startswith("-output-directory=")).split("=", 1)[1])
            (out_dir / "paper.aux").write_text("\\bibdata{paper}\n\\citation{a}\n", encoding="utf-8")
            (out_dir / "paper.pdf").write_bytes(b"%PDF-1.5\nfake pdf")
        return subprocess.CompletedProcess(cmd, 0, "Output written on paper.pdf", "")

    (tmp_path / "paper.bib").write_text("@article{a, title={A}}\n", encoding="utf-8")
    monkeypatch.setattr(tex_writer.subprocess, "run", fake_run)
    ok = compile_latex_detailed(tmp_path, "paper.tex")
    assert ok.ok and ok.pdf_path == (tmp_path / "paper.pdf").resolve()
    assert ok.pdf_path.read_bytes().startswith(b"%PDF-")
    assert calls == ["pdflatex", "bibtex", "pdflatex", "pdflatex"]

    # Skip bibtex when .aux has no \bibdata command
    calls.clear()

    def no_bibdata_run(cmd, *, cwd, capture_output, text, errors, timeout):
        calls.append(cmd[0])
        out_dir = Path(next(a for a in cmd if a.startswith("-output-directory=")).split("=", 1)[1])
        (out_dir / "paper.aux").write_text("\\relax\n", encoding="utf-8")
        (out_dir / "paper.pdf").write_bytes(b"%PDF-1.5\nno bib")
        return subprocess.CompletedProcess(cmd, 0, "ok", "")

    monkeypatch.setattr(tex_writer.subprocess, "run", no_bibdata_run)
    assert compile_latex_detailed(tmp_path, "paper.tex").ok
    assert calls == ["pdflatex", "pdflatex", "pdflatex"]

    # Surface error excerpt from .log on failure
    def fail_run(cmd, *, cwd, capture_output, text, errors, timeout):
        out_dir = Path(next(a for a in cmd if a.startswith("-output-directory=")).split("=", 1)[1])
        (out_dir / "paper.log").write_text("! Undefined control sequence.\nl.12 \\badcmd\n", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 1, "Transcript written on paper.log", "")

    monkeypatch.setattr(tex_writer.subprocess, "run", fail_run)
    failed = compile_latex_detailed(tmp_path, "paper.tex")
    assert not failed.ok and failed.step == "pdflatex (pass 1)"
    assert "Undefined control sequence" in failed.log


def test_generate_paper_drafts_repairs_and_publishes_pdf(tmp_path, monkeypatch):
    ws = _make_workspace(tmp_path)
    out = ws / "paper"
    published = tmp_path / "published" / "iclr2025_conference.pdf"
    log_path = tmp_path / "paper.log"
    binary = _make_fake_codex(
        tmp_path,
        """
        import json, sys
        from pathlib import Path

        args = sys.argv[1:]
        prompt = sys.stdin.read()
        is_resume = len(args) >= 3 and args[1] == "resume"
        Path("paper").mkdir(exist_ok=True)
        Path(f"paper/call-{'repair' if is_resume else 'draft'}.json").write_text(
            json.dumps({"args": args[:4], "prompt": prompt}), encoding="utf-8"
        )
        if not is_resume:
            Path("paper/paper.tex").write_text("```latex\\n\\\\badmacro\\n```\\n", encoding="utf-8")
            Path("paper/paper.bib").write_text("```bibtex\\n@article{k, title={T}}\\n```\\n", encoding="utf-8")
        else:
            Path("paper/paper.tex").write_text("\\\\documentclass{article}\\\\begin{document}Fixed\\\\end{document}\\n", encoding="utf-8")
        print(json.dumps({"type": "thread.started", "thread_id": "sess-paper"}))
        print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "Done"}}))
        print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 5}}))
        """,
    )
    monkeypatch.setattr(harness_paper.shutil, "which", _which_with_latex(shutil.which))

    def fake_compile(project_dir, main_tex):
        content = (Path(project_dir) / main_tex).read_text(encoding="utf-8")
        assert "```" not in content
        if "\\badmacro" in content:
            return LatexCompileResult(
                ok=False,
                step="pdflatex (pass 1)",
                log=f"! Undefined control sequence \\badmacro ({CANARY})",
                error="pdflatex failed on pass 1",
            )
        pdf = Path(project_dir) / "paper.pdf"
        pdf.write_bytes(b"%PDF-1.5\ncompiled")
        return LatexCompileResult(ok=True, pdf_path=pdf, step="completed", log="ok")

    monkeypatch.setattr(harness_paper, "compile_latex_detailed", fake_compile)
    env = {"PATH": str(binary.parent), "FIXTURE_SECRET": CANARY, "TOKEN_USAGE_LOG": "false"}
    adapter = CodexCliHarness(HarnessConfig(harness="codex", binary=str(binary)))
    tracker = TokenBudgetTracker.from_env(env)
    with use_tracker(tracker):
        result = generate_paper_with_harness(
            PaperGenerationRequest(
                workspace=ws,
                output_dir=out,
                harness="codex",
                log_path=log_path,
                publish_pdf_path=published,
            ),
            adapter=adapter,
            env=env,
        )

    assert result.ok
    assert result.repair_attempts == 1
    assert result.session_id == "sess-paper"
    assert Path(result.pdf_path).read_bytes().startswith(b"%PDF-")
    assert published.read_bytes().startswith(b"%PDF-")
    assert (out / "figures" / "plot.png").is_file()
    assert "```" not in (out / "paper.bib").read_text(encoding="utf-8")
    assert result.usage_snapshot["total_tokens"] == 30

    draft_call = json.loads((out / "call-draft.json").read_text(encoding="utf-8"))
    repair_call = json.loads((out / "call-repair.json").read_text(encoding="utf-8"))
    assert ".env" not in draft_call["prompt"]
    assert CANARY not in draft_call["prompt"]
    assert "figures/plot.png" in draft_call["prompt"]
    assert repair_call["args"][1:3] == ["resume", "sess-paper"]
    assert "Undefined control sequence" in repair_call["prompt"]
    manifest_text = (out / "paper_manifest.json").read_text(encoding="utf-8")
    assert CANARY not in manifest_text + log_path.read_text(encoding="utf-8")
    assert "[codex] paper PDF compiled:" in log_path.read_text(encoding="utf-8")


def test_generate_paper_exhausted_repairs_and_budget_breach(tmp_path, monkeypatch):
    ws = _make_workspace(tmp_path)
    binary = _make_fake_codex(
        tmp_path,
        """
        import json, sys
        from pathlib import Path
        sys.stdin.read()
        Path("paper.tex").write_text("\\\\broken", encoding="utf-8")
        print(json.dumps({"type": "thread.started", "thread_id": "sess-fail"}))
        print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "Tried"}}))
        print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 8, "output_tokens": 4}}))
        """,
    )
    monkeypatch.setattr(harness_paper.shutil, "which", _which_with_latex(shutil.which))
    monkeypatch.setattr(
        harness_paper,
        "compile_latex_detailed",
        lambda *_, **__: LatexCompileResult(
            ok=False, step="pdflatex (pass 1)", log="! Broken", error="compile failed"
        ),
    )
    env = {"PATH": str(binary.parent), "TOKEN_USAGE_LOG": "false"}
    out = tmp_path / "external-paper-out"
    res = generate_paper_with_harness(
        PaperGenerationRequest(
            workspace=ws, output_dir=out, harness="codex", max_repair_attempts=1
        ),
        adapter=CodexCliHarness(HarnessConfig(harness="codex", binary=str(binary))),
        env=env,
    )
    assert not res.ok and res.status == "failed" and res.repair_attempts == 1
    assert res.pdf_path is None and (out / "paper_manifest.json").is_file()

    tracker = TokenBudgetTracker.from_env({**env, "MAX_TOKENS_BUDGET": "10"})
    with use_tracker(tracker), pytest.raises(BudgetExceededError):
        generate_paper_with_harness(
            PaperGenerationRequest(workspace=ws, output_dir=tmp_path / "budget-out", harness="codex"),
            adapter=CodexCliHarness(HarnessConfig(harness="codex", binary=str(binary))),
            env=env,
        )
    assert json.loads((tmp_path / "budget-out" / "paper_manifest.json").read_text())["status"] == "budget_exceeded"


def test_workspace_resolution_via_explicit_checkpoint_and_latest(tmp_path):
    root = tmp_path / "runs"
    older = root / "harness" / "vq" / "one_layer_vq" / "workplace" / "run-old"
    newer_failed = root / "harness" / "vq" / "one_layer_vq" / "workplace" / "run-failed"
    older.mkdir(parents=True)
    newer_failed.mkdir(parents=True)
    (older / "run_manifest.json").write_text('{"status": "completed"}', encoding="utf-8")
    (newer_failed / "run_manifest.json").write_text('{"status": "failed"}', encoding="utf-8")
    assert find_latest_harness_workspace(root, "vq", "one_layer_vq") == older.resolve()
    assert (
        resolve_paper_workspace(
            category="vq", instance_id="one_layer_vq", local_root=root, project_root=tmp_path
        )
        == older.resolve()
    )

    ckpt_dir = tmp_path / "ckpts"
    store = CheckpointStore(ckpt_dir)
    fp = compute_run_fingerprint({"mode": "plan"})
    with store.run_lease("run-ckpt", fp, workplace=newer_failed, request={}):
        pass
    assert (
        resolve_paper_workspace(run_id="run-ckpt", checkpoint_dir=ckpt_dir)
        == newer_failed.resolve()
    )
    with pytest.raises(ValueError, match="No harness research workspace"):
        resolve_paper_workspace(category="gnn", instance_id="missing", project_root=tmp_path)


def test_cli_paper_and_run_with_paper_integration(tmp_path, monkeypatch, capsys):
    binary = _make_fake_codex(
        tmp_path,
        """
        import json, os, sys
        from pathlib import Path
        sys.stdin.read()
        stage = os.environ["AI_RESEARCHER_STAGE"]
        if stage == "paper":
            Path("paper").mkdir(exist_ok=True)
            Path("paper/paper.tex").write_text("\\\\documentclass{article}\\\\begin{document}OK\\\\end{document}", encoding="utf-8")
        print(json.dumps({"type": "thread.started", "thread_id": f"t-{stage}"}))
        print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": f"{stage} done"}}))
        print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 4, "output_tokens": 2}}))
        """,
    )
    bench = tmp_path / "benchmark" / "final" / "vq" / "one_layer_vq.json"
    bench.parent.mkdir(parents=True)
    bench.write_text('{"task1": "Idea", "source_papers": ["Ref"]}', encoding="utf-8")
    (tmp_path / "research_agent").mkdir()
    monkeypatch.setattr(launcher, "PROJECT_DIR", tmp_path)
    monkeypatch.setattr(launcher, "ENV_FILE", tmp_path / ".env")
    monkeypatch.setattr(research_cli, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(
        os,
        "environ",
        {
            "PATH": str(binary.parent),
            "LOCAL_ROOT": str(tmp_path / "local-runs"),
            "TOKEN_USAGE_LOG": "false",
        },
    )
    monkeypatch.setattr(research_cli.shutil, "which", _which_with_latex(shutil.which))
    monkeypatch.setattr(harness_paper.shutil, "which", _which_with_latex(shutil.which))

    def fake_compile(project_dir, main_tex):
        pdf = Path(project_dir) / "paper.pdf"
        pdf.write_bytes(b"%PDF-1.5\ncli")
        return LatexCompileResult(ok=True, pdf_path=pdf, step="completed", log="ok")

    monkeypatch.setattr(harness_paper, "compile_latex_detailed", fake_compile)

    # Reject --paper on builtin harness
    assert research_cli.cli(["run", "--harness", "builtin", "--paper", "--dry-run"]) == 2
    assert "--paper requires an external harness" in capsys.readouterr().err

    # Dry-run plans for both run --paper and paper --harness
    assert (
        research_cli.cli(
            ["run", "--harness", "codex", "--stages", "survey", "--paper", "--dry-run", "--json"]
        )
        == 0
    )
    run_plan = json.loads(capsys.readouterr().out)
    assert run_plan["generate_paper"] is True and run_plan["paper_max_repair_attempts"] == 2

    for entry, prefix in ((research_cli.cli, ["paper"]), (paper_cli.cli, [])):
        assert entry([*prefix, "--harness", "codex", "--dry-run", "--json"]) == 0
        paper_plan = json.loads(capsys.readouterr().out)
        assert paper_plan["effective_harness"] == "codex"
        assert paper_plan["max_repair_attempts"] == 2

    # End-to-end single command: run --harness codex --stages survey --paper
    assert (
        research_cli.cli(
            ["run", "--harness", "codex", "--stages", "survey", "--no-mcp", "--paper"]
        )
        == 0
    )
    run_out = capsys.readouterr().out
    assert "Paper PDF:" in run_out and "paper.pdf" in run_out
    assert global_state.LAST_PAPER_PDF and Path(global_state.LAST_PAPER_PDF).is_file()

    # Follow-up standalone `ai-researcher paper --harness codex` auto-discovers latest workspace
    assert research_cli.cli(["paper", "--harness", "codex", "--no-mcp"]) == 0
    assert "Paper PDF:" in capsys.readouterr().out


def test_gpt_client_resolves_multi_provider_config(monkeypatch):
    captured = {}

    class FakeAsyncClient:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    stub(
        monkeypatch,
        "openai",
        AsyncClient=FakeAsyncClient,
        RateLimitError=Exception,
        APITimeoutError=Exception,
        APIConnectionError=Exception,
    )
    stub(monkeypatch, "backoff", on_exception=lambda *_, **__: lambda fn: fn, expo=Mock())
    stub(monkeypatch, "tiktoken", encoding_for_model=Mock())
    module = runpy.run_path(str(ROOT / "benchmark_collection/utils/openai_utils.py"))
    client_cls = module["GPTClient"]

    monkeypatch.setenv("LLM_PROVIDER", "ollama")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    client_cls(model="qwen3:8b")
    assert captured["base_url"] == "http://localhost:11434/v1"
    assert captured["api_key"] == "local-no-key-required"

    captured.clear()
    monkeypatch.setenv("LLM_PROVIDER", "deepseek")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds-secret")
    client_cls(model="deepseek-chat")
    assert captured["base_url"] == "https://api.deepseek.com"
    assert captured["api_key"] == "ds-secret"


def test_recovers_nested_paper_tex_and_bib(tmp_path, monkeypatch):
    ws = _make_workspace(tmp_path)
    out = ws / "paper"
    binary = _make_fake_codex(
        tmp_path,
        """
        import json, sys
        from pathlib import Path
        sys.stdin.read()
        nested = Path("paper/paper")
        nested.mkdir(parents=True, exist_ok=True)
        (nested / "paper.tex").write_text("\\\\documentclass{article}\\\\begin{document}Nested\\\\end{document}", encoding="utf-8")
        (nested / "paper.bib").write_text("@article{k, title={Nested}}\\n", encoding="utf-8")
        print(json.dumps({"type": "thread.started", "thread_id": "sess-nested"}))
        print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "Wrote nested"}}))
        print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 5, "output_tokens": 3}}))
        """,
    )
    monkeypatch.setattr(harness_paper.shutil, "which", _which_with_latex(shutil.which))

    def fake_compile(project_dir, main_tex):
        assert (Path(project_dir) / main_tex).is_file()
        assert (Path(project_dir) / "paper.bib").is_file()
        pdf = Path(project_dir) / "paper.pdf"
        pdf.write_bytes(b"%PDF-1.5\nrecovered")
        return LatexCompileResult(ok=True, pdf_path=pdf, step="completed", log="ok")

    monkeypatch.setattr(harness_paper, "compile_latex_detailed", fake_compile)
    result = generate_paper_with_harness(
        PaperGenerationRequest(workspace=ws, output_dir=out, harness="codex"),
        adapter=CodexCliHarness(HarnessConfig(harness="codex", binary=str(binary))),
        env={"PATH": str(binary.parent), "TOKEN_USAGE_LOG": "false"},
    )
    assert result.ok and result.repair_attempts == 0
    assert Path(result.pdf_path).read_bytes().startswith(b"%PDF-")
    assert result.bib_path == str((out / "paper.bib").resolve())
