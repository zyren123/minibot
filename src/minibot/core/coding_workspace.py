"""Git evidence for an explicitly dedicated local coding checkout."""

from dataclasses import dataclass
from pathlib import Path
import subprocess


@dataclass(frozen=True)
class ChangedFile:
    path: str
    status: str
    diff: str


class CodingWorkspace:
    def __init__(self, root: Path) -> None:
        self.root = root.resolve()

    def _git(self, *args: str, accepted: tuple[int, ...] = (0,)) -> str:
        try:
            result = subprocess.run(
                ["git", "--no-optional-locks", "--literal-pathspecs", "-C", str(self.root), *args],
                capture_output=True, timeout=30, check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ValueError(f"Could not inspect the coding checkout: {exc}") from exc
        if result.returncode not in accepted:
            detail = result.stderr.decode("utf-8", errors="replace").strip()
            raise ValueError(f"Could not inspect the coding checkout: {detail}")
        return result.stdout.decode("utf-8", errors="replace")

    def baseline(self) -> str:
        top = self._git("rev-parse", "--show-toplevel").rstrip("\n")
        if self.root != Path(top).resolve():
            raise ValueError("The coding workspace must be the root of its dedicated Git checkout.")
        if self._git("status", "--porcelain=v1", "-z", "--untracked-files=all"):
            raise ValueError("Start a coding run from a clean Git checkout.")
        return self._git("rev-parse", "--verify", "HEAD^{commit}").strip()

    def changes(self, base: str) -> list[ChangedFile]:
        options = ("--no-ext-diff", "--no-textconv", "--binary", "--no-renames", "--no-color")
        tracked = self._git("diff", *options, "--name-status", "-z", base, "--").split("\0")
        diffs = {
            path: ChangedFile(path, status, self._git("diff", *options, base, "--", path))
            for status, path in zip(tracked[::2], tracked[1::2])
        }
        untracked = self._git("ls-files", "--others", "--exclude-standard", "-z").split("\0")
        for path in filter(None, untracked):
            patch = self._git("diff", "--no-index", *options, "--", "/dev/null", path, accepted=(0, 1))
            previous = diffs.get(path)
            if previous:
                diffs[path] = ChangedFile(path, "M", previous.diff + patch)
            else:
                diffs[path] = ChangedFile(path, "A", patch)
        return list(diffs.values())
