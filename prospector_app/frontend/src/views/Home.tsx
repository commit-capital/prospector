import { useEffect, useState, type CSSProperties, type ReactNode } from "react";
import { Link } from "react-router";
import {
  api, type AdvisoryQueryResult, type AlertQueryResult, type AutonomousItem,
  type FeatureRequestItem, type IssueRow,
  type PRRow, type QueryResult,
} from "../api";
import { AuthorReturnNote } from "../components/AuthorReturn";
import { HomeProgressRow } from "../components/HomeProgressRow";
import { FeatureDecisionButtons } from "../components/FeatureDecisionButtons";
import { FeatureMockup } from "../components/FeatureMockup";
import { LinkedIssues } from "../components/LinkedIssues";
import { PRLink } from "../components/PRLink";
import { useIssueFlyout } from "../useIssueFlyout";
import { useJobStream } from "../useJobStream";
import { useRepoMeta } from "../RepoMetaContext";
import { useSystemHealth } from "../useSystemHealth";
import { SkeletonRows } from "../components/SkeletonRows";
import {
  breakdownHref, cardHref, HOME_BREAKDOWN_ENTRIES, HOME_CARDS, HOME_COUNT_SPECS,
  HOME_GROUPS, HOME_ISSUE_CARDS, issuesHref, painLabel,
  SAMPLE_ISSUE_LIMIT, SAMPLE_LIMIT, SAMPLE_QUERY,
  SECURITY_ADVISORIES_HREF, SECURITY_ADVISORY_QUERY, SECURITY_ALERT_QUERY,
  SECURITY_ALERTS_HREF, SECURITY_CARD,
  type HomeCard, type HomeIssueAction, type HomeSection, type HomeIssueCard, type HomeRowAction,
} from "./homeCards";

// While the backend snapshot is cold-loading, counts come back null with
// loading:true — re-ask on this cadence until real numbers arrive.
const COUNTS_POLL_MS = 1500;

// A sample row's job button: starts the card's per-PR job for this row and
// shows it running (reattaching to a run already going, started anywhere).
// `onDone` fires when the job finishes so the host can refresh its data.
function RowJobButton({ action, pr, onDone }: { action: HomeRowAction; pr: number; onDone: () => void }) {
  const { running, start } = useJobStream(action.kind, { pr }, () => onDone());
  return (
    <button className="link-btn home-row-run" disabled={running} title={action.hint}
      onClick={() => start(`/api/jobs/run/${action.kind}?pr=${pr}`)}>
      {running ? "running…" : `▶ ${action.label}`}
    </button>
  );
}

// One sample PR row in a Home card's table: number (opens the detail flyout),
// title, Community Pain Score, and the issues the PR fixes (open the issue
// flyout) — plus the card's per-PR job button when it carries one. `reason`
// (a handed card's escalation reason) renders as a second line under the
// title, so every escalation says why it was handed back.
function SamplePR({ r, rowAction, onActionDone, reason, cameBack }: {
  r: PRRow;
  rowAction?: HomeRowAction;
  onActionDone: () => void;
  reason?: string | null;
  cameBack?: boolean;
}) {
  return (
    <tr className="home-sample-row">
      <td className="home-sample-pr">
        <PRLink n={r.number} className="mono" />
      </td>
      <td className="home-sample-title" title={r.summary?.one_liner ?? undefined}>
        {r.title ?? "(no title)"}
        {reason && <div className="small muted home-sample-reason" title={reason}>{reason}</div>}
        {cameBack && (r.author_return || r.automation?.bucket === "answered") && (
          <div className="small muted home-sample-reason" title={r.automation?.reason ?? undefined}>
            {r.author_return && <><AuthorReturnNote ret={r.author_return} /> · </>}
            {r.automation?.reason}
          </div>
        )}
      </td>
      <td className="home-sample-pain mono small" title="Community Pain Score — linked-issue pain + PR engagement">
        {painLabel(r.pain_score)}
      </td>
      <td className="home-sample-issues small">
        <LinkedIssues issues={r.issues} limit={SAMPLE_ISSUE_LIMIT} />
      </td>
      {rowAction && (
        <td className="home-sample-run small">
          <RowJobButton action={rowAction} pr={r.number} onDone={onActionDone} />
        </td>
      )}
    </tr>
  );
}

