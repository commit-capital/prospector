import { useState } from "react";
import type { IssueExecResult, IssueObsoleteItem } from "../../api";
import { useExec } from "../../ExecContext";
import { ExecResultChip, landed } from "../execResult";
import { FlyoutIssueLink } from "../FlyoutIssueLink";
import { IssueCloseConfirmDialog } from "./IssueCloseConfirmDialog";

const EVIDENCE: { key: keyof IssueObsoleteItem["evidence"]; label: string }[] = [
  { key: "what_changed", label: "What changed" },
  { key: "change_source", label: "Source" },
  { key: "original_scenario", label: "Why the report no longer applies" },
  { key: "replacement_check", label: "Replacement checked" },
];

/** The reports find-fixed judged obsolete, one card each with its evidence and
 *  the note its close posts. Nothing starts selected. */
export function ObsoleteSection({ items }: { items: IssueObsoleteItem[] }) {
  const { botLogin, dryRun } = useExec();
  const [selected, setSelected] = useState<Set<number>>(new Set());
  const [comments, setComments] = useState<Record<number, string>>({});
  const [results, setResults] = useState<Record<number, IssueExecResult>>({});
  const [closing, setClosing] = useState<number[] | null>(null);
  if (items.length === 0) return <div className="callout">No obsolete issues to review.</div>;

  const closed = (n: number) => landed(results[n] ?? null);
  const commentFor = (it: IssueObsoleteItem) => comments[it.number] ?? it.comment;
  const targets = items.filter((it) => selected.has(it.number) && !closed(it.number)).map((it) => it.number);
  const toggle = (n: number) => setSelected((s) => {
    const next = new Set(s);
    if (next.has(n)) next.delete(n); else next.add(n);
    return next;
  });

  return (
    <div className="dup-list">
      {items.map((it) => (
        <section key={it.number} className="dup-card">
          <div className="dup-card-head">
            <label>
              <input type="checkbox" checked={selected.has(it.number)} disabled={closed(it.number)}
                onChange={() => toggle(it.number)} title="Include in the close batch" />{" "}
              <FlyoutIssueLink n={it.number} /> <b className="dup-canon-title">{it.title}</b>
            </label>
            <div className="dup-card-meta">
              {results[it.number] && <ExecResultChip result={results[it.number]} />}
              {it.pain != null && <span className="chip chip-purple sm" title="Pain rank for this issue's cluster">pain {it.pain.toFixed(2)}</span>}
            </div>
          </div>
          {it.gist && <p>{it.gist}</p>}
          <dl className="obsolete-evidence">
            {EVIDENCE.map(({ key, label }) => (
              <div key={key}><dt className="muted small">{label}</dt><dd>{it.evidence[key]}</dd></div>
            ))}
          </dl>
          <textarea className="dup-comment" rows={3} value={commentFor(it)} disabled={closed(it.number)}
            aria-label={`Close comment for issue ${it.number}`}
            onChange={(e) => setComments((c) => ({ ...c, [it.number]: e.target.value }))}
            placeholder="Cleared. The default note will be posted…" />
          <div className="dup-card-actions">
            <button className="btn-secondary sm" disabled={closed(it.number)} onClick={() => setClosing([it.number])}>
              Close this issue…
            </button>
          </div>
        </section>
      ))}
      <div className="dup-card-actions">
        <button className={`btn-primary sm ${dryRun ? "" : "btn-live"}`} disabled={targets.length === 0}
          onClick={() => setClosing(targets)}>
          {`${dryRun ? "" : "● "}Close ${targets.length} selected${dryRun ? " (dry-run)" : ` as ${botLogin}`}…`}
        </button>
        <span className="muted small">posts each comment, then closes “not planned” (reversible)</span>
      </div>
      {closing && (
        <IssueCloseConfirmDialog selected={closing} rows={items}
          plan={{ disposition: "obsolete", comment: "", refs: {}, skipped: [],
            comments: Object.fromEntries(items.map((it) => [it.number, commentFor(it).trim()])) }}
          onResult={(n, res) => setResults((r) => ({ ...r, [n]: res }))}
          onClose={() => setClosing(null)}
          onDone={() => setSelected((s) => new Set([...s].filter((n) => !closing.includes(n))))} />
      )}
    </div>
  );
}
