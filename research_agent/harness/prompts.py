"""Compose system prompts with Markdown skills."""

from pathlib import Path


def compose_system_prompt(
    system_prompt: str | None, skill_paths: tuple[Path, ...]
) -> str | None:
    parts = [system_prompt.strip()] if system_prompt else []
    for path in skill_paths:
        path = path.expanduser()
        if path.is_dir():
            path /= "SKILL.md"
        if path.suffix.lower() not in {".md", ".markdown"}:
            continue
        try:
            parts.append(path.read_text(encoding="utf-8").strip())
        except (OSError, UnicodeError):
            continue
    return "\n\n".join(filter(None, parts)) or None
