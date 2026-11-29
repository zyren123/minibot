import assert from "node:assert/strict";
import test from "node:test";

import { parseGitPatch, splitHunkLines } from "../src/views/gitPatch.ts";

function compact(line) {
  return line && [line.kind, line.oldLine, line.newLine, line.text];
}

test("keeps context, significant whitespace, and both line numbers across Git hunks", () => {
  const patch = parseGitPatch([
    "diff --git a/src/app.py b/src/app.py",
    "index ac109d9..56f3833 100644",
    "--- a/src/app.py",
    "+++ b/src/app.py",
    "@@ -3,4 +3,5 @@ def app():",
    " \tbefore",
    "---old  ",
    "+++new\t",
    "+  extra\r",
    "",
    "  after ",
    "@@ -29 +30 @@",
    "-old",
    "+new",
    "",
  ].join("\n"));

  assert.equal(patch.binary, false);
  assert.deepEqual([patch.additions, patch.deletions], [3, 2]);
  assert.deepEqual(patch.metadata.slice(-2), ["--- a/src/app.py", "+++ b/src/app.py"]);
  assert.deepEqual(patch.hunks.map(({ header }) => header), ["@@ -3,4 +3,5 @@ def app():", "@@ -29 +30 @@"]);
  assert.deepEqual(patch.hunks.map(({ lines }) => lines.map(compact)), [
    [
      ["context", 3, 3, "\tbefore"],
      ["removed", 4, null, "--old  "],
      ["added", null, 4, "++new\t"],
      ["added", null, 5, "  extra\r"],
      ["context", 5, 6, ""],
      ["context", 6, 7, " after "],
    ],
    [["removed", 29, null, "old"], ["added", null, 30, "new"]],
  ]);
});

test("represents additions and deletions from an empty side without displaying line zero", () => {
  const { hunks } = parseGitPatch([
    "@@ -0,0 +1,2 @@", "+first", "+second",
    "@@ -8,2 +0,0 @@", "-eighth", "-ninth",
  ].join("\n"));
  assert.deepEqual(hunks.map(({ lines }) => lines.map(compact)), [
    [["added", null, 1, "first"], ["added", null, 2, "second"]],
    [["removed", 8, null, "eighth"], ["removed", 9, null, "ninth"]],
  ]);
});

test("pairs replacements only inside their change block and retains missing newline notes", () => {
  const note = "\\ No newline at end of file";
  const { hunks: [hunk] } = parseGitPatch([
    "@@ -11,6 +11,5 @@", " context", "-removed 1", "-removed 2", "+added 1",
    " middle", "-removed 3", "+added 2", "-removed 4", note, "+added 3",
  ].join("\n"));

  assert.deepEqual(splitHunkLines(hunk.lines).map(({ left, right }) => [compact(left), compact(right)]), [
    [["context", 11, 11, "context"], ["context", 11, 11, "context"]],
    [["removed", 12, null, "removed 1"], ["added", null, 12, "added 1"]],
    [["removed", 13, null, "removed 2"], null],
    [["context", 14, 13, "middle"], ["context", 14, 13, "middle"]],
    [["removed", 15, null, "removed 3"], ["added", null, 14, "added 2"]],
    [["removed", 16, null, "removed 4"], ["added", null, 15, "added 3"]],
    [["note", null, null, note], null],
  ]);

  const { hunks: [finalLine] } = parseGitPatch("@@ -1 +1 @@\n-old\n" + note + "\n+new\n" + note + "\n");
  assert.deepEqual(splitHunkLines(finalLine.lines).map(({ left, right }) => [left?.text, right?.text]), [
    ["old", "new"], [note, note],
  ]);
});

test("keeps mode-only changes and skips the encoded Git binary body", () => {
  assert.deepEqual(parseGitPatch("diff --git a/script b/script\nold mode 100644\nnew mode 100755\n"), {
    metadata: ["diff --git a/script b/script", "old mode 100644", "new mode 100755"],
    hunks: [], binary: false, additions: 0, deletions: 0,
  });
  const patch = parseGitPatch([
    "diff --git a/icon.png b/icon.png",
    "GIT binary patch", "literal 5", "KcmZQz00aO5", "",
    "diff --git a/file b/file", "@@ -0,0 +1 @@", "+text", "",
  ].join("\n"));
  assert.deepEqual(patch.metadata, ["diff --git a/icon.png b/icon.png", "GIT binary patch", "diff --git a/file b/file"]);
  assert.deepEqual(patch.hunks[0].lines.map(compact), [["added", null, 1, "text"]]);
  assert.equal(patch.binary, true);
  assert.equal(parseGitPatch("Binary files a/icon.png and b/icon.png differ\n").binary, true);
});

test("returns surplus marked lines after the hunk count as metadata", () => {
  const patch = parseGitPatch("@@ -2 +2 @@\n-old\n+new\n+++ b/file\n");
  assert.deepEqual(patch.metadata, ["+++ b/file"]);
  assert.equal(patch.additions, 1);
  assert.equal(patch.deletions, 1);
});