// One Home card: the headline count + title link into the Explorer, and a
// small table of the card's highest-pain member PRs fills the rest — below the
// head inside a track column, to its right on the full-width backstop. `count`
// is null until the counts poll lands; `sample` is null until the sample query
// (started once the counts land) resolves.
function HomeCardRow({ card, count, failed, sample, breakdown, onActionDone }: {
  card: HomeCard;
  count: number | null;
  failed: boolean;
  sample: QueryResult | null;
  breakdown: { label: string; href: string; count: number | null; hint?: string }[];
  onActionDone: () => void;
}) {
  const href = cardHref(card);
  const total = sample ? sample.total : count;
  return (
    <div className={"act-card home-card" + (card.lead ? " act-card-lead" : "")
      + (card.alert ? " home-card-alert" : "")}>
      <Link to={href} className="home-card-head act-card-clickable" title="Open these PRs in the PR Explorer">
        <div className={"act-card-n" + (total === null && !failed ? " home-count-loading" : "")}>
          {total ?? (failed ? "?" : "…")}
        </div>
        <div className="home-card-text">
          <div className="act-card-l">{card.title}</div>
          <div className="small muted home-card-blurb">{card.blurb}</div>
        </div>
      </Link>
      {breakdown.length > 0 && (
        <div className="home-breakdown small">
          {breakdown.filter((b) => b.count !== 0).map((b) => (
            <Link key={b.label} to={b.href} className="home-breakdown-item"
              title={b.hint
                ? `What would let the agent act alone: ${b.hint}`
                : `Open the ${b.label} PRs in the PR Explorer`}>
              <span className="mono">{b.count ?? "…"}</span> {b.label}
            </Link>
          ))}
        </div>
      )}
      <div className="home-card-side">
        {sample && sample.total > 0 && (
          <>
            <table className="home-sample-table">
              <tbody>
                {sample.items.map((r) => (
                  <SamplePR key={r.number} r={r} rowAction={card.rowAction} onActionDone={onActionDone}
                    reason={card.column === "handed" ? r.automation?.reason : undefined}
                    cameBack={card.cameBack} />
                ))}
              </tbody>
            </table>
            <Link to={href} className="home-show-all small">
              Show all {sample.total} in the Explorer →
            </Link>
          </>
        )}
        {total === 0 && <div className="muted small">None right now.</div>}
      </div>
    </div>
  );
}

const SECURITY_SEVERITY_CLS: Record<string, string> = {
  critical: "chip-red", high: "chip-red", medium: "chip-yellow",
};
const SECURITY_SEVERITY_RANK: Record<string, number> = {
  critical: 3, high: 2, medium: 1, low: 0,
};

// How many merged sample rows the Security card shows: one more than the PR
// cards' SAMPLE_LIMIT, so an open secret alert still surfaces when advisories
// fill their own slice.
const SECURITY_SAMPLE_LIMIT = SAMPLE_LIMIT + 1;

// One Security sample row, whichever store it came from: the link opens its
// detail panel in the Security views.
interface SecuritySample {
  key: string;
  severity: string;
  created: string;
  label: string;
  href: string;
}

