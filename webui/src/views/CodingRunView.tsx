import { useEffect, useState, type FormEvent } from "react";
import { ArrowUpRight, Check, ChevronRight, Copy, FileCode2, ShieldAlert, Terminal } from "lucide-react";
import { getDurableRun, resolveDurableStep } from "../lib/api";
import { useI18n } from "../lib/i18n";
import { IconButton } from "../components/IconButton";
import type { DurableRunDetail, DurableRunSummary } from "../lib/types";
import { GitDiffViewer } from "./GitDiffViewer";
import "./codingRun.css";

type RunLocation = { botId: string; sessionId: string };

function useRunDetail({ botId, sessionId }: RunLocation, run: DurableRunSummary) {
  const [detail, setDetail] = useState<DurableRunDetail | null>(null);
  const [error, setError] = useState("");
  const { run_id: runId, updated_at: updatedAt } = run;

  useEffect(() => {
    let active = true;
    getDurableRun(botId, sessionId, runId).then(
      (result) => { if (active) setDetail(result); },
      (reason: unknown) => { if (active) setError(String(reason)); },
    );
    return () => { active = false; };
  }, [botId, sessionId, runId, updatedAt]);
  return { detail, error };
}

function Evidence({
  location, run, copyCommit,
}: { location: RunLocation; run: DurableRunSummary; copyCommit: (value: string) => Promise<void> }) {
  const { t } = useI18n();
  const { detail, error } = useRunDetail(location, run);
  const commands = detail?.steps.filter((step) => step.command !== null) ?? [];
  const lastStep = detail?.steps.find((step) => step.id === detail.last_completed_step_id);
  const [copyStatus, setCopyStatus] = useState<"copied" | "failed" | null>(null);
  const [diffPath, setDiffPath] = useState<string | null>(null);
  const base = run.base_commit ?? "";

  return (
    <>
      <div className="coding-base">
        <span>{t("chat.runs.base")}</span>
        <code title={base}>{base.slice(0, 12)}</code>
        <IconButton
          icon={copyStatus === "copied" ? Check : Copy}
          label={t(copyStatus === "copied" ? "chat.runs.baseCopied" : "chat.runs.copyBase")}
          onClick={() => void copyCommit(base).then(() => setCopyStatus("copied"), () => setCopyStatus("failed"))}
        />
      </div>
      {copyStatus === "failed" ? <p className="coding-muted" role="status"><code>{base}</code></p> : null}
      {error ? <p role="alert">{error}</p> : null}
      {!detail && !error ? <p className="chat-inspector-empty">{t("chat.runs.loading")}</p> : null}
      {detail?.git?.snapshot === "unavailable" ? <p className="chat-inspector-empty">{t("chat.runs.diffUnavailable")}</p> : null}
      {detail?.git?.snapshot === "working_copy" ? <p className="coding-muted">{t("chat.runs.liveDiff")}</p> : null}
      {detail?.git?.snapshot === "saved" && !detail.git.files.length ? <p className="chat-inspector-empty">{t("chat.runs.noChanges")}</p> : null}
      {detail?.git?.files.map((file) => (
        <button type="button" key={file.path} className="coding-file-button" title={file.path}
          aria-haspopup="dialog" onClick={() => setDiffPath(file.path)}>
          <FileCode2 size={16} aria-hidden="true" />
          <code>{file.path}</code>
          <span className="coding-meta" aria-label={t(`chat.runs.git.${file.status}`)}>{file.status}</span>
          <ArrowUpRight size={14} aria-hidden="true" />
        </button>
      ))}
      {diffPath !== null && detail?.git?.files.length ? (
        <GitDiffViewer git={detail.git} initialPath={diffPath} copyText={copyCommit} onClose={() => setDiffPath(null)} />
      ) : null}
      {commands.length ? (
        <section className="coding-commands">
          <h3>{t("chat.runs.commands")}</h3>
          {commands.map((step) => (
            <details key={step.id} className="coding-entry">
              <summary>
                <ChevronRight size={14} aria-hidden="true" />
                <Terminal size={15} aria-hidden="true" />
                <code title={step.command ?? undefined}>{step.command}</code>
                <span className="coding-meta" data-exit={step.outcome?.exit_code}>
                  {step.outcome?.exit_code != null
                    ? t("chat.runs.exitCode", { code: step.outcome.exit_code })
                    : step.outcome?.status ?? step.status}
                </span>
              </summary>
              <pre tabIndex={0}>{step.command}{"\n\n"}{step.outcome?.output ?? t("chat.runs.noResult")}</pre>
            </details>
          ))}
        </section>
      ) : null}
      {detail ? (
        <details className="coding-entry coding-provenance">
          <summary><ChevronRight size={14} aria-hidden="true" />{t("chat.runs.details")}</summary>
          <dl>
            <dt>{t("chat.runs.id")}</dt><dd><code>{run.run_id}</code></dd>
            <dt>{t("chat.runs.base")}</dt><dd><code>{base}</code></dd>
            <dt>{t("chat.runs.status")}</dt><dd>{t(`chat.runs.status.${detail.status}`)}</dd>
            {lastStep ? <><dt>{t("chat.runs.lastStep")}</dt><dd>{lastStep.name}</dd></> : null}
          </dl>
          {detail.interruptions.length ? (
            <>
              <h3>{t("chat.runs.interruptions")}</h3>
              <ul>{detail.interruptions.map((item) => (
                <li key={item.segment}>
                  {t("chat.runs.segment", { number: item.segment })} · {t(`chat.runs.status.${item.status}`)}
                </li>
              ))}</ul>
            </>
          ) : null}
        </details>
      ) : null}
    </>
  );
}

