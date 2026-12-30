import { useState } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import { api, type IssueDetail, type IssueFixFollowup, type IssueFixTriage, type IssueFixRun, type IssuePR, type ObsoleteEvidence } from "../../api";
import { AnalyzeJobLink } from "../AnalyzeJobLink";
import { Collapsible } from "../Collapsible";
import { PRLink } from "../PRLink";
import { GitHubPRLink } from "../GitHubPRLink";
import { FlyoutIssueLink } from "../FlyoutIssueLink";
import { IssueActionBar } from "../IssueActionBar";
import { DispositionChip, ReproChip } from "../../views/Issues";
import { EVIDENCE, linkStateChip, referencedPrs } from "./issueLinkChips";
import { FixDecisionCards } from "./FixDecisionCards";
import { fixDecision } from "./fixDecision";
import { otherOpenPRs } from "./rivalComparison";
import { WhyHeld } from "./WhyHeld";
import { holdReasons } from "./holdReasons";
import { useExec } from "../../ExecContext";
import { flashTo, issueSectionId } from "../pageAnchor";
import { ago } from "../../factLine";
import { localDateTime } from "../../timeAgo";

type Tone = "green" | "amber" | "red" | "blue" | "purple" | "gold" | "muted";
type Fact = { tone: Tone; text: string; tip: string };

const TIER_TONE: Record<number, Tone> = { 0: "red", 1: "amber" };
const AUTHOR: Record<string, Fact> = {
  prospector: { tone: "purple", text: "🤖 Prospector autofix", tip: "Written and proposed by Prospector's issue-fix lane." },
  maintainer: { tone: "gold", text: "Maintainer", tip: "Opened by a maintainer of the repository." },
  community: { tone: "muted", text: "Community", tip: "Opened by a community contributor." },
};

function tierFact(tier: number | null | undefined): Fact | null {
  if (tier == null) return null;
  return { tone: TIER_TONE[tier] ?? "green", text: `T${tier}`,
           tip: "How central the changed files are: tier 0 is core, tier 3 a leaf." };
}

function checksFact(p: IssuePR): Fact | null {
  const c = p.facts?.checks;
  if (!c || !c.total) return null;
  return { tone: c.failed ? "red" : c.passed < c.total ? "amber" : "green", text: `${c.passed}/${c.total} checks`,
           tip: "Prospector checks passed out of the checks that ran on this PR." };
}

/** Where our proposed PR stands: merged or closed upstream, else the follow-up's state. */
function statusFact(p: IssuePR, followup: IssueFixFollowup | null, rationale: string | null): Fact | null {
  if (p.state === "merged") return { tone: "purple", text: "Merged", tip: "Merged upstream." };
  if (p.state === "closed") return { tone: "muted", text: "Closed", tip: "Closed upstream without merging." };
  if (!followup) return null;
  const why = followup.judged?.reason ?? followup.reason ?? "";
  if (followup.state === "handed-back") {
    return { tone: "amber", text: "Needs review", tip: [rationale, why && `Follow-up: ${why}.`].filter(Boolean).join("\n\n") };
  }
  if (followup.state === "ready") return { tone: "green", text: "Ready to merge", tip: why };
  if (followup.state === "watching") return { tone: "blue", text: "Watching CI", tip: why };
  return null;
}