// The Security card under "Your move": open critical/high advisories the
// find-fixed pass still marks not-fixed, plus every open secret-scanning
// alert. Each side is counted by the same query its link opens; the sample
// merges both most severe first, ties oldest first, so an open critical item
// leads it.
function HomeSecurityCard() {
  const [data, setData] = useState<{ advisories: AdvisoryQueryResult; alerts: AlertQueryResult } | null>(null);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    let cancelled = false;
    Promise.all([api.queryAdvisories(SECURITY_ADVISORY_QUERY), api.queryAlerts(SECURITY_ALERT_QUERY)])
      .then(([advisories, alerts]) => { if (!cancelled) { setData({ advisories, alerts }); setFailed(false); } })
      .catch(() => { if (!cancelled) setFailed(true); });
    return () => { cancelled = true; };
  }, []);
  const total = data ? data.advisories.total + data.alerts.total : null;
  const samples: SecuritySample[] = data
    ? [
      ...data.advisories.items.map((r) => ({
        key: r.ghsa_id,
        severity: r.severity,
        created: r.created_at ?? "",
        label: r.summary ?? r.ghsa_id,
        href: `${SECURITY_ADVISORIES_HREF}&advisory=${encodeURIComponent(r.ghsa_id)}`,
      })),
      ...data.alerts.items.map((r) => ({
        key: `${r.source}/${r.number}`,
        severity: r.severity,
        created: r.created_at ?? "",
        label: r.title ?? r.secret_type ?? `#${r.number}`,
        href: `${SECURITY_ALERTS_HREF}&alert_source=${r.source}&alert=${r.number}`,
      })),
    ]
      .sort((a, b) =>
        (SECURITY_SEVERITY_RANK[b.severity] ?? -1) - (SECURITY_SEVERITY_RANK[a.severity] ?? -1)
        || a.created.localeCompare(b.created))
      .slice(0, SECURITY_SAMPLE_LIMIT)
    : [];
  const breakdown = data
    ? [
      { label: "advisories not fixed", count: data.advisories.total, href: SECURITY_ADVISORIES_HREF },
      { label: "open secret alerts", count: data.alerts.total, href: SECURITY_ALERTS_HREF },
    ].filter((b) => b.count !== 0)
    : [];
  return (
    <div className="act-card home-card">
      <Link to={SECURITY_CARD.href} className="home-card-head act-card-clickable" title="Open the Security views">
        <div className={"act-card-n" + (total === null && !failed ? " home-count-loading" : "")}>
          {failed ? "?" : total ?? "…"}
        </div>
        <div className="home-card-text">
          <div className="act-card-l">{SECURITY_CARD.title}</div>
          <div className="small muted home-card-blurb">{SECURITY_CARD.blurb}</div>
        </div>
      </Link>
      {breakdown.length > 0 && (
        <div className="home-breakdown small">
          {breakdown.map((b) => (
            <Link key={b.label} to={b.href} className="home-breakdown-item"
              title={`Open the ${b.label} in the Security views`}>
              <span className="mono">{b.count}</span> {b.label}
            </Link>
          ))}
        </div>
      )}
      <div className="home-card-side">
        {failed && <div className="muted small">Failed to load security data.</div>}
        {samples.length > 0 && (
          <>
            <table className="home-sample-table">
              <tbody>
                {samples.map((s) => (
                  <tr key={s.key} className="home-sample-row">
                    <td className="home-sample-title" title={s.label}>
                      <Link to={s.href}>{s.label}</Link>
                    </td>
                    <td className="home-sample-pain small">
                      <span className={`chip ${SECURITY_SEVERITY_CLS[s.severity] ?? "chip-muted"} sm`}
                        title="Severity">{s.severity}</span>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
            {total !== null && total > samples.length && (
              <Link to={SECURITY_CARD.href} className="home-show-all small">
                Show all {total} in Security →
              </Link>
            )}
          </>
        )}
        {total === 0 && <div className="muted small">None right now.</div>}
      </div>
    </div>
  );
}

// How many rows the "Done on its own" feed shows on Home; the Activity log
// holds the full record.
const AUTO_FEED_LIMIT = 8;

// A compact relative age for a feed row ("3h", "2d"); empty when unparseable.
function agoLabel(iso: string | null): string {
  if (!iso) return "";
  const t = Date.parse(iso);
  if (Number.isNaN(t)) return "";
  const mins = Math.max(0, (Date.now() - t) / 60000);
  if (mins < 60) return `${Math.max(1, Math.round(mins))}m`;
  if (mins < 48 * 60) return `${Math.round(mins / 60)}h`;
  return `${Math.round(mins / (24 * 60))}d`;
}

// The undo a feed row offers: the matching reopen, live (not a dry-run) —
// the operator's click is the authorization.
function FeedUndoButton({ item, onDone }: { item: AutonomousItem; onDone: () => void }) {
  const [busy, setBusy] = useState(false);
  const run = async () => {
    setBusy(true);
    try {
      if (item.undo === "reopen-pr" && item.pr != null) await api.reopenPr(item.pr, false);
      else if (item.undo === "reopen-issue" && item.issue != null) await api.reopenIssue(item.issue, false);
      onDone();
    } finally {
      setBusy(false);
    }
  };
  return (
    <button className="link-btn" disabled={busy} onClick={run}
      title="Undo this action by reopening it upstream">
      {busy ? "undoing…" : "undo"}
    </button>
  );
}

// The "Done on its own" feed: the automation's latest landed upstream actions
// that no person approved — autopushed fixes and rebases, machine-approved
// resolves, its own re-review asks — with an undo where one exists. Backed by
// GET /api/activity/autonomous over the activity log's worker-initiated
// entries, so every autonomous upstream action lands here as it is logged.
function HomeAutoFeedCard() {
  const [items, setItems] = useState<AutonomousItem[] | null>(null);
  const [failed, setFailed] = useState(false);
  const [generation, setGeneration] = useState(0);
  useEffect(() => {
    let cancelled = false;
    api.autonomousFeed(AUTO_FEED_LIMIT)
      .then((r) => { if (!cancelled) { setItems(r.items); setFailed(false); } })
      .catch(() => { if (!cancelled) setFailed(true); });
    return () => { cancelled = true; };
  }, [generation]);
  return (
    <div className="act-card home-card">
      <div className="home-card-head">
        <div className={"act-card-n" + (items === null && !failed ? " home-count-loading" : "")}>
          {failed ? "?" : items?.length ?? "…"}
        </div>
        <div className="home-card-text">
          <div className="act-card-l">Done on its own</div>
          <div className="small muted home-card-blurb">
            The automation&apos;s latest upstream actions no person approved. Undo where an
            undo exists; the Activity log holds the full record.
          </div>
        </div>
      </div>
      <div className="home-card-side">
        {failed && <div className="muted small">Failed to load the feed.</div>}
        {items && items.length > 0 && (
          <>
            <table className="home-sample-table">
              <tbody>
                {items.map((it, i) => (
                  <tr key={`${it.at ?? ""}-${it.pr ?? ""}-${it.issue ?? ""}-${i}`} className="home-sample-row">
                    <td className="home-sample-pr">
                      {it.pr != null
                        ? <PRLink n={it.pr} className="mono" />
                        : it.issue != null ? <span className="mono">#{it.issue}</span> : null}
                    </td>
                    <td className="home-sample-title" title={it.detail ?? undefined}>
                      {it.verb}
                    </td>
                    <td className="home-sample-pain small muted">{agoLabel(it.at)}</td>
                    <td className="home-sample-run small">
                      {it.undo && (it.pr != null || it.issue != null) && (
                        <FeedUndoButton item={it} onDone={() => setGeneration((g) => g + 1)} />
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
            <Link to="/activity" className="home-show-all small">
              Full record in the Activity log →
            </Link>
          </>
        )}
        {items && items.length === 0 && (
          <div className="muted small">Nothing yet — autonomous actions appear here as they land.</div>
        )}
      </div>
    </div>
  );
}

// Feature requests the screener thinks worth considering, smallest first. A
// decision (implement or decline) takes the row off the shortlist.
function HomeFeatureCard() {
  const { issueUrl } = useRepoMeta();
  const { openIssue } = useIssueFlyout();
  const [data, setData] = useState<{ items: FeatureRequestItem[]; count: number } | null>(null);
  const [failed, setFailed] = useState(false);
  const [generation, setGeneration] = useState(0);
  useEffect(() => {
    let cancelled = false;
    api.featureRequests()
      .then((r) => { if (!cancelled) { setData(r); setFailed(false); } })
      .catch(() => { if (!cancelled) setFailed(true); });
    return () => { cancelled = true; };
  }, [generation]);
  return (
    <div className="act-card home-card">
      <div className="home-card-head">
        <div className={"act-card-n" + (data === null && !failed ? " home-count-loading" : "")}>
          {failed ? "?" : data?.count ?? "…"}
        </div>
        <div className="home-card-text">
          <div className="act-card-l">Feature requests worth considering</div>
          <div className="small muted home-card-blurb">
            Open requests the screener judged a fit, smallest first. Implement queues a fix
            attempt; declining records the call here. Nothing is posted upstream.
          </div>
        </div>
      </div>
      <div className="home-card-side">
        {failed && <div className="muted small">Failed to load the feature requests.</div>}
        {data?.items.map((it) => (
          <div key={it.issue} className="feature-row">
            <div className="feature-row-text">
              <div>
                <a href={issueUrl(it.issue)} target="_blank" rel="noreferrer"
                  title="Open in this panel (⌘-click for GitHub ↗)"
                  onClick={(e) => {
                    if (e.metaKey || e.ctrlKey || e.shiftKey) return;
                    e.preventDefault();
                    openIssue(it.issue);
                  }}>
                  #{it.issue} {it.title ?? "(no title)"}
                </a>
                {it.size && <span className="chip chip-muted sm feature-size">{it.size}</span>}
              </div>
              {it.why && <div className="small muted">{it.why}</div>}
              <FeatureDecisionButtons issue={it.issue} onDone={() => setGeneration((g) => g + 1)} />
            </div>
            {it.has_mockup && <FeatureMockup issue={it.issue} title={it.title ?? `#${it.issue}`} />}
          </div>
        ))}
        {data && data.items.length === 0 && (
          <div className="muted small">Nothing to consider right now.</div>
        )}
      </div>
    </div>
  );
}

// One sample issue row: number (opens the issue flyout; ⌘-click for GitHub),
// title, and pain rank.
function SampleIssue({ r }: { r: IssueRow }) {
  const { openIssue } = useIssueFlyout();
  const { issueUrl } = useRepoMeta();
  return (
    <tr className="home-sample-row">
      <td className="home-sample-pr">
        <a href={issueUrl(r.number)} target="_blank" rel="noreferrer" className="mono"
          title="Open in this panel (⌘-click for GitHub ↗)"
          onClick={(e) => {
            if (e.metaKey || e.ctrlKey || e.shiftKey) return;
            e.preventDefault();
            openIssue(r.number);
          }}>#{r.number}</a>
      </td>
      <td className="home-sample-title">
        {r.title ?? "(no title)"}
        {r.author_return && (
          <div className="small muted home-sample-reason"><AuthorReturnNote ret={r.author_return} /></div>
        )}
      </td>
      <td className="home-sample-pain mono small" title="Pain rank — higher = more community impact">
        {painLabel(r.pain)}
      </td>
    </tr>
  );
}

// An issue card's job button — the same run the Control tab's button makes,
// streamed here with its latest output line while it goes. The batch is the
// card's cap bounded by how many issues actually need the job.
function IssueCardAction({ action, total, onDone }: {
  action: HomeIssueAction;
  total: number;
  onDone: () => void;
}) {
  const { log, running, start } = useJobStream(action.kind, {}, () => onDone());
  const tail = log.length > 0 ? log[log.length - 1] : null;
  return (
    <div className="home-card-action">
      <button className="btn-secondary sm" disabled={running}
        title="Run this job now — same run as the Control tab's button, streamed here."
        onClick={() => start(`/api/jobs/run/${action.kind}?count=${Math.min(action.batch, total)}`)}>
        {running ? "Running…" : `▶ ${action.label}`}
      </button>
      {running && tail && <span className="muted small home-action-tail">{tail}</span>}
    </div>
  );
}

// One Home issue card: the headline count + title link into the Issues view
// filtered to the card's disposition, a small table of its highest-pain
// issues, and — when the card carries an action — the job button that moves
// them forward. Count and sample come from one issues query the card runs
// itself, re-fetched when its job finishes.
function HomeIssueCardRow({ card }: { card: HomeIssueCard }) {
  const [sample, setSample] = useState<{ items: IssueRow[]; total: number } | null>(null);
  const [failed, setFailed] = useState(false);
  const [generation, setGeneration] = useState(0);
  useEffect(() => {
    let cancelled = false;
    api.queryIssues({
      disposition: card.disposition, fix_status: card.fix, author_return: card.cameBack, state: "open",
      sort: "pain", direction: "desc", limit: SAMPLE_LIMIT,
    })
      .then((d) => { if (!cancelled) { setSample({ items: d.items, total: d.total }); setFailed(false); } })
      .catch(() => { if (!cancelled) setFailed(true); });
    return () => { cancelled = true; };
  }, [card.disposition, card.fix, card.cameBack, generation]);
  const href = issuesHref(card);
  const total = sample ? sample.total : null;
  return (
    <div className={"act-card home-card" + (card.lead ? " act-card-lead" : "")}>
      <Link to={href} className="home-card-head act-card-clickable" title="Open these issues in the Issues view">
        <div className={"act-card-n" + (total === null && !failed ? " home-count-loading" : "")}>
          {failed ? "?" : total ?? "…"}
        </div>
        <div className="home-card-text">
          <div className="act-card-l">{card.title}</div>
          <div className="small muted home-card-blurb">{card.blurb}</div>
        </div>
      </Link>
      <div className="home-card-side">
        {failed && <div className="muted small">Failed to load issues.</div>}
        {sample && sample.total > 0 && (
          <>
            <table className="home-sample-table">
              <tbody>
                {sample.items.map((r) => <SampleIssue key={r.number} r={r} />)}
              </tbody>
            </table>
            <Link to={href} className="home-show-all small">
              Show all {sample.total} in Issues →
            </Link>
          </>
        )}
        {total === 0 && <div className="muted small">None right now.</div>}
      </div>
      {card.action && total !== null && total > 0 && (
        <IssueCardAction action={card.action} total={total}
          onDone={() => setGeneration((g) => g + 1)} />
      )}
    </div>
  );
}

export default function Home() {
  // While every known worker lane is down (tripped or its machine offline),
  // the workers' column is not actually moving: retitle it and grey its cards.
  const stalled = useSystemHealth()?.workers_stalled ?? false;
  const [counts, setCounts] = useState<number[] | null>(null);
  const [samples, setSamples] = useState<QueryResult[] | null>(null);
  const [err, setErr] = useState<string | null>(null);
  // Bumped when a sample row's job finishes, so the PR counts + samples
  // refetch and a PR the job moved forward changes cards.
  const [generation, setGeneration] = useState(0);
  useEffect(() => {
    let cancelled = false;
    let timer: number | undefined;
    const load = () => {
      api.prCounts(HOME_COUNT_SPECS)
        .then((r) => {
          if (cancelled) return;
          if (r.counts) setCounts(r.counts);
          else timer = window.setTimeout(load, COUNTS_POLL_MS);
        })
        .catch((e: unknown) => {
          if (!cancelled) setErr(e instanceof Error ? e.message : String(e));
        });
    };
    load();
    return () => { cancelled = true; window.clearTimeout(timer); };
  }, [generation]);
  // Each card's inline sample. Fetched only once the counts poll has landed —
  // the snapshot is published by then, so these queries serve from memory.
  useEffect(() => {
    if (counts === null) return;
    let cancelled = false;
    Promise.all(HOME_CARDS.map((c) => api.queryPrs(c.spec, SAMPLE_QUERY)))
      .then((r) => { if (!cancelled) setSamples(r); })
      .catch((e: unknown) => {
        if (!cancelled) setErr(e instanceof Error ? e.message : String(e));
      });
    return () => { cancelled = true; };
  }, [counts]);
  const loading = counts === null && !err;
  // Counts and samples are index-aligned with the flat HOME_CARDS array, so
  // each column looks a card's data up by its position there.
  const renderCard = (card: HomeCard) => {
    const i = HOME_CARDS.indexOf(card);
    if (card.hideWhenEmpty && !(counts && counts[i] > 0)) return null;
    const breakdown = HOME_BREAKDOWN_ENTRIES
      .map((e, j) => ({ ...e, j }))
      .filter((e) => e.cardKey === card.key)
      .map((e) => ({
        label: e.entry.label,
        href: breakdownHref(card, e.entry),
        count: counts ? counts[HOME_CARDS.length + e.j] : null,
        hint: e.entry.hint,
      }));
    return (
      <HomeCardRow key={card.key} card={card} count={counts ? counts[i] : null} failed={err !== null}
        sample={samples ? samples[i] : null} breakdown={breakdown}
        onActionDone={() => setGeneration((g) => g + 1)} />
    );
  };
  const sections: Record<HomeSection, ReactNode> = {
    issues: (
      <section key="issues" className="home-col">
        <div className="home-col-head muted">Triage picks to action</div>
        {HOME_ISSUE_CARDS.map((c) => <HomeIssueCardRow key={c.key} card={c} />)}
        <HomeFeatureCard />
      </section>
    ),
    act: (
      <section key="act" className="home-col">
        <div className="home-col-head muted">Your move — one click each</div>
        {HOME_CARDS.filter((c) => c.column === "act").map(renderCard)}
        <HomeSecurityCard />
      </section>
    ),
    auto: (
      <section key="auto" className={"home-col" + (stalled ? " home-col-stalled" : "")}>
        <div className="home-col-head muted">
          {stalled ? "Stalled — the workers are down" : "In motion — the workers clear these"}
        </div>
        {HOME_CARDS.filter((c) => c.column === "auto").map(renderCard)}
        <HomeAutoFeedCard />
      </section>
    ),
    handed: (
      <section key="handed" className="home-col">
        <div className="home-col-head muted">Handed back — needs a person</div>
        {HOME_CARDS.filter((c) => c.column === "handed").map(renderCard)}
      </section>
    ),
  };
  return (
    <div className="home">
      <div className="home-head">
        <h2>Home</h2>
        <div className="muted small">
          Issues the triage picked to act on, then every open PR by whose move it is: yours, the
          workers&apos;, or a person&apos;s after the automation handed it back. Each card samples its highest-pain members and opens the matching view.
        </div>
      </div>
      <HomeProgressRow />
      {err && <div className="error">Failed to load PRs: {err}</div>}
      {loading && <SkeletonRows label="Loading PR data…" />}
      <div className="home-columns">
        {HOME_GROUPS.map((g) => (
          <div key={g.key} className={`home-group home-group-${g.key}`}
            style={{ "--home-group-cols": g.sections.length } as CSSProperties}>
            <h3 className="home-group-head">{g.label}</h3>
            <div className="home-group-cols">{g.sections.map((key) => sections[key])}</div>
          </div>
        ))}
      </div>
    </div>
  );
}
