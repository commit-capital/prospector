import { useState } from "react";
import { api, type IssueCloseItem, type IssueDisposition, type IssueExecResult, type IssueRow } from "../../api";
import { useExec } from "../../ExecContext";
import { BulkDialogFrame, BulkStatusChip } from "../shared/BulkRunDialog";
import { chipTone, countStatuses, summaryLine } from "../shared/bulkSummary";

// `comments` gives an issue its own note in place of the shared `comment`; an
// empty one posts the server's default.
export interface IssueClosePlan {
  disposition: IssueDisposition;
  comment: string;
  comments?: Record<number, string>;
  refs: Record<number, number>;
  skipped: number[];
}

const MISSING: Partial<Record<IssueDisposition, string>> = {
  fixed: "no merged fixer PR on its row", dup: "no canonical issue on its row", obsolete: "not judged obsolete",
};

const VERB: Record<IssueDisposition, string> = {
  "not-planned": "close as not planned",
  completed: "close as completed",
  fixed: "close as fixed",
  dup: "close as duplicate",
  obsolete: "close as no longer applicable",
};

// Targets are snapshotted on open: the parent clears its selection when the
// run finishes.
export function IssueCloseConfirmDialog({ plan, selected: initialSelected, rows: initialRows, onResult, onClose, onDone }: {
  plan: IssueClosePlan;
  selected: number[];
  rows: Pick<IssueRow, "number" | "title" | "url">[];
  onResult: (n: number, res: IssueExecResult) => void;
  onClose: () => void;
  onDone: () => void;
}) {
  const { botLogin, dryRun } = useExec();
  const [running, setRunning] = useState(false);
  const [results, setResults] = useState<Record<number, IssueExecResult>>({});
  const [finished, setFinished] = useState(false);
  const [selected] = useState<number[]>(initialSelected);
  const [byNumber] = useState(() => new Map(initialRows.map((r) => [r.number, r])));
  const { disposition, comment, comments, refs, skipped } = plan;
  const skip = new Set(skipped);
  const takesRef = disposition === "fixed" || disposition === "dup";
  const refWord = disposition === "fixed" ? "fixed by" : "dup of";
  const toClose = selected.length - skipped.length;
  const submitted = Object.keys(results).length;

  const record = (n: number, res: IssueExecResult) => {
    setResults((r) => ({ ...r, [n]: res }));
    onResult(n, res);
  };

  const run = async () => {
    setRunning(true);
    const items: IssueCloseItem[] = [];
    for (const n of selected) {
      if (skip.has(n)) {
        record(n, { issue: n, action: "CLOSE_ISSUE", status: "skipped", detail: MISSING[disposition] ?? "" });
      } else {
        items.push({
          issue: n, disposition, comment: comments?.[n] ?? comment,
          ...(disposition === "fixed" ? { fixed_by: refs[n] } : {}),
          ...(disposition === "dup" ? { canonical: refs[n] } : {}),
        });
      }
    }
    try {
      await api.closeIssues(items, dryRun, (res) => record(res.issue, res));
    } finally {
      setRunning(false);
      setFinished(true);
      onDone();
    }
  };

  const summary = finished ? countStatuses(Object.values(results).map((r) => r.status)) : null;
  return (
    <BulkDialogFrame running={running} onClose={onClose}
      title={`${VERB[disposition]} — ${toClose} issue(s) ${dryRun ? "(dry run)" : `LIVE as ${botLogin}`}`}>
      {running && <div className="bulk-progress">Closing… {submitted} of {selected.length} submitted</div>}
      {comment
        ? <pre className="shared-comment">{comment}</pre>
        : takesRef && <div className="muted small bulk-perpr-note">📮 Each issue gets the default “{refWord} #…” note.</div>}
      <ul className="bulk-targets">
        {selected.map((n) => {
          const r = byNumber.get(n);
          const res = results[n];
          return (
            <li key={n} className={res && chipTone(res.status) === "green" ? "bulk-target-done" : undefined}>
              <a href={r?.url} target="_blank" rel="noreferrer" className="num">#{n}</a> {r?.title}
              {skip.has(n)
                ? <span className="chip chip-muted sm" title={MISSING[disposition]}>skipped</span>
                : takesRef && <span className="muted small">{refWord} #{refs[n]}</span>}
              {res && <BulkStatusChip result={res} />}
              {comments && !res && !skip.has(n) && <pre className="shared-comment">{comments[n] || "The default note will be posted."}</pre>}
            </li>
          );
        })}
      </ul>
      {summary
        ? <div className="bulk-summary">{summaryLine(summary)}</div>
        : <div className="modal-actions">
            <button className="btn-secondary" onClick={onClose} disabled={running}>Cancel</button>
            <button className={`btn-primary ${dryRun ? "" : "btn-live"}`} onClick={run} disabled={running || toClose === 0}>
              {running ? "Running…" : dryRun ? `Run (dry) ${toClose}` : `● Close ${toClose}`}
            </button>
          </div>}
      {summary && <div className="modal-actions"><button className="btn-primary" onClick={onClose}>Done</button></div>}
    </BulkDialogFrame>
  );
}