/** The proof our fix lane gathered, one fact per kind of evidence. */
function proofFacts(run: IssueFixRun): Fact[] {
  const out: Fact[] = [];
  const missed = run.reviews.flatMap((r) => r.coverage ?? []).filter((c) => c.status === "not-addressed");
  if (missed.length) out.push({ tone: "amber", text: "Partial fix",
    tip: `Not addressed:\n${missed.map((c) => `• ${c.defect}`).join("\n")}` });
  const reps = run.agreement?.reproductions?.length ?? 0;
  if (reps) out.push({ tone: "green", text: "Repro ✓",
    tip: `${reps} independent reproduction${reps === 1 ? "" : "s"} fail on the base and pass with the fix.` });
  const { compile, suite } = run.proof ?? {};
  const newFailures = suite?.new_failures ?? [];
  if (compile?.exit != null && compile.exit !== 0) {
    out.push({ tone: "red", text: "Compile ✗", tip: compile.excerpt ?? "The compile command fails with the fix." });
  } else if (newFailures.length) {
    out.push({ tone: "red", text: "Tests ✗", tip: `New failures: ${newFailures.slice(0, 5).join(", ")}` });
  } else if (suite && !suite.skipped) {
    out.push({ tone: "green", text: "Tests ✓", tip: "It compiles and the full suite shows no new failures"
      + (suite.excluded ? ` (${suite.excluded} files already fail on the base).` : ".") });
  }
  const crossings = run.boundary?.crossings ?? [];
  const concerns = run.reviews.flatMap((r) => r.concerns);
  const safety = run.reviews.find((r) => r.lens === "scope-safety");
  if (crossings.length) {
    out.push({ tone: "amber", text: "Trust boundary", tip: crossings.map((c) => `${c.kind}: ${c.what}`).join("\n") });
  } else if (concerns.length) {
    out.push({ tone: "amber", text: "Review concerns", tip: concerns.join("\n") });
  } else if (safety?.verdict === "safe") {
    out.push({ tone: "green", text: "Safe ✓", tip: safety.reason ?? "The scope-safety review found nothing concerning." });
  }
  const tier = tierFact(run.tier?.tier);
  if (tier) out.push(tier);
  const tried = run.candidates.length;
  const agreed = run.agreement?.agreed?.length ?? 0;
  if (tried > 1) out.push({ tone: agreed === tried ? "green" : "amber", text: `${agreed}/${tried} fixes pass`,
    tip: "Independent fix attempts that passed every reproduction. The smallest one shipped." });
  return out;
}

function FactChips({ facts }: { facts: Fact[] }) {
  return <>{facts.map((f) => <span key={f.text} className={`chip chip-${f.tone} sm`} title={f.tip}>{f.text}</span>)}</>;
}

/** One PR that may fix the issue: who wrote it, then a line of short facts. */
function FixPRRow({ p, d }: { p: IssuePR; d: IssueDetail }) {
  const run = d.fix_run ?? null;
  const ours = run?.proposal?.pr != null && String(run.proposal.pr) === String(p.pr);
  const kind = ours ? "prospector" : p.facts?.author_kind ?? null;
  const followup = ours && d.fix_followup && String(d.fix_followup.pr) === String(p.pr) ? d.fix_followup : null;
  const facts: Fact[] = [];
  if (ours && run) {
    const status = statusFact(p, followup, d.analysis?.rationale ?? null);
    if (status) facts.push(status);
    facts.push(...proofFacts(run));
  } else {
    const state = linkStateChip(p);
    if (state) facts.push({ tone: state.cls === "chip-purple" ? "purple" : "muted", text: state.label, tip: "Current state on GitHub" });
    const tier = tierFact(p.facts?.risk_tier);
    if (tier) facts.push(tier);
    if (p.facts?.disposition) facts.push({ tone: "blue", text: `Suggestion: ${p.facts.disposition}`,
      tip: "Prospector's suggested disposition for this PR." });
  }
  const checks = checksFact(p);
  if (checks) facts.push(checks);
  return (
    <div className="fix-pr-row">
      <div className="fix-pr-head">
        {p.in_store ? <PRLink n={p.pr} className="pr-ref" /> : <GitHubPRLink n={p.pr} className="pr-ref" />}
        {kind && <FactChips facts={[AUTHOR[kind]]} />}
      </div>
      <div className="fix-pr-body">
        <span className="fix-pr-title" title={EVIDENCE[p.how ?? ""]}>{p.title}</span>
        {facts.length > 0 && <div className="fix-pr-facts"><FactChips facts={facts} /></div>}
      </div>
    </div>
  );
}

/** The PRs with evidence that they fix the issue, our own first. */
function FixPRs({ d }: { d: IssueDetail }) {
  const strong = referencedPrs(d.linked_prs, d.fix_run?.proposal?.pr);
  const weak = d.linked_pr_count - strong.length;
  if (!strong.length && !weak) return <span className="muted">None yet.</span>;
  return (
    <div className="fix-prs">
      {strong.map((p) => <FixPRRow key={p.pr} p={p} d={d} />)}
      {weak > 0 && (
        <div className="muted small" title="PRs that only share the issue's subsystem, or name it without claiming to fix it">
          +{weak} weakly linked
        </div>
      )}
    </div>
  );
}

/** The status sentence, its pointing phrase a link that scrolls to and
 *  flashes the section it names. */
