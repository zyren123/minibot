import { useEffect, useId, useMemo, useRef, useState, type UIEvent } from "react";
import { createPortal } from "react-dom";
import { AlignJustify, ArrowDown, ArrowUp, Check, Columns2, Copy, FileCode2, GitCompare, X } from "lucide-react";
import { IconButton } from "../components/IconButton";
import { useI18n } from "../lib/i18n";
import type { DurableRunDetail } from "../lib/types";
import { parseGitPatch, splitHunkLines, type PatchLine } from "./gitPatch";
import "./gitDiffViewer.css";

type Layout = "split" | "unified";
type Side = "left" | "right";

const WIDE_VIEW = "(min-width: 850px)";

function CodeLine({ line, side }: { line: PatchLine | null; side?: Side }) {
  const lineNumbers = side === "left" ? [line?.oldLine] : side === "right" ? [line?.newLine] : [line?.oldLine, line?.newLine];
  const marker = line?.kind === "added" ? "+" : line?.kind === "removed" ? "−" : "";
  return (
    <div className="git-diff-code-line" data-kind={line?.kind ?? "gap"}>
      {lineNumbers.map((number, index) => (
        <span key={index} className="git-diff-gutter" aria-hidden="true" data-line-number={number ?? undefined}>{number}</span>
      ))}
      <span className="git-diff-mark" aria-hidden="true">{marker}</span>
      <code>{line?.text}</code>
    </div>
  );
}

function FileName({ path }: { path: string }) {
  const divider = path.lastIndexOf("/");
  return (
    <span className="git-diff-filename">
      <strong>{path.slice(divider + 1)}</strong>
      {divider >= 0 ? <span>{path.slice(0, divider)}</span> : null}
    </span>
  );
}

