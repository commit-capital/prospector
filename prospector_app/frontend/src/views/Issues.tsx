import { AuthorReturnNote } from "../components/AuthorReturn";
import { Fragment, useEffect, useMemo, useRef, useState } from "react";
import { useSearchParams } from "react-router";
import { api, type IssueRow, type IssueDupGroup, type IssuePR, type IssueExecResult, type IssueCloseItem, type IssueDisposition, type IssueTriageDisposition, type IssueFilterSpec, type IssueLikelyFixedItem, type IssueObsoleteItem, type IssueSearchSpec } from "../api";
import { AgentSearchBar, DeepReasonChip, DeepSearchBanner } from "../components/shared/AgentSearch";
import { useDeepSearch } from "../useDeepSearch";
import { PRLink } from "../components/PRLink";
import { GitHubPRLink } from "../components/GitHubPRLink";
import { SuggestedActions } from "../components/SuggestedActions";
import { useExec } from "../ExecContext";
import { useIssueFlyout } from "../useIssueFlyout";
import { useRepoMeta } from "../RepoMetaContext";
import { stopRowOpen } from "../rowOpen";
import { cycleSort, type SortDir } from "../sortCycle";
import { FilterSummary } from "../components/shared/FilterSummary";
import { buildIssueFilterParts } from "../components/issues/issueFilterParts";
import { IssueColumnFilterPopout, ISSUE_FILTERABLE_COLS, isIssueColFilterActive } from "../components/issues/IssueColumnFilterPopout";
import { TrustedAuthorName } from "../components/TrustedAuthor";
import { AuthorHover } from "../components/AuthorHover";
import { perIssueRefs } from "../components/issues/issueCloseRefs";
import { EVIDENCE, REFERENCED, linkStateChip } from "../components/issues/issueLinkChips";
import { IssueCloseConfirmDialog, type IssueClosePlan } from "../components/issues/IssueCloseConfirmDialog";
import { ObsoleteSection } from "../components/issues/ObsoleteSection";
import { SkeletonRows } from "../components/SkeletonRows";
import { FixStatusChip } from "../components/IssueFixPanel";
import { peekRead, runRead } from "../readCache";
import { ISSUE_PAGE_SIZE as PAGE_SIZE, ISSUE_TABLE_FIRST_PAGE, issueTableRead, type IssueSortKey } from "./issueTable";
import { Select } from "../components/Select";
import { ColumnToggles } from "../components/shared/ColumnToggles";
import { ColumnHeaderTools, ColumnWidthStyle } from "../components/shared/ColumnHeaderTools";
import { columnDragProps } from "../columnLayout";
import { chipTone } from "../components/shared/bulkSummary";
import type { Column } from "../components/shared/columns";
import { useColumnPrefs } from "../useColumnPrefs";

const ISSUE_DESC_FIRST = new Set<IssueSortKey>(["number", "pain", "repro", "dups", "prs", "age"]);

// A GitHub issue number → its issue on github.com. Row-level clicks open the
// in-app detail flyout, so this link stops the row handler.
function IssueLink({ n, children }: { n: number; children?: React.ReactNode }) {
  const { issueUrl } = useRepoMeta();
  return (
    <a href={issueUrl(n)} target="_blank" rel="noreferrer"
       className="gh-pr-link" title="Open this issue on GitHub ↗"
       onClick={stopRowOpen}>{children ?? `#${n}`}</a>
  );
}

const DISP_CHIP: Record<IssueTriageDisposition, { cls: string; hint: string }> = {
  "link-pr": { cls: "chip-green", hint: "An open PR already addresses this issue. See its linked PRs" },
  "close-dup": { cls: "chip-purple", hint: "Duplicate of its cluster's canonical issue" },
  "close-fixed": { cls: "chip-blue", hint: "Already fixed by a merged PR, safe to close as fixed" },
  "close-stale": { cls: "chip-blue", hint: "Obsolete: a product change removed what this report is about. Review the evidence, then close it" },
  "request-changes": { cls: "chip-yellow", hint: "Below the report bar. The reporter was asked to fix the report" },
  "request-repro": { cls: "chip-yellow", hint: "Real but under-specified. Needs reporter info (see asks)" },
  "needs-human": { cls: "chip-muted", hint: "Ambiguous, a judgement call, or a feature request" },
  "close-disputed": { cls: "chip-red", hint: "Prospector closed it and its author replied that it was wrong" },
};

// The issue pipeline's triage verdict as a chip; unanalyzed issues render a dash.
export function DispositionChip({ d }: { d: IssueTriageDisposition | null }) {
  if (!d) return <span className="muted">—</span>;
  const { cls, hint } = DISP_CHIP[d];
  return <span className={`chip ${cls} sm`} title={hint}>{d}</span>;
}

// The PRs that may address an issue. Evidence-backed matches — an explicit
// Fixes/Closes/Resolves in the PR body, GitHub's own closing reference, a merged
// fixer the already-fixed detector attributed by symptom (fix-found), or a PR the
// issue's own text names (issue-ref) — render as links, strongest evidence first
// and most-resolved first (merged, then closed, then open); a PR that merely
// shares the issue's subsystem tag, or names the issue in its body without
// claiming to fix it, is weak evidence and collapses into a muted count. A PR in
// the app's store — open, merged, or closed — opens in the in-app flyout
// (pr-ref); one that isn't in the store links out to GitHub, with a state chip
// (purple merged, muted closed, muted draft) when its state is known.
export function LinkedPRs({ prs, count, referencedCount }: { prs: IssuePR[]; count?: number; referencedCount?: number }) {
  const referenced = prs.filter((p) => REFERENCED.has(p.how ?? ""));
  const total = count ?? prs.length;
  const nReferenced = referencedCount ?? referenced.length;
  const nWeak = total - nReferenced;
  if (!total) return <span className="muted">—</span>;
  return (
    <span className="issue-prs">
      {referenced.slice(0, 6).map((p, i) => {
        const chip = linkStateChip(p);
        const evidence = EVIDENCE[p.how ?? ""];
        return (
          <span key={p.pr} title={p.title ? `${p.title} — ${evidence}` : evidence}>{i > 0 && " "}
            {p.in_store
              ? <PRLink n={p.pr} className="pr-ref" />
              : <GitHubPRLink n={p.pr} className="pr-ref" />}
            {chip && <span className={`chip sm ${chip.cls}`}
                           title="Current state on GitHub">{chip.label}</span>}
          </span>
        );
      })}
      {nReferenced > 6 && <span className="muted small"> +{nReferenced - 6}</span>}
      {nWeak > 0 && (
        <span className="muted small"
              title="PRs that only share the issue's subsystem tag, or name it in a PR body without claiming to fix it">
          {nReferenced > 0 ? ` +${nWeak} weakly linked` : `${nWeak} weakly linked`}
        </span>
      )}
    </span>
  );
}

