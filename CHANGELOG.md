# Changelog

All notable changes to AI-Researcher are documented in this file. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### Added

- Added a pluggable research harness protocol and registry, plus a built-in adapter with skill prompts, task events, and token budget tracking.
- Added harness selection to research runs, harness diagnostics to `ai-researcher doctor`, and `ai-researcher harness list` to show registered adapters and detected external binaries.
- Added a TrustedRouter provider preset for research, paper, and embedding requests, selected with `LLM_PROVIDER=trustedrouter` or a `trustedrouter/` model prefix.
- Registered Claude Code, Codex CLI, Pi Coding Agent, and OpenHarness adapters with streamed events, token budget tracking, session resumption, and task timeouts.
- Added a scientific MCP server over stdio with search, benchmark inspection, workspace file access, runtime diagnostics, and opt-in host command execution. Use `ai-researcher mcp config` to generate client configuration.
- Bundled five scientific workflow skills for literature surveys, ideation, experiment design, implementation, and paper writing. Browse them through `ai-researcher skills` or use them as MCP resources, prompts, or harness skills.
- Added staged research workflows for external harnesses with stage-specific skills, optional scientific MCP tools, session resumption, and per-run research summaries and manifests. Use `ai-researcher run --stages` to select a subset and `--dry-run` to inspect the plan.
- Added opt-in durable checkpoints with `ai-researcher run --checkpoint-dir` or `CHECKPOINT_DIR`. Resume an external harness workflow with `ai-researcher resume <run_id>` to reuse completed stages and cumulative token and cost totals. Use `ai-researcher checkpoints` to inspect and manage saved runs.
- Added durable replay of completed non-streaming LLM requests for MetaChain and the built-in harness. Replay validates the prompt and model and preserves usage across interruptions. The built-in workflow runs its tool steps again during resume. Thanks to @assass1nlike for the request checkpoint design in [#101](https://github.com/HKUDS/AI-Researcher/pull/101).
- Added external-harness LaTeX paper generation with bounded `pdflatex`/`bibtex` self-repair via `ai-researcher paper --harness` (`--workspace`, `--run-id`, `--output-dir`, `--max-repair-attempts`) and single-command `ai-researcher run --harness <name> --paper`. Updated `GPTClient` in `paper_agent` to resolve multi-provider LLM settings via `research_agent.llm_config`.

### Fixed

- Passed `--skip-git-repo-check`, `-s workspace-write`, and non-interactive `approvals_reviewer="auto_review"` defaults in the Codex CLI adapter unless overridden in `HARNESS_ARGS`, parsed `tool_call` items, and preserved `final_answer` messages over `commentary`.
- Added MCP tool annotations (`readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint`) so MCP clients can distinguish read-only scientific tools from host command execution.
- Preserved harness-authored `stages/<stage>.md` reports instead of overwriting them with short final messages, recorded modified workspace files per stage in `run_manifest.json`, and honored `LOCAL_ROOT` for external harness and checkpointed workspaces.
- Streamed external harness stage progress lines in the Web GUI live log panel and warned when `MAX_COST_USD` cannot account for unpriced models.

## [0.3.0] - 2026-12-27

### Added

- Added `ai-researcher doctor`, `run`, `paper`, and `ui` for credential-safe diagnostics, research and paper generation with dry runs, and Web GUI launch. Added `benchmark` commands to inspect bundled instances and launch collection scripts. [#118](https://github.com/HKUDS/AI-Researcher/pull/118)
- Added LLM routing for OpenAI, Anthropic, Gemini, DeepSeek, OpenRouter, Ollama, vLLM, and custom OpenAI-compatible endpoints. [#107](https://github.com/HKUDS/AI-Researcher/pull/107) · [#67](https://github.com/HKUDS/AI-Researcher/issues/67)
- Added configurable web and academic search with Tavily, Serper, legacy Bing, DuckDuckGo, Semantic Scholar, and arXiv. [#109](https://github.com/HKUDS/AI-Researcher/pull/109) · [#24](https://github.com/HKUDS/AI-Researcher/issues/24)
- Added native execution without Docker through `LocalSandbox` and automatic Docker detection with `EXECUTION_MODE=auto`. Local runs use the current Python environment or `LOCAL_PYTHON`. [#113](https://github.com/HKUDS/AI-Researcher/pull/113) · [#12](https://github.com/HKUDS/AI-Researcher/issues/12)
- Added real-time token and estimated cost tracking for research and paper generation, optional JSON or JSONL reports, and per-run limits that stop further requests when reached. [#114](https://github.com/HKUDS/AI-Researcher/pull/114) · [#49](https://github.com/HKUDS/AI-Researcher/issues/49)

### Changed

- Adopted PEP 621 project metadata, updated dependency constraints, and moved browser, media, Web GUI, retrieval, and development dependencies into optional extras. [#107](https://github.com/HKUDS/AI-Researcher/pull/107)
- Made multi-provider search the Markdown browser default, with keyless fallback through DuckDuckGo, Semantic Scholar, and arXiv. [#109](https://github.com/HKUDS/AI-Researcher/pull/109)
- Grouped README news by release and moved older announcements into a collapsible section. [#108](https://github.com/HKUDS/AI-Researcher/pull/108)
- Reworked the Gradio 5 Web GUI with live conversation and usage updates, workflow examples, and log and PDF downloads. [#115](https://github.com/HKUDS/AI-Researcher/pull/115)

### Fixed

- Fixed the installed `ai-researcher`, `paper-agent`, and `benchmark` console entry points. [#118](https://github.com/HKUDS/AI-Researcher/pull/118)
- Fixed Web GUI startup, mode dispatch, and example selection. Saved settings apply on the next run without logging credentials or persisting inherited shell values. [#115](https://github.com/HKUDS/AI-Researcher/pull/115)
- Fixed research runs without BrowserGym, experiment checkpoint resumption, and paper generation from current research outputs. LaTeX compilation failures now surface to the user. [#115](https://github.com/HKUDS/AI-Researcher/pull/115)
- Matched Docker containers by exact name, refreshed published ports on reuse, and improved startup and connection errors. [#113](https://github.com/HKUDS/AI-Researcher/pull/113)
- Fixed local workplace paths in terminal and Markdown browser tools and fell back to `find` when `tree` is unavailable. [#113](https://github.com/HKUDS/AI-Researcher/pull/113)

## [0.2.5] - 2026-12-19

### Added

- 2026-12-18 — Added the root MIT license and README license badge. [#68](https://github.com/HKUDS/AI-Researcher/issues/68) · [#94](https://github.com/HKUDS/AI-Researcher/issues/94) · [#104](https://github.com/HKUDS/AI-Researcher/pull/104)
- 2026-12-18 — Added Python 3.11 CI with Ruff, offline regression tests, and checks for Windows-incompatible paths and hardcoded credentials.
- 2026-12-18 — Added this changelog and GitHub issue forms and pull request template.

### Changed

- 2026-12-18 — Refreshed README news, linked Feishu and WeChat to the HKUDS community hub, and removed expired Discord invites. [#26](https://github.com/HKUDS/AI-Researcher/issues/26)
- 2026-12-19 — Added a contribution guide with local checks and community links, and fixed community QR rendering. [#95](https://github.com/HKUDS/AI-Researcher/pull/95)
- 2026-12-19 — Added a GitHub repository search quality gate with fallback and let the Prepare Agent prioritize validated GitHub repositories supplied by the user. [#50](https://github.com/HKUDS/AI-Researcher/issues/50) · [#52](https://github.com/HKUDS/AI-Researcher/pull/52)

### Fixed

- 2026-12-19 — Fixed errors in the FSQ example. [#86](https://github.com/HKUDS/AI-Researcher/pull/86)
- 2026-12-19 — Unified `--workplace`, `--conda_path`, and `--port` across all TCP server entrypoints. [#18](https://github.com/HKUDS/AI-Researcher/issues/18)
- 2026-12-19 — Handled missing tool calls in assistant messages and guarded completion parsing against unresolved awaitables. [#43](https://github.com/HKUDS/AI-Researcher/issues/43) · [#25](https://github.com/HKUDS/AI-Researcher/issues/25)
- 2026-12-18 — Validate agent JSON, retain Survey Agent notes when final text is missing, and recover reference selections from the task metadata. [#61](https://github.com/HKUDS/AI-Researcher/issues/61) · [#105](https://github.com/HKUDS/AI-Researcher/pull/105)
- 2026-12-18 — Bound command execution and socket waits with `COMMAND_TIMEOUT`, return partial output on timeout, and trace command start and outcome. [#62](https://github.com/HKUDS/AI-Researcher/issues/62)
- 2026-12-18 — Route Method Design to the detailed-idea workflow, bypass terminal cache prompts in WebUI runs, and restore run state on failure. [#84](https://github.com/HKUDS/AI-Researcher/issues/84)
- 2026-12-18 — Remove machine-specific paths and allow Docker to select the platform when `PLATFORM` is empty. [#28](https://github.com/HKUDS/AI-Researcher/issues/28) · [#58](https://github.com/HKUDS/AI-Researcher/issues/58) · [#94](https://github.com/HKUDS/AI-Researcher/issues/94)
- 2026-11-23 — Fixed root `.env` loading during local startup, renamed paper templates for Windows checkout, and fixed terminal output encoding. [#103](https://github.com/HKUDS/AI-Researcher/pull/103)

### Security

- 2026-11-23 — Removed hardcoded credentials from source. [#103](https://github.com/HKUDS/AI-Researcher/pull/103)

## [0.2.0] - 2025-06-06

Historical baseline recorded in `setup.cfg`.

### Added

- AI-Researcher framework for automated research and manuscript writing.
- Web interface, benchmark datasets, and benchmark construction pipeline.
