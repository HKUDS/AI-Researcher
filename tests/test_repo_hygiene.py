import os
import re
import subprocess
from configparser import ConfigParser
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
WINDOWS_ILLEGAL = re.compile(r'[:*?"<>|\\\x00-\x1f]')
SECRET_PATTERN = r"(sk-proj-|ghp_|github_pat_|AIzaSy)[A-Za-z0-9_-]{20,}"


def test_root_license_matches_package_metadata():
    config = ConfigParser()
    config.read(ROOT / "setup.cfg", encoding="utf-8")
    assert config["metadata"]["license"] == "MIT"

    license_text = (ROOT / "LICENSE").read_text(encoding="utf-8")
    assert license_text.splitlines()[0] == "MIT License"
    assert "Copyright (c) 2025-2026 HKUDS" in license_text
    assert "Permission is hereby granted, free of charge" in license_text
    assert 'THE SOFTWARE IS PROVIDED "AS IS"' in license_text


def test_changelog_exists():
    assert (ROOT / "CHANGELOG.md").is_file()


@pytest.mark.parametrize("filename", ["README.md", "CONTRIBUTING.md"])
def test_docs_have_no_expired_discord_links(filename):
    document = (ROOT / filename).read_text(encoding="utf-8")
    for invite in ("zBNYTk5q2g", "ghSnKGkq"):
        assert f"discord.gg/{invite}" not in document


def test_tracked_paths_use_windows_safe_characters():
    result = subprocess.run(
        ["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, check=True
    )
    paths = os.fsdecode(result.stdout).split("\0")
    invalid_paths = [path for path in paths if WINDOWS_ILLEGAL.search(path)]
    assert not invalid_paths, f"Windows-incompatible paths: {invalid_paths!r}"


def test_tracked_text_has_no_hardcoded_credentials():
    # Print only paths so a failing check never prints suspected credentials.
    result = subprocess.run(
        ["git", "grep", "-I", "-l", "-z", "-E", "-e", SECRET_PATTERN, "--"],
        cwd=ROOT,
        capture_output=True,
        check=False,
    )
    assert result.returncode in (0, 1), os.fsdecode(result.stderr)
    matches = os.fsdecode(result.stdout).split("\0")[:-1]
    assert not matches, f"Possible hardcoded credentials in: {matches!r}"


def test_tracked_python_has_no_personal_paths():
    personal_paths = r"/(data2/(tjb)|Users/(tangjiabin)|(root|home)/(tjb))"
    result = subprocess.run(
        ["git", "grep", "-I", "-l", "-z", "-E", "-e", personal_paths, "--", "*.py"],
        cwd=ROOT,
        capture_output=True,
        check=False,
    )
    assert result.returncode in (0, 1), os.fsdecode(result.stderr)
    matches = os.fsdecode(result.stdout).split("\0")[:-1]
    assert not matches, f"Hardcoded personal paths in: {matches!r}"