export function ReproChip({ grade }: { grade: string | null }) {
  if (!grade) return <span className="muted">—</span>;
  const cls = grade <= "B" ? "chip-green" : grade <= "D" ? "chip-yellow" : "chip-muted";
  return <span className={`chip ${cls} sm`} title="Reproduction quality grade from issue triage (A best → F worst)">repro {grade}</span>;
}

// One duplicate-cluster card: the canonical issue, the dups to close against it,
// and the PRs cross-linked to the cluster. Closing posts the dup-pointer comment
// + closes each dup as the configured bot (gated; dry-run unless a bot token exists).
function DupGroupCard({ g }: { g: IssueDupGroup }) {
  const { botLogin, dryRun } = useExec();
  const [results, setResults] = useState<Record<number, IssueExecResult>>({});
  const [busy, setBusy] = useState(false);
  const [excluded, setExcluded] = useState<Set<number>>(new Set());
  const [copied, setCopied] = useState(false);
  const [mode, setMode] = useState<"dup" | "fixed">("dup");
  const [menuOpen, setMenuOpen] = useState(false);
  // Prefill the box with the exact default note the executor would post for the
  // current mode, editable in place. Clearing the box falls back to the server
  // template at post time.
  const [comment, setComment] = useState(g.dup_comment);
  // Switch close mode and reset the box to that mode's default note.
  const pickMode = (m: "dup" | "fixed") => {
    setMode(m);
    setComment(m === "fixed" ? (g.fixed_comment ?? "") : g.dup_comment);
    setMenuOpen(false);
  };
  const [sp, setSp] = useSearchParams();
  const ref = useRef<HTMLElement>(null);
  const menuRef = useRef<HTMLDivElement>(null);

  // The merged PR that fixes an issue in this cluster, if any — enables "close as
  // fixed". The backend picks it and writes fixed_comment from that same pick, so
  // the button and the prefilled note always name the one PR.
  const fixer = g.fixed_by;

  // Dismiss the close-mode menu on a click outside it.
  useEffect(() => {
    if (!menuOpen) return;
    const onDown = (e: MouseEvent) => {
      if (menuRef.current && !menuRef.current.contains(e.target as Node)) setMenuOpen(false);
    };
    document.addEventListener("mousedown", onDown);
    return () => document.removeEventListener("mousedown", onDown);
  }, [menuOpen]);

  // A shareable deep-link to this card: ?dup=<cluster> selects it; landing on that
  // URL scrolls the card into view and highlights it.
  const linked = g.cluster != null && sp.get("dup") === String(g.cluster);
  useEffect(() => {
    // Instant scroll — Chrome silently drops repeated window-level smooth
    // scrollIntoView calls, and landing on the card is the point of the link.
    if (linked) ref.current?.scrollIntoView({ block: "center" });
  }, [linked]);
  const copyLink = () => {
    if (g.cluster == null) return;
    setSp((prev) => { prev.set("dup", String(g.cluster)); return prev; }, { replace: true });
    const url = `${window.location.origin}${window.location.pathname}?dup=${g.cluster}`;
    void navigator.clipboard?.writeText(url);
    setCopied(true);
    setTimeout(() => setCopied(false), 1400);
  };

  const dupTargets = g.dups.filter((d) => !excluded.has(d.number)).map((d) => d.number);
  // Close-as-fixed also closes the canonical (it too is fixed by the merged PR);
  // close-as-dup keeps the canonical as the survivor.
  const targets = mode === "fixed" ? [g.canonical, ...dupTargets] : dupTargets;
  const close = async (ns: number[]) => {
    const c = comment.trim() || undefined;
    const items = ns.map((n): IssueCloseItem => mode === "fixed" && fixer != null
      ? { issue: n, action: "close-fixed", fixed_by: fixer, comment: c }
      : { issue: n, action: "close-dup", canonical: g.canonical, comment: c });
    setBusy(true);
    setMenuOpen(false);
    try {
      await api.closeIssues(items, dryRun, (res) => setResults((r) => ({ ...r, [res.issue]: res })));
    } finally {
      setBusy(false);
    }
  };
  const toggle = (n: number) =>
    setExcluded((s) => { const next = new Set(s); if (next.has(n)) next.delete(n); else next.add(n); return next; });

  return (
    <section ref={ref} id={g.cluster != null ? `dup-${g.cluster}` : undefined}
             className={`dup-card${linked ? " dup-card-linked" : ""}`}>
      <div className="dup-card-head">
        <div>
          <span className={`dup-keep${mode === "fixed" ? " dup-keep-off" : ""}`}
                title={mode === "fixed" ? "Closed as fixed too. It is resolved by the merged PR" : "Kept as the canonical survivor"}>
            {mode === "fixed" ? "CLOSE" : "KEEP"}</span> <IssueLink n={g.canonical} /> <b className="dup-canon-title">{g.canonical_title}</b>
          {results[g.canonical] && <span className={`chip chip-${chipTone(results[g.canonical].status)} sm`} title={results[g.canonical].detail}>{results[g.canonical].status}</span>}
          {g.cluster != null && (
            <button className="dup-permalink" onClick={copyLink}
                    title="Copy a shareable link to this cluster">{copied ? "copied ✓" : "🔗"}</button>
          )}
        </div>
        <div className="dup-card-meta">
          {g.pain != null && <span className="chip chip-purple sm" title="Pain rank for this cluster (higher = more impactful)">pain {g.pain.toFixed(2)}</span>}
          {g.subsystem && <span className="chip chip-muted sm">{g.subsystem}</span>}
        </div>
      </div>
      {g.label && <div className="muted small dup-label">{g.label}</div>}
      {g.linked_prs.length > 0 && (
        <div className="dup-prs"><span className="muted small">PRs that may fix it: </span><LinkedPRs prs={g.linked_prs} /></div>
      )}

      <table className="grid compact dup-table">
        <thead><tr><th></th><th>Duplicate</th><th>Author</th><th>Repro</th><th></th></tr></thead>
        <tbody>
          {g.dups.map((d) => {
            const res = results[d.number];
            const ex = excluded.has(d.number);
            return (
              <tr key={d.number} className={ex ? "row-skipped" : ""}>
                <td><input type="checkbox" checked={!ex} onChange={() => toggle(d.number)} title="Include in the close batch" /></td>
                <td className="mono"><IssueLink n={d.number} /> <span className="dup-dup-title">{d.title}</span></td>
                <td className="muted small"><TrustedAuthorName author={d.author} trusted={d.trusted_author} fallback="" /></td>
                <td><ReproChip grade={d.repro_grade} /></td>
                <td>
                  {res
                    ? <span className={`chip chip-${chipTone(res.status)}`} title={res.detail}>{res.status}</span>
                    : <button className="link-btn" disabled={ex || busy} onClick={() => close([d.number])}>close as {mode === "fixed" ? "fixed" : "dup"}</button>}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>

      <textarea className="dup-comment" rows={2} value={comment} onChange={(e) => setComment(e.target.value)}
        placeholder={mode === "fixed"
          ? `Cleared. The default “fixed by #${fixer}” note will be posted…`
          : `Cleared. The default “duplicate of #${g.canonical}” note will be posted…`} />

      <div className="dup-card-actions">
        <div className="split-btn" ref={menuRef}>
          <button className={`btn-primary sm ${!dryRun ? "btn-live" : ""}`} disabled={busy || targets.length === 0} onClick={() => close(targets)}>
            {busy ? "Working…"
              : mode === "fixed"
                ? `${dryRun ? "" : "● "}Close ${targets.length} as fixed by #${fixer}${dryRun ? " (dry-run)" : ` as ${botLogin}`}`
                : `${dryRun ? "" : "● "}Close ${targets.length} duplicate${targets.length === 1 ? "" : "s"}${dryRun ? " (dry-run)" : ` as ${botLogin}`}`}
          </button>
          {fixer != null && (
            <>
              <button className={`btn-primary sm split-btn-caret ${!dryRun ? "btn-live" : ""}`} disabled={busy}
                      title="Choose how to close" onClick={() => setMenuOpen((o) => !o)}>▾</button>
              {menuOpen && (
                <div className="split-menu">
                  <button className={mode === "dup" ? "on" : ""} onClick={() => pickMode("dup")}>
                    Close as dup of #{g.canonical}</button>
                  <button className={mode === "fixed" ? "on" : ""} onClick={() => pickMode("fixed")}>
                    Close as fixed by #{fixer}</button>
                </div>
              )}
            </>
          )}
        </div>
        <span className="muted small">{mode === "fixed"
          ? `posts a “fixed by #${fixer}” comment + closes #${g.canonical} and ${dupTargets.length} dup${dupTargets.length === 1 ? "" : "s"} as completed (reversible)`
          : `posts the “duplicate of #${g.canonical}” comment + closes each (reversible)`}</span>
      </div>
    </section>
  );
}

// The likely-fixed review list: the fix scan sees a probable fix but without a
// confirmed fixer, so each row is a judgement call — a row click opens the
// issue flyout, whose action bar closes it.
function LikelyFixedSection({ items }: { items: IssueLikelyFixedItem[] }) {
  const [expanded, setExpanded] = useState<Set<number>>(new Set());
  const { openIssue } = useIssueFlyout();
  if (items.length === 0) {
    return <div className="callout">No likely-fixed issues to review.</div>;
  }
  return (
    <table className="grid compact fixed-table">
      <thead><tr><th>#</th><th>Issue</th><th>Pain</th></tr></thead>
      <tbody>
        {items.map((it) => (
          <Fragment key={it.number}>
            <tr className="rowlink" onClick={() => openIssue(it.number)}>
              <td className="mono"><IssueLink n={it.number} /></td>
              <td>
                <button className="link-btn" onClick={(e) => {
                  e.stopPropagation();
                  setExpanded((s) => {
                    const next = new Set(s);
                    if (next.has(it.number)) next.delete(it.number); else next.add(it.number);
                    return next;
                  });
                }} title={expanded.has(it.number) ? "Hide the fix scan's reasoning" : "Show the fix scan's reasoning"}>
                  {expanded.has(it.number) ? "▾" : "▸"}</button>{" "}
                {it.title}
              </td>
              <td className="mono small">{it.pain != null ? it.pain.toFixed(2) : "—"}</td>
            </tr>
            {expanded.has(it.number) && (
              <tr className="fixed-row-detail">
                <td></td>
                <td colSpan={2}>
                  {it.gist && <div style={{ whiteSpace: "pre-wrap" }}>{it.gist}</div>}
                  {it.rationale && <div className="muted small" style={{ whiteSpace: "pre-wrap", marginTop: 6 }}>{it.rationale}</div>}
                </td>
              </tr>
            )}
          </Fragment>
        ))}
      </tbody>
    </table>
  );
}

type Disposition = IssueDisposition;
const DISPOSITIONS: { key: Disposition; label: string }[] = [
  { key: "not-planned", label: "not planned" },
  { key: "completed", label: "completed" },
  { key: "fixed", label: "fixed" },
  { key: "dup", label: "duplicate" },
];

// The bulk close bar above the All-issues table: one shared disposition + comment,
// closing every checked issue as the configured bot (gated, reversible, logged). The two
// plain reasons require a comment; "fixed" needs a fixer PR # and "duplicate" a
// canonical issue # (comment optional — a templated note is posted when empty), and
// those attribute to the fixed/dup activity cards. With "each issue's own" checked,
// each issue closes against its own row's fixer / canonical and one with none is
// skipped. Close opens the confirm dialog, which runs it. Dry-run by default.
function IssueCloseBar({
  selected, rows, onConfirm,
}: {
  selected: number[];
  rows: IssueRow[];
  onConfirm: (plan: IssueClosePlan) => void;
}) {
  const { botLogin, dryRun } = useExec();
  const [disposition, setDisposition] = useState<Disposition>("not-planned");
  const [comment, setComment] = useState("");
  const [fixedBy, setFixedBy] = useState("");
  const [canonical, setCanonical] = useState("");
  const [perIssue, setPerIssue] = useState(false);

  const fixerN = Number(fixedBy);
  const canonN = Number(canonical);
  const needsComment = disposition === "not-planned" || disposition === "completed";
  const takesRef = disposition === "fixed" || disposition === "dup";
  const own = takesRef && perIssue ? perIssueRefs(rows, selected, disposition) : null;
  const ownCount = own ? selected.length - own.missing.length : 0;
  const refOk = own ? ownCount > 0
    : disposition === "fixed" ? fixerN > 0
    : disposition === "dup" ? canonN > 0
    : true;
  const canClose = selected.length > 0 && refOk && (!needsComment || comment.trim().length > 0);
  const refWord = disposition === "fixed" ? "merged fixer PR" : "canonical issue";

  const confirm = () => {
    const shared = disposition === "fixed" ? fixerN : disposition === "dup" ? canonN : null;
    onConfirm({
      disposition,
      comment: own ? "" : comment.trim(),
      refs: own ? own.refs : Object.fromEntries(shared === null ? [] : selected.map((n) => [n, shared])),
      skipped: own ? own.missing : [],
    });
  };

  return (
    <div className="issue-close-bar">
      <div className="issue-close-bar-head">
        <b>{selected.length}</b> issue{selected.length === 1 ? "" : "s"} selected
        <div className="segmented">
          {DISPOSITIONS.map((d) => (
            <button key={d.key} className={disposition === d.key ? "on" : ""}
              onClick={() => setDisposition(d.key)}>{d.label}</button>
          ))}
        </div>
        {disposition === "fixed" && !perIssue && (
          <input className="search sm issue-ref-input" type="number" min={1} value={fixedBy}
            onChange={(e) => setFixedBy(e.target.value)} placeholder="fixed by PR #" />
        )}
        {disposition === "dup" && !perIssue && (
          <input className="search sm issue-ref-input" type="number" min={1} value={canonical}
            onChange={(e) => setCanonical(e.target.value)} placeholder="duplicate of issue #" />
        )}
        {takesRef && (
          <label className="bulk-perpr"
            title={disposition === "fixed"
              ? "Close each issue against its own merged fixer (the already-fixed detector's verdict, else an explicit Fixes/Closes reference the store knows merged), each with its own default note. An issue with no merged fixer is skipped."
              : "Close each issue against its own cluster's canonical, each with its own default note. An issue with no canonical is skipped."}>
            <input type="checkbox" checked={perIssue} onChange={(e) => setPerIssue(e.target.checked)} />
            each issue's own {disposition === "fixed" ? "PR #" : "issue #"}
          </label>
        )}
        {own && (
          <span className="muted small">
            {ownCount} of {selected.length} {ownCount === 1 ? "has" : "have"} a {refWord}
            {own.missing.length > 0 && ` — ${own.missing.length} skipped`}
          </span>
        )}
      </div>
      {own
        ? <span className="muted small">each issue keeps its own default note</span>
        : <textarea className="dup-comment" rows={2} value={comment} onChange={(e) => setComment(e.target.value)}
            placeholder={needsComment
              ? "Comment posted to each issue before it closes (required)…"
              : disposition === "fixed"
                ? `Optional, defaults to a “fixed by #${fixedBy || "…"}” note…`
                : `Optional, defaults to a “duplicate of #${canonical || "…"}” note…`} />}
      <div className="dup-card-actions">
        <button className={`btn-primary sm ${!dryRun ? "btn-live" : ""}`} disabled={!canClose} onClick={confirm}>
          {`${dryRun ? "" : "● "}Close ${own ? ownCount : selected.length} issue${(own ? ownCount : selected.length) === 1 ? "" : "s"}${dryRun ? " (dry-run)" : ` as ${botLogin}`}…`}
        </button>
        <span className="muted small">
          {own ? `closes ${disposition === "fixed" ? "“completed”, each fixed by its own PR" : "“duplicate”, each of its own canonical"} (reversible)`
            : disposition === "fixed" ? `closes “completed”, fixed by #${fixedBy || "…"} (reversible)`
            : disposition === "dup" ? `closes “duplicate” of #${canonical || "…"} (reversible)`
            : `closes “${disposition === "completed" ? "completed" : "not planned"}” (reversible)`}
        </span>
      </div>
    </div>
  );
}

// The Auto-fix filter: a fix_review status, "needs-you" (a fix to review or a
// question to answer), "any" attempt, or "none". Also read from ?fix=.
const FIX_FILTERS: { key: string; label: string }[] = [
  { key: "", label: "Auto-fix: all" },
  { key: "needs-you", label: "Needs you" },
  { key: "review", label: "Fix to review" },
  { key: "question", label: "Question for you" },
  { key: "running", label: "Working" },
  { key: "reporter", label: "Waiting on reporter" },
  { key: "pr-open", label: "PR open" },
  { key: "chosen", label: "Going with another PR" },
  { key: "pr-closed", label: "PR closed" },
  { key: "pr-merged", label: "PR merged" },
  { key: "failed", label: "Didn't finish" },
  { key: "declined", label: "No fix" },
  { key: "any", label: "Any attempt" },
  { key: "none", label: "Never attempted" },
];

const DISP_FILTERS: { key: string; label: string }[] = [
  { key: "", label: "all" },
  { key: "link-pr", label: "link-pr" },
  { key: "close-dup", label: "close-dup" },
  { key: "close-fixed", label: "close-fixed" },
  { key: "close-stale", label: "close-stale" },
  { key: "request-changes", label: "request-changes" },
  { key: "request-repro", label: "request-repro" },
  { key: "needs-human", label: "needs-human" },
  { key: "close-disputed", label: "close-disputed" },
  { key: "none", label: "unanalyzed" },
];

const STATE_FILTERS: { key: string; label: string }[] = [
  { key: "open", label: "open" },
  { key: "closed", label: "closed" },
  { key: "all", label: "all" },
];

type IssueCellCtx = {
  sub: boolean;  // a dup-group member folded under its canonical row
  results: Record<number, IssueExecResult>;
  expanded: Set<number>;
  toggleExpand: (n: number) => void;
  deepReasons: Map<number, string>;
};
type IssueColumn = Column<IssueRow, IssueCellCtx> & { sortKey?: IssueSortKey };

const ISSUE_COLUMNS: IssueColumn[] = [
  { key: "number", label: "#", defaultOn: true, fixed: true, sortKey: "number", cellClass: "mono",
    cell: (r, { results }) => <>
      <IssueLink n={r.number} />
      {r.state === "closed" && <span className="chip sm chip-muted" title="Closed on GitHub">✓ closed</span>}
      {results[r.number] && (
        <span className={`chip chip-${chipTone(results[r.number].status)} sm`}
          title={results[r.number].detail}>{results[r.number].status}</span>
      )}
    </> },
  { key: "title", label: "Title", defaultOn: true, fixed: true, sortKey: "title", cellClass: "col-text",
    cell: (r, { deepReasons }) => <>
      {r.title}{r.is_dup && r.canonical != null && <span className="muted small" title={`Duplicate of #${r.canonical}`}> · dup of <IssueLink n={r.canonical} /></span>}
      {" "}<DeepReasonChip reason={deepReasons.get(r.number)} />
      {r.author_return && <div className="small muted"><AuthorReturnNote ret={r.author_return} /></div>}
    </> },
  { key: "status", label: "Status", defaultOn: false, cellClass: "small col-text",
    title: "Where the issue stands, in one plain sentence",
    cell: (r) => r.status_line.text },
  { key: "author", label: "Author", defaultOn: true, sortKey: "author", cellClass: "muted small",
    cell: (r) => <>
      <AuthorHover author={r.author} trusted={r.trusted_author} stats={r.author_stats} fallback="" />
      {r.maintainer && <> <span className="chip chip-muted sm">maintainer</span></>}
    </> },
  { key: "pain", label: "Pain", defaultOn: true, sortKey: "pain", cellClass: "mono small",
    cell: (r) => r.pain != null ? r.pain.toFixed(2) : "—" },
  { key: "repro", label: "Repro", defaultOn: true, sortKey: "repro", cell: (r) => <ReproChip grade={r.repro_grade} /> },
  { key: "disposition", label: "Disposition", defaultOn: true, sortKey: "disposition",
    title: "The issue pipeline's triage verdict; sorts most-actionable first, unanalyzed last",
    cell: (r) => <DispositionChip d={r.disposition} /> },
  { key: "dups", label: "Dups", defaultOn: true, sortKey: "dups", cellClass: "mono small",
    cell: (r, { sub, expanded, toggleExpand }) => <>
      {r.duplicates.length || "—"}
      {!sub && (r.dup_rows?.length ?? 0) > 0 && (
        <button className="link-btn small row-expander"
          title="Duplicate issues folded under this one. Click to show them"
          onClick={(e) => { e.stopPropagation(); toggleExpand(r.number); }}>
          {expanded.has(r.number) ? "▾" : "▸"} +{r.dup_rows!.length}
        </button>
      )}
    </> },
  { key: "prs", label: "Linked PRs", defaultOn: true, sortKey: "prs", stopOpen: true,
    title: "Sorts by fix evidence: merged referenced fixers first (Fixes/Closes references and PRs named in the issue text), then referenced PRs, then total linked PRs",
    cell: (r) => <LinkedPRs prs={r.linked_prs} count={r.linked_pr_count} referencedCount={r.referenced_pr_count} /> },
  { key: "subsystem", label: "Subsystem", defaultOn: true, sortKey: "subsystem", cellClass: "muted small",
    cell: (r) => r.subsystem ?? "—" },
  { key: "age", label: "Age", defaultOn: true, sortKey: "age", cellClass: "muted small",
    title: "Days since the issue was filed",
    cell: (r) => (r.age_days != null ? `${r.age_days}d` : "—") },
  { key: "fix", label: "Auto-fix", defaultOn: true, sortKey: "fix",
    title: "The auto-fix factory's status; sorts the ones waiting on you first",
    cell: (r) => <FixStatusChip status={r.fix_status} reason={r.fix_reason} /> },
];

function AllIssuesTable({
  rows, total, page, q, sortKey, sortDir, loading, dispFilter, stateFilter, fixFilter, maintainerFilter, cameBackFilter,
  onPage, onSort, onDispFilter, onStateFilter, onFixFilter, onMaintainerFilter, onCameBackFilter, filterSpec, onFilterSpecChange,
  onClearFilters, search, deepReasons, selected, results, onToggle, onToggleAll, closeBar,
}: {
  rows: IssueRow[];
  total: number;
  page: number;
  q: string;
  sortKey: IssueSortKey | "";
  sortDir: SortDir | "";
  loading: boolean;
  dispFilter: string;
  stateFilter: string;
  fixFilter: string;
  maintainerFilter: boolean;
  cameBackFilter: boolean;
  onPage: (page: number) => void;
  onSort: (key: IssueSortKey) => void;
  onDispFilter: (d: string) => void;
  onStateFilter: (s: string) => void;
  onFixFilter: (f: string) => void;
  onMaintainerFilter: (on: boolean) => void;
  onCameBackFilter: (on: boolean) => void;
  filterSpec: IssueFilterSpec;
  onFilterSpecChange: (next: IssueFilterSpec) => void;
  onClearFilters: () => void;
  search: React.ReactNode;
  deepReasons: Map<number, string>;
  selected: Set<number>;
  results: Record<number, IssueExecResult>;
  onToggle: (n: number) => void;
  onToggleAll: (nums: number[], checked: boolean) => void;
  closeBar: React.ReactNode;
}) {
  const pages = Math.max(1, Math.ceil(total / PAGE_SIZE));
  const start = total === 0 ? 0 : (page - 1) * PAGE_SIZE + 1;
  const end = Math.min(total, page * PAGE_SIZE);
  // Which column's filter popout is open, and where to anchor it — mirrors
  // the PR Explorer's per-column filter flyout (#494).
  const [openFilter, setOpenFilter] = useState<{ key: string; rect: DOMRect } | null>(null);
  const { isOn: colOn, toggle: toggleCol, hide: hideCol, move: moveCol, widths: colWidths, setWidth: setColWidth,
    reset: resetCols, orderedColumns, visibleColumns } = useColumnPrefs(ISSUE_COLUMNS, "app-issue-columns");
  const thProps = (col: IssueColumn) => {
    const key = col.sortKey;
    if (!key) return { className: `c-${col.key}`, title: col.title };
    return {
      className: `c-${col.key} sortable-th ${sortKey === key ? "sorted" : ""}`,
      onClick: () => onSort(key),
      role: "button" as const,
      "aria-sort": (sortKey === key ? (sortDir === "asc" ? "ascending" : "descending") : "none") as
        "ascending" | "descending" | "none",
      title: col.title ?? "Click to sort by this column",
    };
  };
  const indicator = (key?: IssueSortKey) => key && sortKey === key ? (sortDir === "asc" ? " ▲" : " ▼") : "";
  const filterBtn = (key: string) => {
    if (!ISSUE_FILTERABLE_COLS.has(key)) return null;
    const active = isIssueColFilterActive(key, filterSpec);
    return (
      <button
        className={`col-filter-btn${active ? " col-filter-active" : ""}`}
        title={`Filter by this column${active ? " (active)" : ""}`}
        onClick={(e) => {
          e.stopPropagation();
          const rect = (e.currentTarget as HTMLElement).getBoundingClientRect();
          setOpenFilter(openFilter?.key === key ? null : { key, rect });
        }}
      >▾</button>
    );
  };
  const { openIssue } = useIssueFlyout();
  const rowClick = (n: number) => (e: React.MouseEvent) => {
    if (e.shiftKey) return;
    if (e.metaKey || e.ctrlKey) { e.preventDefault(); onToggle(n); return; }
    openIssue(n);
  };
  const filterParts = [...(q ? [`text contains "${q}"`] : []), ...buildIssueFilterParts(filterSpec)];
  // Canonical rows whose folded dup-group members are shown inline.
  const [expanded, setExpanded] = useState<Set<number>>(new Set());
  const toggleExpand = (n: number): void => {
    setExpanded((prev) => {
      const next = new Set(prev);
      if (next.has(n)) next.delete(n); else next.add(n);
      return next;
    });
  };

  return (
    <>
      {search}
      <div className="table-toolbar">
        <div className="segmented" title="Filter by GitHub open/closed state">
          {STATE_FILTERS.map((f) => (
            <button key={f.key} className={stateFilter === f.key ? "on" : ""}
              onClick={() => onStateFilter(f.key)}>{f.label}</button>
          ))}
        </div>
        <div className="segmented" title="Filter by the issue pipeline's triage disposition">
          {DISP_FILTERS.map((f) => (
            <button key={f.key} className={dispFilter === f.key ? "on" : ""}
              onClick={() => onDispFilter(f.key)}>{f.label}</button>
          ))}
        </div>
        <Select value={fixFilter} onChange={(next) => onFixFilter(next)}
          title="Filter by the auto-fix factory's status for each issue">
          {FIX_FILTERS.map((f) => <option key={f.key} value={f.key}>{f.label}</option>)}
        </Select>
        <label className="muted small" title="Only issues a maintainer filed, which the auto-fix worker takes first">
          <input type="checkbox" checked={maintainerFilter} onChange={(e) => onMaintainerFilter(e.target.checked)} />
          Filed by a maintainer
        </label>
        <label className="muted small" title="Only open issues whose author came back after we closed their work: reopened it, or filed this one linking what we closed">
          <input type="checkbox" checked={cameBackFilter} onChange={(e) => onCameBackFilter(e.target.checked)} />
          Author came back
        </label>
        <input className="author-in" placeholder="label contains" value={filterSpec.labels ?? ""}
          title="Filter by GitHub label (substring match)"
          onChange={(e) => onFilterSpecChange({ ...filterSpec, labels: e.target.value || undefined })} />
        {filterParts.length > 0 && (
          <button className="link-btn" onClick={onClearFilters}>Clear filters</button>
        )}
        <ColumnToggles columns={orderedColumns} isOn={colOn} toggle={toggleCol} reset={resetCols} />
        <span className="muted small">
          {loading ? "Loading…" : total === 0 ? "No issues" : `${start}-${end} of ${total}`}
        </span>
        <button className="btn-secondary sm" disabled={page <= 1 || loading} onClick={() => onPage(page - 1)}>Prev</button>
        <button className="btn-secondary sm" disabled={page >= pages || loading} onClick={() => onPage(page + 1)}>Next</button>
      </div>
      <FilterSummary parts={filterParts} total={total} unit="issue" />
      {closeBar}
      {openFilter && (
        <IssueColumnFilterPopout
          colKey={openFilter.key}
          spec={filterSpec}
          onChange={onFilterSpecChange}
          rect={openFilter.rect}
          onClose={() => setOpenFilter(null)}
        />
      )}
      <ColumnWidthStyle tableClass="issues-table" widths={colWidths} />
      <div className="table-scroll">
        <table className="grid sortable issues-table">
          <thead><tr>
            <th className="chk-col">
              <input type="checkbox"
                checked={rows.length > 0 && rows.every((r) => selected.has(r.number))}
                ref={(el) => { if (el) el.indeterminate = rows.some((r) => selected.has(r.number)) && !rows.every((r) => selected.has(r.number)); }}
                onChange={(e) => onToggleAll(rows.map((r) => r.number), e.target.checked)}
                title="Select all issues on this page" />
            </th>
            {visibleColumns.map((col) => (
              <th key={col.key} {...thProps(col)} {...columnDragProps(col.key, moveCol)}>
                <span className="th-inner">
                  <span className="th-label">{col.label}{indicator(col.sortKey)}</span>{filterBtn(col.key)}
                  <ColumnHeaderTools label={col.label} onHide={col.fixed ? undefined : () => hideCol(col.key)}
                    onWidth={(w) => setColWidth(col.key, w)} />
                </span>
              </th>
            ))}
          </tr></thead>
          <tbody>
            {rows.flatMap((r) => {
              const renderRow = (row: IssueRow, sub: boolean) => (
                <tr key={row.number} onClick={rowClick(row.number)}
                    className={`rowlink ${sub ? "row-sub" : ""} ${selected.has(row.number) ? "row-selected" : ""}`}>
                  <td className="chk-col" onClick={stopRowOpen}>
                    <input type="checkbox" checked={selected.has(row.number)}
                      onChange={() => onToggle(row.number)} title="Select this issue" />
                  </td>
                  {visibleColumns.map((col) => (
                    <td key={col.key} className={`c-${col.key} ${col.cellClass ?? ""}`} onClick={col.stopOpen ? stopRowOpen : undefined}>
                      {col.cell(row, { sub, results, expanded, toggleExpand, deepReasons })}
                    </td>
                  ))}
                </tr>
              );
              return [
                renderRow(r, false),
                ...(expanded.has(r.number) ? (r.dup_rows ?? []).map((d) => renderRow(d, true)) : []),
              ];
            })}
            {!loading && rows.length === 0 && (
              <tr><td colSpan={visibleColumns.length + 1} className="muted">No matching issues.</td></tr>
            )}
          </tbody>
        </table>
      </div>
    </>
  );
}

export default function Issues() {
  const { botLogin } = useExec();
  const { meta: repoMeta } = useRepoMeta();
  // ?dup=<cluster> deep-links to a duplicate-triage card: any load or in-app
  // navigation carrying that param lands on the Close-out tab (where the card
  // scrolls into view).
  const [sp, setSp] = useSearchParams();
  const dupLinked = sp.get("dup") != null;
  const [groups, setGroups] = useState<IssueDupGroup[]>([]);
  const [likelyItems, setLikelyItems] = useState<IssueLikelyFixedItem[]>([]);
  const [obsoleteItems, setObsoleteItems] = useState<IssueObsoleteItem[]>([]);
  const [tab, setTab] = useState<"dups" | "all">(dupLinked ? "dups" : "all");
  const [q, setQ] = useState(ISSUE_TABLE_FIRST_PAGE.q);
  const [page, setPage] = useState(ISSUE_TABLE_FIRST_PAGE.page);
  const [sortKey, setSortKey] = useState<IssueSortKey | "">(ISSUE_TABLE_FIRST_PAGE.sortKey);
  const [sortDir, setSortDir] = useState<SortDir | "">(ISSUE_TABLE_FIRST_PAGE.sortDir);
  // ?disposition=<key> (e.g. a Home issue card link) lands the All-issues
  // table pre-filtered to that triage disposition ("none" = unanalyzed).
  const dispParam = sp.get("disposition");
  const dispFromUrl = dispParam !== null && DISP_FILTERS.some((f) => f.key === dispParam)
    ? dispParam : ISSUE_TABLE_FIRST_PAGE.disposition;
  const [dispFilter, setDispFilter] = useState(dispFromUrl);
  const [stateFilter, setStateFilter] = useState(ISSUE_TABLE_FIRST_PAGE.state);
  const fixParam = sp.get("fix");
  const fixFromUrl = fixParam !== null && FIX_FILTERS.some((f) => f.key === fixParam)
    ? fixParam : ISSUE_TABLE_FIRST_PAGE.fix;
  const [fixFilter, setFixFilter] = useState(fixFromUrl);
  // ?maintainer=1 keeps the issues a maintainer filed (gates.priority_author).
  const maintainerFromUrl = sp.get("maintainer") === "1";
  const [maintainerFilter, setMaintainerFilter] = useState(maintainerFromUrl);
  // ?came_back=1 keeps the open issues an author returned to (author_returns).
  const cameBackFromUrl = sp.get("came_back") === "1";
  const [cameBackFilter, setCameBackFilter] = useState(cameBackFromUrl);
  // Per-column filters (author/pain/repro/subsystem/dups/linked-PRs/labels) —
  // the issue-side analog of PR Explorer's filter spec (#494).
  const [filterSpec, setFilterSpec] = useState<IssueFilterSpec>(ISSUE_TABLE_FIRST_PAGE.filterSpec);
  const [searchText, setSearchText] = useState("");
  const deep = useDeepSearch("issues");
  const deepIds = deep.ids ?? undefined;
  const tableRead = useMemo(() => issueTableRead({
    q, sortKey, sortDir, disposition: dispFilter, state: stateFilter, fix: fixFilter,
    maintainer: maintainerFilter, cameBack: cameBackFilter, page, filterSpec, numbers: deepIds,
  }), [q, sortKey, sortDir, dispFilter, stateFilter, fixFilter, maintainerFilter, cameBackFilter, page, filterSpec, deepIds]);
  // A first page the tab prefetch already read paints at once; the effect
  // below reads it again.
  const [rows, setRows] = useState<IssueRow[]>(() => peekRead(tableRead)?.items ?? []);
  const [total, setTotal] = useState(() => peekRead(tableRead)?.total ?? 0);
  // Every matching issue, not just this page: Deep Search's candidates.
  const [matchIds, setMatchIds] = useState<number[]>(() => peekRead(tableRead)?.match_ids ?? []);
  const [err, setErr] = useState<string>();
  const [loadingIssues, setLoadingIssues] = useState(() => peekRead(tableRead) === undefined);
  const [loadingDups, setLoadingDups] = useState(dupLinked);
  const [dupsLoaded, setDupsLoaded] = useState(false);
  const [loadingLikely, setLoadingLikely] = useState(dupLinked);
  const [likelyLoaded, setLikelyLoaded] = useState(false);
  // Selection is scoped to the visible page: search/sort/page changes clear it
  // so a close can never hit an issue that has scrolled out of view.
  const [selected, setSelected] = useState<Set<number>>(new Set());
  const [issueResults, setIssueResults] = useState<Record<number, IssueExecResult>>({});
  const startOver = () => { setLoadingIssues(true); setPage(1); setSelected(new Set()); setIssueResults({}); };
  // A filter change also drops the Deep Search overlay, which judged the old result.
  const restart = () => { startOver(); deep.clear(); };
  const setFlagParams = (flags: Record<string, boolean>) => setSp((prev) => {
    for (const [k, on] of Object.entries(flags)) { if (on) prev.set(k, "1"); else prev.delete(k); }
    return prev;
  }, { replace: true });
  const [pendingClose, setPendingClose] = useState<IssueClosePlan | null>(null);

  useEffect(() => {
    let active = true;
    let timer: number | undefined;
    const run = () => {
      runRead(tableRead).then((d) => {
        if (!active) return;
        setRows(d.items);
        setTotal(d.total);
        setMatchIds(d.match_ids);
        setLoadingIssues(false);
        // While the backend's PR snapshot is still cold-loading, the rows lack
        // PR states and author stats (and a Linked-PRs sort lacks its
        // merged-fixer ranking) — refetch quietly until they hydrate.
        if (d.pr_states_loading) timer = window.setTimeout(run, 2000);
      }).catch((e) => {
        if (!active) return;
        setErr(String(e));
        setLoadingIssues(false);
      });
    };
    run();
    return () => { active = false; if (timer !== undefined) window.clearTimeout(timer); };
  }, [tableRead]);

  // The page stays mounted across in-app navigation (App's kept pages), so a
  // link that changes ?disposition= or ?fix= (a Home issue card) sets those
  // filters the way a load does.
  const [prevFilterParams, setPrevFilterParams] = useState([dispParam, fixParam]);
  if (dispParam !== prevFilterParams[0] || fixParam !== prevFilterParams[1]) {
    setPrevFilterParams([dispParam, fixParam]);
    if (dispFromUrl !== dispFilter || fixFromUrl !== fixFilter) {
      restart();
      setDispFilter(dispFromUrl);
      setFixFilter(fixFromUrl);
    }
    if (sp.get("dup") == null) setTab("all");
  }

  const [prevMaintainerParam, setPrevMaintainerParam] = useState(maintainerFromUrl);
  if (maintainerFromUrl !== prevMaintainerParam) {
    setPrevMaintainerParam(maintainerFromUrl);
    if (maintainerFromUrl !== maintainerFilter) {
      restart();
      setMaintainerFilter(maintainerFromUrl);
    }
  }

  const [prevCameBackParam, setPrevCameBackParam] = useState(cameBackFromUrl);
  if (cameBackFromUrl !== prevCameBackParam) {
    setPrevCameBackParam(cameBackFromUrl);
    if (cameBackFromUrl !== cameBackFilter) {
      restart();
      setCameBackFilter(cameBackFromUrl);
    }
    if (cameBackFromUrl) setTab("all");
  }

  // An in-app navigation can add ?dup= while the page is already mounted
  // (e.g. an issue flyout's cluster chip); a param change lands on the
  // Close-out tab the same way an initial load does.
  const dupParam = sp.get("dup");
  const [prevDup, setPrevDup] = useState(dupParam);
  if (dupParam !== prevDup) {
    setPrevDup(dupParam);
    if (dupParam != null) {
      if (!dupsLoaded) setLoadingDups(true);
      if (!likelyLoaded) setLoadingLikely(true);
      setTab("dups");
    }
  }

  useEffect(() => {
    if (tab !== "dups" || dupsLoaded) return;
    let active = true;
    api.issueDuplicates().then((d) => {
      if (!active) return;
      setGroups(d.groups);
      setDupsLoaded(true);
    }).catch(() => {}).finally(() => {
      if (active) setLoadingDups(false);
    });
    return () => { active = false; };
  }, [tab, dupsLoaded]);

  useEffect(() => {
    if (tab !== "dups" || likelyLoaded) return;
    let active = true;
    api.issuesAlreadyFixed().then((d) => {
      if (!active) return;
      setLikelyItems(d.likely_fixed);
      setObsoleteItems(d.obsolete);
      setLikelyLoaded(true);
    }).catch(() => {}).finally(() => {
      if (active) setLoadingLikely(false);
    });
    return () => { active = false; };
  }, [tab, likelyLoaded]);

  if (err) return <div className="error">Failed to load issues: {err}</div>;
  const dupCount = groups.reduce((n, g) => n + g.dups.length, 0);
  const clickSort = (key: IssueSortKey) => {
    startOver();
    const next = cycleSort({ key: sortKey, dir: sortDir }, key, ISSUE_DESC_FIRST);
    setSortKey(next.key);
    setSortDir(next.dir);
  };
  const changeFilterSpec = (next: IssueFilterSpec) => { restart(); setFilterSpec(next); };
  // The translator's spec replaces every filter; what it leaves out resets.
  const applySearch = (spec: IssueSearchSpec) => {
    const { q: nextQ = "", state = ISSUE_TABLE_FIRST_PAGE.state, disposition = "", fix_status = "",
      maintainer = false, author_return = false, ...columns } = spec;
    restart();
    setQ(nextQ); setStateFilter(state); setDispFilter(disposition); setFixFilter(fix_status);
    setMaintainerFilter(maintainer); setCameBackFilter(author_return); setFilterSpec(columns);
    setFlagParams({ maintainer, came_back: author_return });
  };
  const askIssues = async (text: string): Promise<string> => {
    const n = text.match(/^#?(\d+)$/);
    if (n) {
      applySearch({ q: n[1], state: "all" });
      return `searching for #${n[1]}`;
    }
    const { spec, note } = await api.searchIssues(text);
    if (Object.keys(spec).length) applySearch(spec);
    return note;
  };
  const runDeep = async (text: string) => {
    // Mid-load, matchIds still describes the previous filters.
    if (!loadingIssues && await deep.run(text, matchIds)) startOver();
  };

  const toggleOne = (n: number) =>
    setSelected((s) => { const next = new Set(s); if (next.has(n)) next.delete(n); else next.add(n); return next; });
  const toggleAll = (nums: number[], checked: boolean) =>
    setSelected((s) => {
      const next = new Set(s);
      for (const n of nums) { if (checked) next.add(n); else next.delete(n); }
      return next;
    });

  return (
    <div className="issues">
      <div className="detail-head">
        <h1>🐛 Issues</h1>
        <p className="muted">
          GitHub issues from <code>{repoMeta?.repo ?? "the upstream repo"}</code>, clustered by the issue-triage pipeline and
          cross-linked to the PRs that may fix them. Link duplicates to a canonical issue and close them as{" "}
          {botLogin}. Each close is gated, logged and reversible.
        </p>
      </div>

      <SuggestedActions view="issues" />

      <div className="board-controls">
        <div className="segmented">
          <button className={tab === "all" ? "on" : ""} onClick={() => setTab("all")}>
            All issues <span className="count">{loadingIssues && total === 0 ? "…" : total}</span>
          </button>
          <button className={tab === "dups" ? "on" : ""} onClick={() => {
            if (!dupsLoaded) setLoadingDups(true);
            if (!likelyLoaded) setLoadingLikely(true);
            setTab("dups");
          }}>
            Close-out <span className="count">{dupsLoaded ? groups.length : "..."}</span>
          </button>
        </div>
      </div>

      {tab === "dups" ? (
        <>
          <h2 className="closeout-head">Duplicate clusters
            {dupsLoaded && !loadingDups && <span className="muted small"> — {dupCount} duplicate issues across {groups.length} canonical issues</span>}
          </h2>
          {dupsLoaded && dupParam != null && !groups.some((g) => String(g.cluster) === dupParam) && (
            <div className="callout">
              Cluster {dupParam} has no duplicate-triage card. Its members aren't curated duplicates
              (a card needs a diagnosed canonical plus confirmed close-as-dup members).
            </div>
          )}
          {loadingDups ? (
            <SkeletonRows label="Loading duplicate triage…" />
          ) : !dupsLoaded
            ? <div className="callout">Duplicate triage has not loaded yet.</div>
            : groups.length === 0
            ? <div className="callout">No duplicate clusters found. The issue-triage pipeline hasn't surfaced any close-as-dup candidates.</div>
            : <div className="dup-list">{groups.map((g) => <DupGroupCard key={g.canonical} g={g} />)}</div>}

          <h2 className="closeout-head">Likely fixed
            {likelyLoaded && !loadingLikely && <span className="muted small"> — {likelyItems.length} for human review</span>}
          </h2>
          {loadingLikely ? (
            <SkeletonRows label="Loading the likely-fixed list…" />
          ) : likelyLoaded ? <LikelyFixedSection items={likelyItems} /> : null}

          <h2 className="closeout-head">No longer applies
            {likelyLoaded && !loadingLikely && <span className="muted small"> — {obsoleteItems.length} for human review</span>}
          </h2>
          {loadingLikely ? (
            <SkeletonRows label="Loading the obsolete reports…" />
          ) : likelyLoaded ? <ObsoleteSection items={obsoleteItems} /> : null}
        </>
      ) : (
        <AllIssuesTable
          rows={rows}
          total={total}
          page={page}
          q={q}
          sortKey={sortKey}
          sortDir={sortDir}
          loading={loadingIssues}
          dispFilter={dispFilter}
          stateFilter={stateFilter}
          fixFilter={fixFilter}
          maintainerFilter={maintainerFilter}
          cameBackFilter={cameBackFilter}
          onPage={(next) => { setLoadingIssues(true); setPage(next); setSelected(new Set()); setIssueResults({}); }}
          onDispFilter={(d) => { restart(); setDispFilter(d); }}
          onStateFilter={(s) => { restart(); setStateFilter(s); }}
          onFixFilter={(f) => { restart(); setFixFilter(f); }}
          onMaintainerFilter={(on) => { restart(); setMaintainerFilter(on); setFlagParams({ maintainer: on }); }}
          onCameBackFilter={(on) => { restart(); setCameBackFilter(on); setFlagParams({ came_back: on }); }}
          onSort={clickSort}
          filterSpec={filterSpec}
          onFilterSpecChange={changeFilterSpec}
          onClearFilters={() => { restart(); setQ(""); setFilterSpec({}); }}
          search={<>
            <AgentSearchBar value={searchText} onTextChange={setSearchText} unit="issue" ask={askIssues}
              placeholder="e.g. closed bugs filed by maintainers, repro A or B, waiting on the reporter, or describe what to look for"
              onDeepSearch={runDeep} deepBusy={deep.busy} deepProgress={deep.progress} />
            {deep.deep && <DeepSearchBanner deep={deep.deep} unit="issue" onClear={restart} />}
          </>}
          deepReasons={deep.reasons}
          selected={selected}
          results={issueResults}
          onToggle={toggleOne}
          onToggleAll={toggleAll}
          closeBar={selected.size > 0 && (
            <IssueCloseBar selected={[...selected]} rows={rows} onConfirm={setPendingClose} />
          )}
        />
      )}
      {pendingClose && (
        <IssueCloseConfirmDialog plan={pendingClose} selected={[...selected]} rows={rows}
          onResult={(n, res) => setIssueResults((r) => ({ ...r, [n]: res }))}
          onClose={() => setPendingClose(null)}
          onDone={() => setSelected(new Set())} />
      )}
    </div>
  );
}