export function CodingChanges({
  botId, sessionId, runs, initialRunId, copyCommit,
}: RunLocation & { runs: DurableRunSummary[]; initialRunId: string | null; copyCommit: (value: string) => Promise<void> }) {
  const { t } = useI18n();
  const [selected, setSelected] = useState(initialRunId);
  const run = runs.find((item) => item.run_id === selected) ?? runs[0];
  return (
    <div className="coding-changes">
      {runs.length > 1 ? (
        <label className="coding-run-picker">
          <span>{t("chat.runs.select")}</span>
          <select value={run.run_id} onChange={(event) => setSelected(event.target.value)}>
            {runs.map((item) => (
              <option value={item.run_id} key={item.run_id}>
                {new Date(item.updated_at).toLocaleString()} · {item.run_id.slice(0, 8)}
              </option>
            ))}
          </select>
        </label>
      ) : null}
      <Evidence key={run.run_id} location={{ botId, sessionId }} run={run} copyCommit={copyCommit} />
    </div>
  );
}

export function VerifyToolEffect({
  botId, sessionId, run, onRecorded,
}: RunLocation & { run: DurableRunSummary; onRecorded: () => void }) {
  const { t } = useI18n();
  const { detail, error: detailError } = useRunDetail({ botId, sessionId }, run);
  const [receipt, setReceipt] = useState("");
  const [isError, setIsError] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const step = detail?.steps.find((item) => item.status === "recovery_required");

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!step || !receipt.trim()) return;
    setSaving(true);
    setError("");
    try {
      await resolveDurableStep(botId, sessionId, run.run_id, step.id, receipt.trim(), isError);
      onRecorded();
    } catch (reason) {
      setError(String(reason));
    } finally {
      setSaving(false);
    }
  }

  return (
    <form className="chat-column coding-verification" onSubmit={submit}>
      <div className="coding-verification-heading">
        <ShieldAlert size={18} aria-hidden="true" />
        <strong>{t("chat.runs.verifyTitle")}</strong>
        {step ? <code>{step.name}</code> : null}
      </div>
      <p>{t("chat.runs.checkExternal")}</p>
      {step?.target || step?.command ? <code>{step.target ?? step.command}</code> : null}
      {step ? (
        <>
          <textarea rows={2} aria-label={t("chat.runs.result")} placeholder={t("chat.runs.result")}
            value={receipt} onChange={(event) => setReceipt(event.target.value)} required />
          <div className="coding-verification-actions">
            <label><input type="checkbox" checked={isError} onChange={(event) => setIsError(event.target.checked)} />
              {t("chat.runs.resultError")}
            </label>
            <button type="submit" className="chat-button" disabled={saving || !receipt.trim()}>
              {t("chat.runs.record")}
            </button>
          </div>
        </>
      ) : null}
      {error || detailError ? <p role="alert">{error || detailError}</p> : null}
    </form>
  );
}
