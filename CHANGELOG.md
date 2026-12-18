# Changelog

All notable changes to AI-Researcher are documented in this file. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### Added

- 2026-12-18 — Added the root MIT license and README license badge. [#68](https://github.com/HKUDS/AI-Researcher/issues/68) · [#94](https://github.com/HKUDS/AI-Researcher/issues/94)
- 2026-12-18 — Added Python 3.11 CI with Ruff, offline regression tests, and checks for Windows-incompatible paths and hardcoded credentials.
- 2026-12-18 — Added this changelog and GitHub issue forms and pull request template.

### Changed

- 2026-12-18 — Refreshed README news, linked Feishu and WeChat to the HKUDS community hub, and removed expired Discord invites. [#26](https://github.com/HKUDS/AI-Researcher/issues/26)

### Fixed

- 2026-12-18 — Validate agent JSON, retain Survey Agent notes when final text is missing, and recover reference selections from the task metadata. [#61](https://github.com/HKUDS/AI-Researcher/issues/61)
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
