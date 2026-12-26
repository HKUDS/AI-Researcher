# Changelog

All notable changes to AI-Researcher are documented in this file. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### Added

- Add the unified `ai-researcher` CLI with secret-safe diagnostics, research and paper dry runs, and a WebUI launcher. List or inspect bundled instances and launch the collection scripts with `benchmark`.
- Track chat tokens and estimated USD costs in real time for research and paper generation, with optional JSON or JSONL reports and per-run token and cost limits that stop further requests when reached. [#49](https://github.com/HKUDS/AI-Researcher/issues/49)

- Added research-agent configuration for OpenAI, Anthropic, Gemini, DeepSeek, OpenRouter, Ollama, vLLM, and custom OpenAI-compatible endpoints. [#67](https://github.com/HKUDS/AI-Researcher/issues/67)
- Added configurable web and academic search with Tavily, Serper, legacy Bing, DuckDuckGo, Semantic Scholar, and arXiv. [#24](https://github.com/HKUDS/AI-Researcher/issues/24)
- Added native execution with `EXECUTION_MODE=local` and automatic Docker detection with `EXECUTION_MODE=auto`. Local execution uses the current Python environment or `LOCAL_PYTHON`. [#12](https://github.com/HKUDS/AI-Researcher/issues/12)

### Changed

- Updated dependency constraints and moved browser, media, WebUI, retrieval, and development dependencies into optional extras.
- Made multi-provider search the Markdown browser default. With no API keys, it tries DuckDuckGo, Semantic Scholar, and arXiv, and starts without the Bing key warning. [#24](https://github.com/HKUDS/AI-Researcher/issues/24)

### Fixed

- Make the installed `ai-researcher`, `paper-agent`, and `benchmark` console entry points callable.
- Repair Web GUI startup, mode dispatch, example selection, live conversation and usage updates, and log/PDF downloads with Gradio 5.
- Save Web GUI settings without logging credential values or copying inherited shell settings into `.env`. Apply saved values on the next run and document installation and local execution.
- Run research without the optional BrowserGym stack. Let paper generation read current research outputs, resume experiments from checkpoints, and report LaTeX compilation failures.

- Use exact Docker container names, refresh published ports when reusing containers, and report actionable Docker startup and connection errors.
- Handle local workplace paths in terminal and Markdown browser tools and fall back to `find` when `tree` is unavailable.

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
