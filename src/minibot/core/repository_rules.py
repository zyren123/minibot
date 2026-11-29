"""Repository instructions for the latest batch of local workspace paths."""

from pathlib import Path

from ..utils.path import resolve_project_root
from .tool_args import parse_tool_arguments


_FILE_TOOLS = {"read_file", "list_dir", "write_file", "edit_file"}


class RepositoryRules:
    def __init__(self, workdir: Path) -> None:
        self.workdir = workdir.resolve()
        self.root = resolve_project_root(self.workdir)

    def sources(self, tool: str, arguments: dict) -> tuple[str, ...]:
        target = arguments.get("path")
        if tool not in _FILE_TOOLS or not isinstance(target, str):
            return ()
        try:
            path = (self.workdir / target).resolve()
            if not path.is_relative_to(self.workdir):
                return ()
            directory = path if tool == "list_dir" else path.parent
            folders = (*reversed(directory.parents), directory)
            return tuple(
                (folder / "AGENTS.md").relative_to(self.root).as_posix()
                for folder in folders if folder != self.root and folder.is_relative_to(self.root)
                and self._is_rule(folder / "AGENTS.md")
            )
        except (OSError, RuntimeError, ValueError):
            return ()

    def scopes_for_batch(self, calls: list[tuple[str, str, str]]) -> list[str] | None:
        scopes: dict[str, None] = {}
        has_path_tool = False
        for _, name, raw in calls:
            args, _ = parse_tool_arguments(raw)
            if name in _FILE_TOOLS and args is not None:
                has_path_tool = True
                scopes.update(dict.fromkeys(self.sources(name, args)))
        return list(scopes) if has_path_tool else None

    def active_scopes(self, messages: list[dict]) -> list[str]:
        for message in reversed(messages):
            if message.get("role") == "user" and not message.get("answer_to_question_id"):
                break
            if "repository_rule_paths" in message:
                return message["repository_rule_paths"]
        return []

    def prompt(self, scopes: list[str]) -> str:
        sections = []
        for source in ("AGENTS.md", *scopes):
            rule = self.root / source
            if self._is_rule(rule):
                content = rule.read_text(encoding="utf-8").strip()
                if content:
                    sections.append(f"### {source}\n{content}")
        if not sections:
            return ""
        header = (
            "\n\n## Repository instructions\n"
            "Follow the rules for their directory. For shell work in a subdirectory, "
            "first inspect its path with list_dir or read_file so the corresponding rules are loaded.\n\n"
        )
        return header + "\n\n".join(sections)

    def _is_rule(self, path: Path) -> bool:
        return path.name == "AGENTS.md" and path.is_relative_to(self.root) and path.resolve() == path and path.is_file()
