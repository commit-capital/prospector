import { useEffect, useState, type ReactNode } from "react";
import { api, type PRDetail, type ExecResult, type MergeProgress, type RunState } from "../api";
import { useExec } from "../ExecContext";
import { TagPicker } from "./TagPicker";
import { CommentEditor } from "./CommentEditor";
import { landed, ExecResultChip } from "./execResult";
import { StaleOverrideConfirm } from "./FactFreshness";
import { suggestedAct, suggestedCanonical, type Act } from "../prAction";
import { InfoTip } from "./InfoTip";
import { dispositionEntry } from "../glossary";
import { Select } from "./Select";
import { useRepoMeta } from "../RepoMetaContext";

// How often the action bar asks for a live merge's step while it waits.
const MERGE_POLL_MS = 2000;

const OPTS: { v: Act; label: string }[] = [
  { v: "MERGE", label: "merge" },
  { v: "APPROVE", label: "approve" },
  { v: "REQUEST_CHANGES", label: "request changes" },
  { v: "COMMENT", label: "comment" },
  { v: "CLOSE", label: "triage close" },
  { v: "CLOSE_DUP", label: "close — dup of" },
  { v: "CLOSE_FIXED", label: "close — already-fixed" },
  { v: "CLOSE_STALE", label: "close — stale" },
  { v: "CLOSE_WONTFIX", label: "close — won't fix" },
  { v: "CLOSE_OVERSIZED", label: "close — too big (break up)" },
];

// The suggestion action each disposition renders as (suggest.py).
const DISPO_ACTION: Record<string, string> = {
  "merge": "MERGE", "request-changes": "REQUEST_CHANGES", "close-dup": "CLOSE_DUP",
  "close-fixed": "CLOSE_FIXED", "close-stale": "CLOSE_STALE", "close-wontfix": "CLOSE_WONTFIX",
  "close-oversized": "CLOSE_OVERSIZED", "needs-human": "REVIEW",
};

const isClose = (a: Act) => a.startsWith("CLOSE");
const isReviewEvent = (a: Act) => a === "APPROVE" || a === "REQUEST_CHANGES" || a === "COMMENT";
const reviewEvent = (a: Act) => a === "APPROVE" ? "approve" : a === "REQUEST_CHANGES" ? "request-changes" : "comment";

/** The PR detail page's Summary panel: `summary` (what the PR is and what we
 *  found), then the one action surface — comment / approve / request-changes /
 *  merge / close, plus reopen. The agent's recommendation is the pre-selected
 *  action; merge is gated by pr.merge_gate. */
