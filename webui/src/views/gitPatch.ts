export type PatchLine = {
  kind: "context" | "added" | "removed" | "note";
  oldLine: number | null;
  newLine: number | null;
  text: string;
};

export type PatchHunk = { header: string; lines: PatchLine[] };

type GitPatch = {
  metadata: string[];
  hunks: PatchHunk[];
  binary: boolean;
  additions: number;
  deletions: number;
};

type HunkPosition = {
  hunk: PatchHunk;
  oldLine: number;
  newLine: number;
  oldRemaining: number;
  newRemaining: number;
};

const hunkHeader = /^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?:\s|$)/;

function readHunkLine(raw: string, position: HunkPosition): PatchLine | null {
  if (raw.startsWith("\\ ") && position.hunk.lines.length) {
    return { kind: "note", oldLine: null, newLine: null, text: raw };
  }
  if (raw[0] === "+" && position.newRemaining > 0) {
    position.newRemaining--;
    return { kind: "added", oldLine: null, newLine: position.newLine++, text: raw.slice(1) };
  }
  if (raw[0] === "-" && position.oldRemaining > 0) {
    position.oldRemaining--;
    return { kind: "removed", oldLine: position.oldLine++, newLine: null, text: raw.slice(1) };
  }
  if ((raw === "" || raw[0] === " ") && position.oldRemaining > 0 && position.newRemaining > 0) {
    position.oldRemaining--;
    position.newRemaining--;
    return { kind: "context", oldLine: position.oldLine++, newLine: position.newLine++, text: raw.slice(1) };
  }
  return null;
}

export function parseGitPatch(patch: string): GitPatch {
  const result: GitPatch = { metadata: [], hunks: [], binary: false, additions: 0, deletions: 0 };
  const rawLines = patch.split("\n");
  if (rawLines.at(-1) === "") rawLines.pop();

  let position: HunkPosition | null = null;
  let binaryBody = false;
  for (const raw of rawLines) {
    if (raw.startsWith("diff --git ")) binaryBody = false;
    if (binaryBody) continue;

    const match = hunkHeader.exec(raw);
    if (match) {
      const hunk: PatchHunk = { header: raw, lines: [] };
      position = {
        hunk, oldLine: Number(match[1]), newLine: Number(match[3]),
        oldRemaining: Number(match[2] ?? 1), newRemaining: Number(match[4] ?? 1),
      };
      result.hunks.push(hunk);
      continue;
    }

    if (position) {
      const line = readHunkLine(raw, position);
      if (line) {
        position.hunk.lines.push(line);
        if (line.kind === "added") result.additions++;
        if (line.kind === "removed") result.deletions++;
        continue;
      }
    }

    position = null;
    if (raw.trimEnd() === "GIT binary patch") {
      result.binary = true;
      binaryBody = true;
    } else if (/^Binary files .* differ\s*$/.test(raw)) {
      result.binary = true;
    }
    result.metadata.push(raw);
  }

  return result;
}

type SplitRow = { left: PatchLine | null; right: PatchLine | null };
type ChangedLine = { line: PatchLine; notes: PatchLine[] };

export function splitHunkLines(lines: PatchLine[]): SplitRow[] {
  const rows: SplitRow[] = [];
  const removed: ChangedLine[] = [];
  const added: ChangedLine[] = [];
  let previousChange: ChangedLine | undefined;

  function flushChanges() {
    for (let i = 0; i < Math.max(removed.length, added.length); i++) {
      const left = removed[i];
      const right = added[i];
      rows.push({ left: left?.line ?? null, right: right?.line ?? null });
      const leftNotes = left?.notes ?? [];
      const rightNotes = right?.notes ?? [];
      for (let j = 0; j < Math.max(leftNotes.length, rightNotes.length); j++) {
        rows.push({ left: leftNotes[j] ?? null, right: rightNotes[j] ?? null });
      }
    }
    removed.length = 0;
    added.length = 0;
  }

  for (const line of lines) {
    if (line.kind === "added" || line.kind === "removed") {
      previousChange = { line, notes: [] };
      (line.kind === "added" ? added : removed).push(previousChange);
    } else if (line.kind === "note" && previousChange) {
      previousChange.notes.push(line);
    } else {
      flushChanges();
      rows.push({ left: line, right: line });
      previousChange = undefined;
    }
  }
  flushChanges();
  return rows;
}
