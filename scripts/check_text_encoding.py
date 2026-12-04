"""Require explicit encoding for Python filesystem text I/O."""

import ast
from codecs import lookup
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NON_TEXT_OPEN_MODULES = {"tarfile", "zipfile", "os"}
BUILTIN_OPEN = {"open", "io.open", "builtins.open", "os.fdopen"}
ENCODING_POSITIONS = {"read_text": 0, "write_text": 1}


def argument(call: ast.Call, name: str, position: int) -> ast.expr | None:
    return next(
        (keyword.value for keyword in call.keywords if keyword.arg == name),
        call.args[position] if len(call.args) > position else None,
    )


def text_encoding_issue(call: ast.Call) -> str | None:
    func = call.func
    name = ast.unparse(func)
    if isinstance(func, ast.Attribute) and func.attr in ENCODING_POSITIONS:
        encoding = argument(call, "encoding", ENCODING_POSITIONS[func.attr])
    else:
        if name in BUILTIN_OPEN:
            mode_position, encoding_position = 1, 3
        elif isinstance(func, ast.Attribute) and func.attr == "open":
            if isinstance(func.value, ast.Name) and func.value.id in NON_TEXT_OPEN_MODULES:
                return None
            mode_position, encoding_position = 0, 2
        else:
            return None

        mode = argument(call, "mode", mode_position)
        if isinstance(mode, ast.Constant) and isinstance(mode.value, str) and "b" in mode.value:
            return None
        encoding = argument(call, "encoding", encoding_position)

    if encoding is None or isinstance(encoding, ast.Constant) and encoding.value is None:
        return "specify encoding for text file I/O"
    if isinstance(encoding, ast.Constant) and isinstance(encoding.value, str):
        try:
            if lookup(encoding.value).name == "utf-8":
                return None
        except LookupError:
            if encoding.value != "locale":
                return "use a recognized text encoding"
    return "use UTF-8 or mark an external format with # external-encoding: <reason>"


def main() -> int:
    issues = []
    paths = list(ROOT.glob("*.py"))
    for folder in ("src", "scripts", "hooks", "tests"):
        paths.extend((ROOT / folder).rglob("*.py"))
    for path in sorted(paths):
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(path))
        lines = source.splitlines()
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not (issue := text_encoding_issue(node)):
                continue
            if issue.startswith("use UTF-8") and any(
                line.partition("# external-encoding:")[2].strip()
                for line in lines[node.lineno - 1:node.end_lineno]
            ):
                continue
            issues.append(f"{path.relative_to(ROOT)}:{node.lineno}: {issue}")
    for issue in issues:
        print(issue)
    return int(bool(issues))


if __name__ == "__main__":
    raise SystemExit(main())