export function PRActionBar({ pr, runState, onActed, summary }:
  { pr: PRDetail; runState?: RunState; onActed?: () => void; summary?: ReactNode }) {
  const { botLogin, dryRun, canMergeUpstream, reportResult } = useExec();
  const branch = useRepoMeta().meta?.default_branch ?? "the default branch";
  const [action, setAction] = useState<Act>(() => suggestedAct(pr));
  const [method, setMethod] = useState("squash");
  const [canonical, setCanonical] = useState(() => suggestedCanonical(pr));
  const [tags, setTags] = useState<string[]>([]);
  const [reason, setReason] = useState("");
  const [noteOpen, setNoteOpen] = useState(false);
  // Why to merge past a compile preflight that could not run (no Docker, a base
  // that will not build); offered only after a merge comes back compile_waivable.
  const [compileReason, setCompileReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<ExecResult | null>(null);
  // The step a live merge in flight has reached, polled while the click waits.
  const [mergeStep, setMergeStep] = useState<MergeProgress | null>(null);
  // A refusal because the PR moved past the facts this action quotes. Holds the
  // whole result so the confirm can name the drift and the detail.
  const [staleBlock, setStaleBlock] = useState<ExecResult | null>(null);
  // Comment the configured bot will post — pre-filled with the default for the action,
  // editable. null edit = use the default.
  const [defComment, setDefComment] = useState("");
  const [edited, setEdited] = useState<string | null>(null);
  const [openComment, setOpenComment] = useState(isReviewEvent(suggestedAct(pr)));

  const mergeLive = busy && action === "MERGE" && !dryRun;
  useEffect(() => {
    if (!mergeLive) { setMergeStep(null); return; } // eslint-disable-line react-hooks/set-state-in-effect -- the step belongs to the click that ended
    let live = true;
    const poll = () => {
      api.mergeProgress(pr.number)
        .then((p) => { if (live) setMergeStep(p.running ? p : null); })
        .catch(() => {});
    };
    poll();
    const t = window.setInterval(poll, MERGE_POLL_MS);
    return () => { live = false; window.clearInterval(t); };
  }, [mergeLive, pr.number]);

  const sug = pr.suggestion;
  const mergeGate = pr.merge_gate;
  const dispoEntry = dispositionEntry(pr.disposition);
  // The suggestion's own rationale shows only when it departs from the
  // disposition, whose reasons the card's Details already carry.
  const sugDiffers = !!sug && sug.action !== (pr.disposition ? DISPO_ACTION[pr.disposition] : undefined);
  const postsComment = action !== "MERGE";

  useEffect(() => { setResult(null); setStaleBlock(null); }, [dryRun]); // eslint-disable-line react-hooks/set-state-in-effect -- clear stale chip on mode flip
  useEffect(() => { setEdited(null); }, [action, canonical]); // eslint-disable-line react-hooks/set-state-in-effect -- edit was for the old wording
  useEffect(() => { setOpenComment(isReviewEvent(action)); }, [action]); // eslint-disable-line react-hooks/set-state-in-effect -- match the editor open-state to the action

  // Fetch the default comment for the chosen action. Closes get the executor's
  // default; request-changes gets the suggestion endpoint's rendered body (auto-
  // fills a leaked secret's `VAR in file`). For comment/approve we seed the
  // agent's suggested text when it matches the selected event, else blank — the
  // operator writes it. Merge posts nothing.
  useEffect(() => {
    let live = true;
    const seedFromSuggestion = sug && suggestedAct(pr) === action ? (sug.bot_comment ?? "") : "";
    let p: Promise<string>;
    if (action === "MERGE") p = Promise.resolve("");
    else if (action === "REQUEST_CHANGES") p = api.suggestForAction(pr.number, "request-changes").then((s) => s.bot_comment ?? "");
    // close-oversized and close-wontfix render through the suggestion endpoint so
    // they can pull this PR's cluster's merge PRs (#183) or the scope rule it
    // breaks into the comment.
    else if (action === "CLOSE_OVERSIZED") p = api.suggestForAction(pr.number, "close-oversized").then((s) => s.bot_comment ?? "");
    else if (action === "CLOSE_WONTFIX") p = api.suggestForAction(pr.number, "close-wontfix").then((s) => s.bot_comment ?? "");
    else if (isClose(action)) p = api.defaultComment(action, action === "CLOSE_DUP" && canonical ? Number(canonical) : undefined).then((d) => d.comment);
    else p = Promise.resolve(seedFromSuggestion); // comment / approve
    p.then((c) => { if (live) setDefComment(c || ""); }).catch(() => {});
    return () => { live = false; };
  }, [action, canonical, pr.number]); // eslint-disable-line react-hooks/exhaustive-deps

  const commentText = edited ?? defComment;
  const isEdited = edited != null && edited !== defComment;
  const needsCanon = action === "CLOSE_DUP" && !canonical;
  const needsBody = action === "REQUEST_CHANGES" && !commentText.trim();
  // An overridable gate — a YELLOW security verdict, no security review at all,
  // or an escalate verify outcome — opens once the operator types a reason (🔒
  // box below); the backend logs it for the block it cleared (override_kind)
  // before merging.
  const mergeOverride = action === "MERGE" && !mergeGate?.ok && !!mergeGate?.overridable && !!reason.trim();
  const overrideNoun = mergeGate?.override_kind === "verify" ? "verify-escalate override"
    : mergeGate?.override_kind === "unreviewed" ? "reason to merge without a security review"
    : "security-YELLOW override";
  // An override is typed into the private note, so it opens whenever one is due.
  const overrideDue = action === "MERGE" && !!mergeGate?.overridable && !mergeGate?.ok;
  const mergeBlocked = action === "MERGE" && (!canMergeUpstream || !(mergeGate?.ok || mergeOverride));
  const alreadyDone = !dryRun && !!runState?.done;
  const blocked = needsCanon || needsBody || mergeBlocked;
  const toggle = (t: string) => setTags((s) => s.includes(t) ? s.filter((x) => x !== t) : [...s, t]);

  /** Post the selected action. `overrideStale` re-sends after the operator has
   *  confirmed the drift the backend refused on; a stale refusal parks in
   *  `staleBlock` and renders the confirm instead of a result chip. */
  const post = async (overrideStale: boolean, waiveCompile = false): Promise<void> => {
    setBusy(true);
    let r: ExecResult;
    try {
      if (action === "MERGE") {
        r = await api.mergePr(pr.number, dryRun, method, reason.trim() || undefined,
                              waiveCompile ? compileReason.trim() : undefined);
      } else if (isReviewEvent(action)) {
        r = await api.submitReview(pr.number, reviewEvent(action), commentText, dryRun,
                                   reason || undefined, tags, overrideStale);
      } else {
        r = await api.executePr(pr.number, {
          pr: pr.number, action, canonical: canonical ? Number(canonical) : undefined,
          tags, reason: reason || undefined, comment: commentText || undefined,
          override_stale: overrideStale,
        }, dryRun);
      }
    } catch (e) {
      r = { pr: pr.number, action, status: "error",
            detail: `the request failed: ${e instanceof Error ? e.message : String(e)}` };
    } finally {
      setBusy(false);
    }
    if (r.status === "stale" && r.stale) { setStaleBlock(r); return; }
    setStaleBlock(null);
    setResult(r);
    reportResult(r);
    if (landed(r)) onActed?.();
  };

  const fire = async () => {
    if (blocked) return;
    if (alreadyDone && !window.confirm(`#${pr.number} was already actioned at ${runState?.at}. Act again anyway?`)) return;
    let confirmMsg: string;
    if (action === "MERGE") confirmMsg = `⚠ PERMANENT: merge #${pr.number} upstream as ${botLogin}?${mergeOverride ? ` Your reason will be logged as the ${overrideNoun}.` : ""} This cannot be undone.`;
    else if (isClose(action)) confirmMsg = `Post this comment and close #${pr.number} as ${botLogin} (reopenable)?`;
    else confirmMsg = `Submit a "${reviewEvent(action)}" review on #${pr.number} as ${botLogin}?`;
    if (!dryRun && !window.confirm(confirmMsg)) return;
    await post(false);
  };

  const mergeWithoutCompile = async () => {
    if (!compileReason.trim()) return;
    if (!window.confirm(`⚠ PERMANENT: merge #${pr.number} upstream as ${botLogin} without a compile verdict? Your reason will be logged with the merge. This cannot be undone.`)) return;
    await post(false, true);
  };

  const reopen = async () => {
    if (!dryRun && !window.confirm(`Reopen #${pr.number}, remove the bot's closing comment, and withdraw any change request?`)) return;
    setBusy(true);
    const r = await api.reopenPr(pr.number, dryRun);
    setResult(r);
    setBusy(false);
    reportResult(r);
    if (landed(r)) onActed?.();
  };

  // stable-width fire label (spinner shows busy, so width never jumps)
  const fireLabel = (() => {
    if (action === "MERGE") return !(mergeGate?.ok || mergeOverride) ? "⛔ Merge blocked" : !canMergeUpstream ? "⛔ can't merge" : dryRun ? "Merge (dry)" : "● Merge";
    if (action === "APPROVE") return dryRun ? "Approve (dry)" : "● Approve";
    if (action === "REQUEST_CHANGES") return dryRun ? "Request changes (dry)" : "✎ Request changes";
    if (action === "COMMENT") return dryRun ? "Comment (dry)" : "● Comment";
    return alreadyDone ? "↻ re-close" : dryRun ? "Close (dry)" : "● Close";
  })();
  const fireTitle = mergeBlocked
    ? (!canMergeUpstream ? `No ${botLogin} token on this machine — merges run as ${botLogin} (dry-run only).` : mergeGate?.reason || "merge gate")
    : needsCanon ? "enter the canonical PR #" : needsBody ? "a request-changes review needs a comment"
    : alreadyDone ? `already actioned at ${runState?.at} — click to act again` : "";

  return (
    <section className={`suggestion summary-panel tone-${sug?.tone ?? "muted"}`} id="pr-actions">
      <h3 className="summary-title">Summary</h3>
      {summary}
      <div className="summary-action">
      {sug && (
        <div className="sug-headline">
          <span className="analysis-label">Suggested action:</span>{" "}
          <b>{dispoEntry ? <InfoTip entry={dispoEntry}>{sug.label}</InfoTip> : sug.label}</b>
          {sug.accept && (sug.reversible
            ? <span className="rev-badge rev-ok" title="Reversible — closes can be reopened, comments deleted.">reversible</span>
            : <span className="rev-badge rev-perm" title="PERMANENT — a merge cannot be undone. Review carefully.">⚠ permanent</span>)}
        </div>
      )}
      {pr.disposition && pr.proposed_action?.fresh === false && (
        <div className="sug-stale">⟳ The PR changed since we reviewed it, so this may be out of date.</div>
      )}

      {/* the one action row */}
      <div className="pr-actions-wrap stacked">
        <div className="pr-actions">
          <Select value={action} onChange={(next) => setAction(next as Act)} disabled={busy}>
            {OPTS.map((o) => <option key={o.v} value={o.v}>{o.label}</option>)}
          </Select>
          {action === "MERGE" && (
            <Select value={method} onChange={(next) => setMethod(next)} disabled={busy} title="Merge method">
              <option value="squash">squash</option>
              <option value="merge">merge</option>
              <option value="rebase">rebase</option>
            </Select>
          )}
          {action === "CLOSE_DUP" && (
            <input className="canon" placeholder="#" value={canonical} onChange={(e) => setCanonical(e.target.value.replace(/\D/g, ""))} disabled={busy} />
          )}
          <button className={`btn-primary sm btn-stable ${busy ? "is-busy" : ""} ${!dryRun ? "btn-live" : ""}`}
            onClick={fire} disabled={busy || blocked} title={fireTitle}>
            <span className="btn-stable-label">{fireLabel}</span>
            {busy && <span className="spinner btn-stable-spinner" aria-hidden="true" />}
          </button>
          {runState?.done && runState.undoable && (
            <button className="btn-secondary sm" onClick={reopen} disabled={busy} title="Undo: reopen + remove bot comment + withdraw any change request">↩ Reopen</button>
          )}
          {result && <ExecResultChip result={result} />}
        </div>
        {sug && sugDiffers && !(action === "MERGE" && !mergeGate?.ok && sug.rationale === mergeGate?.reason) && (
          <div className="sug-verify">{sug.label}: {sug.rationale}</div>
        )}
        {sug?.needs_verify && (
          <div className="sug-verify" title="The AI's evidence here is thin — check it before firing.">⚠ Needs your check: {sug.needs_verify}</div>
        )}
        {result?.detail && (result.status === "error" || result.status === "blocked") && (
          <div className="sug-comment muted-note" role="alert">⛔ {result.detail}</div>
        )}
        {action === "MERGE" && !dryRun && result?.status === "blocked" && result.compile_waivable && (
          <div className="pr-tags" title="The compile check could not run on this machine, so it has no verdict on this PR. A real compile failure is never waivable.">
            <span className="muted small">The compile check could not run. To merge without it, say why (logged with the merge):</span>
            <textarea className="modal-text" rows={2} placeholder={`e.g. 'no Docker on this machine; CI green against current ${branch}'`}
              value={compileReason} onChange={(e) => setCompileReason(e.target.value)} disabled={busy} />
            <div>
              <button className="btn-secondary sm" onClick={() => { void mergeWithoutCompile(); }}
                disabled={busy || !compileReason.trim()}>Merge without compile check</button>
            </div>
          </div>
        )}
        {mergeLive && (
          <div className="sug-comment muted-note" role="status"
            title="Unless this machine switches it off, the merge runs its compile preflight before it fires; a cold base builds an image first.">
            ⏳ {mergeStep?.step ?? "starting the merge"}…
            {mergeStep?.started_at && <> · running since {new Date(mergeStep.started_at).toLocaleTimeString()}</>}
          </div>
        )}

        {/* The PR moved past the facts this action quotes. Nothing was posted;
            the operator confirms the drift or goes and re-analyzes. */}
        {staleBlock?.stale && (
          <StaleOverrideConfirm block={staleBlock.stale} detail={staleBlock.detail} busy={busy}
            onCancel={() => setStaleBlock(null)} onConfirm={() => { void post(true); }} />
        )}

        {action === "MERGE" && !mergeGate?.ok && mergeGate?.reason && (
          <div className="sug-verify" title="gates.merge_eligibility — this PR hasn't passed every check we ran on it.">
            {mergeOverride
              ? <>⚠ {mergeGate.override_kind === "verify" ? "verify escalated"
                  : mergeGate.override_kind === "unreviewed" ? "no security review"
                  : "security YELLOW"} — merging logs your reason as the override</>
              // An overridable gate has one blocker: the reason must clear every refusal.
              : <>⛔ Merge blocked{mergeGate.blockers.length > 1
                  ? <>:<ul>{mergeGate.blockers.map((b) => <li key={b}>{b}</li>)}</ul></>
                  : <> — {mergeGate.reason}{mergeGate.overridable ? " — type an override reason below to merge anyway" : ""}</>}</>}
          </div>
        )}
        {action === "MERGE" && mergeGate?.ok && (
          <div className="sug-comment muted-note">↳ merges via {method} — no comment is posted.</div>
        )}

        {/* comment editor — every action that posts a comment */}
        {postsComment && (
          <CommentEditor botLogin={botLogin} value={commentText} isEdited={isEdited}
            open={openComment} onToggle={() => setOpenComment((o) => !o)}
            onChange={setEdited} onReset={() => setEdited(null)}
            placeholder={action === "REQUEST_CHANGES" ? "what needs to change (required)" : "comment posted to the PR (optional)"} />
        )}

        {/* private reason tags + note — training data, never posted; rides
            whichever action fires */}
        {overrideDue || noteOpen ? (
          <div className="pr-tags">
            <span className="muted small">{overrideDue
              ? `🔒 override reason (private — logged to the store as the ${overrideNoun}, never posted):`
              : "🔒 reason + note (private, optional — training data, not posted):"}</span>
            <TagPicker selected={tags} onToggle={toggle} />
            <textarea className="modal-text" rows={2} placeholder="optional note: e.g. 'merging despite no security review — Easy-Lane, trusted author, cold path'"
              value={reason} onChange={(e) => setReason(e.target.value)} />
          </div>
        ) : (
          <button className="sug-comment-toggle" onClick={() => setNoteOpen(true)}
            title="Tag why you took this action and add a note. Kept as training data; never posted.">
            🔒 Add private note
          </button>
        )}
      </div>
      </div>
    </section>
  );
}