export function GitDiffViewer({
  git, initialPath, copyText, onClose,
}: {
  git: NonNullable<DurableRunDetail["git"]>;
  initialPath: string;
  copyText: (text: string) => Promise<void>;
  onClose: () => void;
}) {
  const { t } = useI18n();
  const titleId = useId();
  const dialog = useRef<HTMLDialogElement>(null);
  const title = useRef<HTMLHeadingElement>(null);
  const scrollArea = useRef<HTMLDivElement>(null);
  const rightScrollArea = useRef<HTMLDivElement>(null);
  const [selectedPath, setSelectedPath] = useState(initialPath);
  const [preferredLayout, setPreferredLayout] = useState<Layout>("split");
  const [wide, setWide] = useState(() => window.matchMedia(WIDE_VIEW).matches);
  const [hunk, setHunk] = useState(0);
  const [copyStatus, setCopyStatus] = useState<"copied" | "failed" | null>(null);
  const layout = wide ? preferredLayout : "unified";
  const file = git.files.find((item) => item.path === selectedPath) ?? git.files[0];
  const patch = useMemo(() => parseGitPatch(file.diff), [file.diff]);
  const splitRows = useMemo(
    () => layout === "split" ? patch.hunks.map(({ lines }) => splitHunkLines(lines)) : [],
    [layout, patch],
  );
  const activeHunk = Math.min(hunk, Math.max(0, patch.hunks.length - 1));

  useEffect(() => {
    const element = dialog.current;
    if (element && !element.open) {
      element.showModal();
      title.current?.focus({ preventScroll: true });
    }
  }, []);

  useEffect(() => {
    const media = window.matchMedia(WIDE_VIEW);
    function onChange(event: MediaQueryListEvent) { setWide(event.matches); }
    media.addEventListener("change", onChange);
    return () => media.removeEventListener("change", onChange);
  }, []);

  function selectFile(path: string) {
    if (path === file.path) return;
    setSelectedPath(path);
    setHunk(0);
    setCopyStatus(null);
  }

  function goToHunk(index: number) {
    const scroll = scrollArea.current;
    const target = scroll?.querySelector<HTMLElement>(`[data-hunk="${index}"]`);
    if (!scroll || !target) return;
    setHunk(index);
    scroll.scrollTo({ top: target.offsetTop });
    rightScrollArea.current?.scrollTo({ top: target.offsetTop });
  }

  function syncScroll(event: UIEvent<HTMLDivElement>, side: Side) {
    const partner = side === "left" ? rightScrollArea.current : scrollArea.current;
    const top = event.currentTarget.scrollTop;
    if (partner && partner.scrollTop !== top) partner.scrollTop = top;
  }

  function renderCode(side?: Side) {
    return (
      <div className="git-diff-scroll" ref={side === "right" ? rightScrollArea : scrollArea} role="region"
        aria-label={t(side === "left" ? "chat.gitDiff.before" : side === "right" ? "chat.gitDiff.after" : "chat.runs.diff")}
        tabIndex={0} data-layout={layout} data-side={side} onScroll={side ? (event) => syncScroll(event, side) : undefined}>
        <div className="git-diff-hunks">
          {patch.hunks.map(({ header, lines }, index) => {
            const rows = side ? splitRows[index].map((row) => row[side]) : lines;
            return (
              <section className="git-diff-hunk" key={index} data-hunk={index} aria-label={header}>
                <div className="git-diff-hunk-range" data-active={activeHunk === index ? "true" : undefined}>{header}</div>
                {rows.map((line, row) => <CodeLine key={row} line={line} side={side} />)}
              </section>
            );
          })}
        </div>
      </div>
    );
  }

  function changeLayout(next: Layout) {
    if (next === preferredLayout) return;
    setPreferredLayout(next);
    requestAnimationFrame(() => goToHunk(activeHunk));
  }

  function copyPatch() {
    void copyText(file.diff).then(() => setCopyStatus("copied"), () => setCopyStatus("failed"));
  }

  const notes = patch.metadata.filter((line) => !line.startsWith("diff --git ") && !line.startsWith("index "));

  return createPortal(
    <dialog className="git-diff-dialog" ref={dialog} aria-labelledby={titleId} onClose={onClose}>
      <div className="git-diff-window">
        <header className="git-diff-titlebar">
          <GitCompare size={18} strokeWidth={1.65} aria-hidden="true" />
          <h2 ref={title} id={titleId} tabIndex={-1}>{t("chat.gitDiff.title")}</h2>
          <span className="git-diff-base" title={git.base_commit}>
            {t("chat.runs.base")} <code>{git.base_commit.slice(0, 12)}</code>
          </span>
          <IconButton icon={X} label={t("chat.gitDiff.close")} tooltipContainer={dialog.current}
            onClick={() => dialog.current?.close()} />
        </header>
        <div className="git-diff-body">
          <nav className="git-diff-file-list" aria-label={t("chat.gitDiff.files")}>
            <div className="git-diff-file-label">{t("chat.gitDiff.files")} <span>{git.files.length}</span></div>
            {git.files.map((item) => (
              <button key={item.path} type="button" title={item.path} aria-current={item.path === file.path ? "true" : undefined}
                className="git-diff-file" onClick={() => selectFile(item.path)}>
                <FileCode2 size={16} strokeWidth={1.65} aria-hidden="true" />
                <FileName path={item.path} />
                <span className="git-diff-status" data-status={item.status} aria-label={t(`chat.runs.git.${item.status}`)}>{item.status}</span>
              </button>
            ))}
          </nav>

          <div className="git-diff-editor">
            <label className="git-diff-file-picker">
              <span className="sr-only">{t("chat.gitDiff.files")}</span>
              <select value={file.path} onChange={(event) => selectFile(event.target.value)}>
                {git.files.map((item) => <option key={item.path} value={item.path}>{item.path}</option>)}
              </select>
            </label>
            <div className="git-diff-toolbar">
              <code className="git-diff-path" title={file.path}>{file.path}</code>
              {patch.hunks.length ? (
                <div className="git-diff-counts" aria-label={t("chat.gitDiff.lineCounts", {
                  additions: patch.additions, deletions: patch.deletions,
                })}>
                  <span data-count="add">+{patch.additions}</span>
                  <span data-count="remove">−{patch.deletions}</span>
                </div>
              ) : null}
              {patch.hunks.length > 0 && wide ? (
                <div className="git-diff-layout" role="group" aria-label={t("chat.gitDiff.layout")}>
                  <button type="button" aria-pressed={layout === "split"} onClick={() => changeLayout("split")}>
                    <Columns2 size={14} aria-hidden="true" />{t("chat.gitDiff.split")}
                  </button>
                  <button type="button" aria-pressed={layout === "unified"} onClick={() => changeLayout("unified")}>
                    <AlignJustify size={14} aria-hidden="true" />{t("chat.gitDiff.unified")}
                  </button>
                </div>
              ) : null}
              {patch.hunks.length > 1 ? (
                <div className="git-diff-hunk-nav" role="group" aria-label={t("chat.gitDiff.hunkNav")}>
                  <IconButton icon={ArrowUp} label={t("chat.gitDiff.prevHunk")} tooltipContainer={dialog.current}
                    onClick={() => goToHunk(activeHunk - 1)} disabled={activeHunk === 0} />
                  <span aria-live="polite">{activeHunk + 1} / {patch.hunks.length}</span>
                  <IconButton icon={ArrowDown} label={t("chat.gitDiff.nextHunk")} tooltipContainer={dialog.current}
                    onClick={() => goToHunk(activeHunk + 1)} disabled={activeHunk + 1 === patch.hunks.length} />
                </div>
              ) : null}
              <IconButton icon={copyStatus === "copied" ? Check : Copy} tooltipContainer={dialog.current}
                label={t(copyStatus === "copied" ? "chat.gitDiff.patchCopied" : "chat.gitDiff.copyPatch")}
                onClick={copyPatch} />
            </div>
            {copyStatus === "failed" ? <p className="git-diff-copy-error" role="status">{t("chat.gitDiff.copyFailed")}</p> : null}
            {patch.hunks.length > 0 && layout === "split" ? (
              <div className="git-diff-side-labels">
                <span>{t("chat.gitDiff.before")}</span><span>{t("chat.gitDiff.after")}</span>
              </div>
            ) : null}
            {patch.hunks.length ? (
              <div className="git-diff-code" key={file.path} data-layout={layout}>
                {layout === "split" ? <>{renderCode("left")}{renderCode("right")}</> : renderCode()}
              </div>
            ) : (
              <div className="git-diff-no-text">
                <p>{t(patch.binary ? "chat.gitDiff.binary" : "chat.gitDiff.metadataOnly")}</p>
                {notes.length ? <pre>{notes.join("\n")}</pre> : null}
              </div>
            )}
          </div>
        </div>
      </div>
    </dialog>,
    document.body,
  );
}