function StatusText({ line }: { line: IssueDetail["status_line"] }) {
  const at = line.see ? line.text.indexOf(line.see.phrase) : -1;
  if (!line.see || at < 0) return <>{line.text}</>;
  const id = issueSectionId(line.see.section);
  const end = at + line.see.phrase.length;
  return (
    <>
      {line.text.slice(0, at)}
      <a href={`#${id}`} onClick={(e) => {
        const el = document.getElementById(id);
        if (!el) return;
        e.preventDefault();
        flashTo(el, "center");
      }}>{line.text.slice(at, end)}</a>
      {line.text.slice(end)}
    </>
  );
}

/** Where the issue stands, the bug, and the fix it needs, in a sentence each.
 *  ANALYZE writes the card; without one, the analysis gist stands in for the
 *  bug and our fix's summary for the fix. */
function IssueStory({ d }: { d: IssueDetail }) {
  const card = d.display;
  const bug = card?.bug ?? d.analysis?.gist;
  const ours = d.fix_run?.ending === "fixed" ? d.fix_run.summary : null;
  return (
    <dl className="pr-story">
      <dt>Status</dt><dd><b><StatusText line={d.status_line} /></b></dd>
      {bug && <><dt>The bug</dt><dd>{bug}</dd></>}
      {card ? <><dt>Suggested fix</dt><dd>{card.fix}</dd></>
        : ours ? <><dt>Our fix</dt><dd>{ours}</dd></>
        : !d.analysis && <><dt>Suggested fix</dt>
                           <dd><AnalyzeJobLink kind="issue-analyze" label="Issue analysis" /></dd></>}
    </dl>
  );
}

/** A fix held up by Prospector itself rather than the code: a fault to fix in
 *  Prospector, not one to retry. */
function ProspectorFault({ d }: { d: IssueDetail }) {
  const f = d.prospector_fault;
  if (!f) return null;
  return (
    <div className="verdict-banner v-risk" role="alert">
      <span className="vb-icon">🛠️</span>
      <div>
        <div className="vb-headline">{f.certain ? "Prospector broke" : "Likely a Prospector bug"}</div>
        <div>{f.text}</div>
        <div className="vb-detail">Fix this in Prospector; retrying the fix as it stands will likely fail the same way.</div>
      </div>
    </div>
  );
}

/** What happened to our fix once there is one to tell; until then, "Prospector
 *  analysis:" — the triage verdict's chips, then its reasoning, marked as older
 *  when a fix attempt started after it. */
function IssueAnalysis({ d }: { d: IssueDetail }) {
  if (d.story) {
    return (
      <div className="issue-analysis">
        <div className="analysis-label">What happened</div>
        <div className="issue-rationale">{d.story.text}</div>
      </div>
    );
  }
  const a = d.analysis;
  if (!a) return <div className="muted small">Not yet analyzed. Run Issue analysis from the Control tab.</div>;
  const started = d.fix_run?.started;
  const older = !!(a.checked_at && started && a.checked_at < started);
  return (
    <div className={`issue-analysis${older ? " muted" : ""}`}>
      <div className="analysis-line">
        <span className="analysis-label">Prospector analysis{older ? ", from before the fix attempt" : ""}:</span>
        <DispositionChip d={a.disposition} pr={d.supporting_pr} />
        <ReproChip grade={d.repro_grade} />
        {a.canonical != null && <span className="muted small">duplicate of <FlyoutIssueLink n={a.canonical} /></span>}
        {a.fixed_by != null && <span className="muted small">fixed by <PRLink n={a.fixed_by} /></span>}
        {a.checked_at && <span className="muted small" title={localDateTime(a.checked_at)}>checked {ago(a.checked_at)}</span>}
      </div>
      {a.rationale && <div className="issue-rationale">{a.rationale}</div>}
      {a.asks && a.asks.length > 0 && (
        <>
          <div className="muted small">Asks for the reporter:</div>
          <ul className="issue-asks">{a.asks.map((ask, i) => <li key={i}>{ask}</li>)}</ul>
        </>
      )}
    </div>
  );
}

const EVIDENCE_ROWS: { key: keyof ObsoleteEvidence; label: string }[] = [
  { key: "what_changed", label: "What changed" },
  { key: "change_source", label: "Source" },
  { key: "original_scenario", label: "Why the report no longer applies" },
  { key: "replacement_check", label: "Replacement checked" },
];

