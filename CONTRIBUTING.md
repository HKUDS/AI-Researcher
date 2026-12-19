# Contributing to AI-Researcher

Thank you for your interest in contributing to AI-Researcher! We welcome contributions from researchers, developers, and AI enthusiasts.

## How to contribute

1. **Fork** the repository on GitHub.
2. **Clone** your fork locally:
   ```bash
   git clone https://github.com/<your-username>/AI-Researcher.git
   cd AI-Researcher
   ```
3. **Create a branch** for your change:
   ```bash
   git checkout -b fix/your-topic
   ```
4. **Make your changes** — bug fixes, documentation improvements, and small enhancements are great first contributions.
5. **Commit** with a clear message describing what you changed and why.
6. **Push** to your fork and open a **Pull Request** against `HKUDS/AI-Researcher` `main`.

## Good first contributions

- Fix typos or broken links in the README or docs
- Improve installation or setup instructions
- Report or fix bugs listed in [Issues](https://github.com/HKUDS/AI-Researcher/issues)

## Local Checks

From the repository root, install `ruff`, `pytest`, and `python-dotenv` in a Python 3.11 environment, then run the CI checks.

```bash
ruff check tests/
ruff check --select E9,F63,F7,F82 research_agent paper_agent web_ai_researcher.py main_ai_researcher.py global_state.py
pytest -v
```

## Community

- [Slack](https://join.slack.com/t/ai-researchergroup/shared_invite/zt-30y5a070k-C0ajQt1zmVczFnfGkIicvA)
- [HKUDS community hub for WeChat and Feishu groups](https://github.com/HKUDS/.github/blob/main/profile/README.md)
- [GitHub Issues](https://github.com/HKUDS/AI-Researcher/issues)

Before starting large features, please open an issue to discuss your idea with the maintainers.