/** What find-fixed found: why the issue is obsolete, or probably fixed. */
function FindFixedNote({ d }: { d: IssueDetail }) {
  const evidence = d.obsolete_evidence;
  if (evidence) {
    return (
      <dl className="obsolete-evidence">
        {EVIDENCE_ROWS.map(({ key, label }) => (
          <div key={key}><dt className="muted small">{label}</dt><dd>{evidence[key]}</dd></div>
        ))}
      </dl>
    );
  }
  return d.story && d.analysis?.disposition === "likely-fixed" && d.analysis.rationale && (
    <div className="issue-analysis">
      <div className="analysis-label">Probably fixed already, not confirmed:</div>
      <div className="issue-rationale">{d.analysis.rationale}</div>
    </div>
  );
}

const GAP_LABEL: Record<NonNullable<IssueFixTriage["gaps"]>[number]["kind"], string> = {
  "several-asks": "Several asks", "no-repro": "Missing detail", unsettled: "Unsettled behavior",
};
const ASKED: Record<string, string> = {
  posted: "asked on the issue", "dry-run": "would ask (dry run)", capped: "asked as often as it may",
  "out-of-scope": "not asked: public comments are off for this issue", refused: "not asked: the comment failed its checks",
  error: "not asked: posting failed",
};

/** Where the issue stands against the report bar: what its author was asked,
 *  or why it waits on you, and the triage's read of a cleaner fix. */
function ReportBar({ d }: { d: IssueDetail }) {
  const t = d.fix_triage;
  if (!t) return null;
  const yours = t.verdict === "skip" && (t.kind === "too-big" || t.kind === "intended");
  if (t.verdict !== "ask" && !yours && !t.approach) return null;
  return (
    <div className="issue-analysis">
      <div className="analysis-line">
        <span className="analysis-label">Report bar:</span>
        {t.verdict === "ask" ? <span>waiting on the reporter, {ASKED[t.asked ?? ""] ?? "not yet asked"}</span>
          : yours ? <span>{t.kind === "too-big" ? "too big for one PR" : "the code means this behavior"}, needs your call</span>
          : <span>met</span>}
        {!t.current && <span className="muted small">the reporter replied or edited it; judging again</span>}
      </div>
      {t.verdict === "ask" && t.gaps && t.gaps.length > 0 && (
        <ul className="issue-asks">{t.gaps.map((g, i) => (
          <li key={i}><b>{GAP_LABEL[g.kind] ?? g.kind}:</b> {g.ask}
            {g.kind === "unsettled" && t.readings && t.readings.length > 0 && (
              <ul>{t.readings.map((r, j) => <li key={j}>{r}</li>)}</ul>)}
          </li>))}
        </ul>
      )}
      {yours && t.reason && <div className="issue-rationale">{t.reason}</div>}
      {t.approach && <div className="muted small">Cleaner fix than the report proposes: {t.approach}</div>}
    </div>
  );
}

/** Go with another author's open PR as the fix in place of ours, or take that
 *  back (issue_triage/fix_choice.py). The bot recommends the chosen PR on it. */
function ChoosePR({ d, onChanged }: { d: IssueDetail; onChanged: () => void }) {
  const { botLogin, dryRun } = useExec();
  const others = otherOpenPRs(d);
  const [pr, setPr] = useState<number | null>(others[0] ?? null);
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const run = async (call: () => Promise<unknown>) => {
    setBusy(true); setError(null);
    try { await call(); onChanged(); }
    catch (e) { setError(e instanceof Error ? e.message : String(e)); }
    finally { setBusy(false); }
  };
  if (d.state !== "open") return null;
  if (d.fix_choice) {
    return (
      <div className="choose-pr">
        <button className="btn-secondary sm" disabled={busy}
          title="Let the auto-fix take this issue again. The bot's comment stays on the PR."
          onClick={() => run(() => api.unchooseIssuePR(d.number))}>
          Undo: stop going with #{d.fix_choice.pr}
        </button>
        {error && <span className="small" style={{ color: "var(--red)" }}>{error}</span>}
      </div>
    );
  }
  if (!others.length || d.fix_status === "running") return null;
  const choose = () => {
    if (pr == null) return;
    if (!dryRun && !window.confirm(`Go with #${pr} as the fix for #${d.number}? `
        + `${botLogin} will comment on #${pr} recommending it.`)) return;
    void run(() => api.chooseIssuePR(d.number, pr, reason.trim(), dryRun));
  };
  return (
    <div className="choose-pr">
      {others.length > 1 && (
        <select value={pr ?? ""} disabled={busy} onChange={(e) => setPr(Number(e.target.value))}>
          {others.map((n) => <option key={n} value={n}>#{n}</option>)}
        </select>
      )}
      <input value={reason} disabled={busy}
        placeholder="Why (optional, kept in Prospector)" onChange={(e) => setReason(e.target.value)} />
      <button className="btn-primary sm" disabled={busy || pr == null} onClick={choose}
        title="Stop the auto-fix on this issue, move the PR up the review queues, and have the bot recommend it on the PR">
        {dryRun ? `Go with #${pr} (dry run)` : `Go with #${pr}`}
      </button>
      {error && <span className="small" style={{ color: "var(--red)" }}>{error}</span>}
    </div>
  );
}

function suggestedAction(d: IssueDetail): string {
  if (d.fix_choice) return `Going with #${d.fix_choice.pr} as the fix`
    + (d.fix_choice.reason ? `: ${d.fix_choice.reason}` : "");
  const decision = fixDecision(d);
  if (decision) return `Needs your review: approve as-is or ${decision.partial ? "request a full fix" : "send it back"}`;
  if (d.fix_approved && d.fix_pr != null) return `Approved: #${d.fix_pr} is with the maintainers`;
  if (d.fix_pr == null && d.fix_holds?.length) return "Needs your review: open the fix's PR or send it back";
  const a = d.analysis;
  switch (a?.disposition) {
    case "close-dup": return `Close as a duplicate of #${a.canonical}`;
    case "close-fixed": return a.fixed_by ? `Close as already fixed by #${a.fixed_by}` : "Close as already fixed";
    case "close-stale": return "Close as no longer applicable: the product changed";
    case "request-changes": return "Wait for the reporter to fix the report";
    case "request-repro": return "Ask the reporter for a reproduction";
    case "likely-fixed": return "Verify the reported problem is gone on the default branch before closing";
    case "link-pr": return "Keep open: a linked PR addresses it";
    case "needs-human": return "Needs your decision";
    case "close-disputed": return d.fix_closed?.disputed
      ? `${d.fix_closed.disputed.by} replied after Prospector closed this as ${d.fix_closed.kind}: reopen it or leave it closed`
      : "The author replied after Prospector closed this";
    default: return "Not yet analyzed";
  }
}

/** The issue page's Summary panel: the bug and its fix, the report, the PRs
 *  that may fix it, our analysis, and the one action surface. */
export function IssueSummary({ d, onChanged }: { d: IssueDetail; onChanged: () => void }) {
  const decision = fixDecision(d);
  return (
    <section className="suggestion summary-panel issue-summary tone-yellow">
      <h3 className="summary-title">Summary</h3>
      <ProspectorFault d={d} />
      <IssueStory d={d} />
      <WhyHeld d={d} reasons={d.fix_choice ? [] : holdReasons(d)} />
      {d.body && (
        <Collapsible className="summary-description" summary={<>Full issue report</>}>
          <div className="markdown prbody-md" style={{ maxHeight: "none" }}>
            <ReactMarkdown remarkPlugins={[remarkGfm]}>{d.body}</ReactMarkdown>
          </div>
        </Collapsible>
      )}
      <div>
        <div className="analysis-label">PRs that may fix it</div>
        <FixPRs d={d} />
      </div>
      <IssueAnalysis d={d} />
      <FindFixedNote d={d} />
      <ReportBar d={d} />
      <div className="summary-action">
        <div className="sug-headline"><span className="analysis-label">Suggested action:</span> <b>{suggestedAction(d)}</b></div>
        <ChoosePR d={d} onChanged={onChanged} />
        {decision ? (
          <>
            <FixDecisionCards key={`${decision.pr}:${d.fix_reason ?? ""}`} d={d} decision={decision}
                              onChanged={onChanged} />
            <Collapsible summary={<>Comment on or close the issue instead</>}>
              <IssueActionBar d={d} onActed={onChanged} />
            </Collapsible>
          </>
        ) : <IssueActionBar d={d} onActed={onChanged} />}
      </div>
    </section>
  );
}
