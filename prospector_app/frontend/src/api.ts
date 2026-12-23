// Typed client for the app backend.

import { markReachable, isProxyDown } from "./health";
import { HttpError } from "./httpError";
import { withReadSlot } from "./readSlots";

export type Safety = "GREEN" | "YELLOW" | "RED" | null;
export type SafetyRollup = { green: number; yellow: number; red: number; unknown?: number };

export type Disposition =
  | "merge" | "request-changes" | "close-dup" | "close-fixed" | "close-wontfix" | "close-stale"
  | "close-oversized" | "needs-human";

export type SafetyFilter = "GREEN" | "YELLOW" | "RED" | "not-run";
export type DriftFilter = "applicable" | "already-fixed" | "conflicts";
export type CiFilter = "passing" | "failing" | "unknown";
export type ResponsesFilter = "any" | "reopened" | "new_commits" | "replied" | "resubmitted";

/** One named check's pass/fail/never-ran bucket, matched against a PR's checks
 *  rollup by stable key (CheckItem.key) rather than its display name — see
 *  CheckClause below. */
export type CheckStatus = "pass" | "fail" | "never_ran";

/** The human merge gate (gates.merge_eligibility); `blockers` lists every reason it refuses. */
export interface MergeGate {
  ok: boolean;
  reason: string;
  blockers: string[];
  overridable?: boolean;
  override_kind?: "security" | "unreviewed" | "verify" | null;
}

/** Filter PRs on one named CI/vetting check (e.g. "security", "verify"):
 *  match if its rolled-up status falls in `status` (an array ORs; a bare
 *  value is shorthand for a one-element array). Multiple clauses in
 *  FilterSpec.checks AND together, so "no merge conflicts passed AND security
 *  passed AND verify never ran" is three clauses. */
export interface CheckClause {
  key: string;
  status: CheckStatus | CheckStatus[];
}

export type NumCmp = { op: "<" | "<=" | "==" | ">=" | ">"; value: number };

/** Filter PRs by change size. `metric` picks added / removed / both (add+del);
 *  `scope` "effective" counts only human-written lines (source+test, generated
 *  artifacts stripped), "all" counts the raw diffstat; `op` is the comparison.
 *  value undefined = the control is shown but not yet filtering. */
export interface LocFilter {
  metric: "additions" | "deletions" | "both";
  scope: "effective" | "all";
  op: "<" | ">";
  value?: number;
}

/** Filter PRs by how many files they touch. `op` is the comparison;
 *  value undefined = the control is shown but not yet filtering. */
export interface FilesFilter {
  op: "<" | ">";
  value?: number;
}

/** Who wrote a PR (service.author_kind): this deployment's App, a maintainer, or anyone else. */
export type AuthorKind = "prospector" | "maintainer" | "community";

export interface FilterSpec {
  q?: string;
  author?: string;
  cluster?: number;
  cluster_none?: boolean;
  safety?: SafetyFilter | SafetyFilter[];
  drift?: DriftFilter | DriftFilter[];
  disposition?: Disposition | Disposition[];
  ci?: CiFilter | CiFilter[];
  checks?: CheckClause[];   // per-check passed/failed/never-ran, one clause per check key
  threat?: ThreatState | ThreatState[];
  conflicts?: boolean;
  has_tests?: boolean;
  draft?: boolean;
  stacked?: boolean;
  state?: "closed" | "all";       // PR Explorer defaults to open PRs only; widen to include closed/merged
  trusted_author?: boolean;
  author_kind?: AuthorKind | AuthorKind[];
  clean?: boolean;
  greptile?: NumCmp;
  greptile_stale?: boolean;
  greptile_severity?: "defects" | "nits" | "clean";
  // {reviewer id: bar status} over the row's reviewer digests
  reviewer_status?: Record<string, BarStatus | BarStatus[]>;
  age_days?: NumCmp;
  max_files?: number;
  max_total_lines?: number;
  risk_tier?: number | number[];  // path-based blast-radius tier (0 = core … 3 = leaf)
  merge_ok?: boolean;        // the row's merge gate (gates.merge_eligibility) passes
  has_summary?: boolean;     // an agent summary exists for the PR
  has_issues?: boolean;      // the PR has linked issues
  responses?: ResponsesFilter | ResponsesFilter[];
  // an author answered us: came back after we closed their work, or answered
  // the blocking feedback on their PR; true for any
  author_return?: true | AuthorAnswerFilter | AuthorAnswerFilter[];
  loc?: LocFilter;
  files?: FilesFilter;       // how many files a PR touches, greater-/less-than
  pain?: NumCmp;
  author_rate?: NumCmp;          // filter by author's historical merge-rate (0–1 decimal)
  artifact_dominated?: boolean;  // diff is mostly generated noise (snapshots/locales/lockfiles)
  paths?: string;            // substring over a PR's changed file paths
  numbers?: number[];        // restrict to a PR-number set (Deep Search overlay, or the PR-column filter)
  // Where the PR stands with the automation (the row's `automation`, derived
  // on read by the backend): the Home columns read these.
  automation_column?: AutomationColumn | AutomationColumn[];
  automation_bucket?: string | string[];
  automation_owner?: AutomationOwner | AutomationOwner[];
}

/** The Home column a PR's standing with the automation places it in: a click
 *  of yours moves it, a worker moves it, or the automation handed it back. */
export type AutomationColumn = "act" | "auto" | "handed";
/** Whose move a PR is: the operator, the automation itself, or the author. */
export type AutomationOwner = "you" | "worker" | "author";
/** The status a PR leads with: a worker moves it, someone else's move, green
 *  and ready to merge, one quick click of yours, or stuck until you decide. */
export type AutomationState = "moving" | "waiting" | "ready" | "needs-you" | "stalled";
/** One stage on a PR's way to ready-to-merge (pr_status.STAGES). */
export interface PRStage {
  key: string;
  label: string;
  status: "done" | "current" | "failed" | "todo";
  detail: string;
}
/** One lane outcome on a PR (pipeline/outcomes.py), with when it ended. */
export interface PRTried {
  lane: string;
  stage: string;
  fault: "machine" | "subject" | "judged" | null;
  by: string | null;
  words: string;
  at: string;
}
/** A PR page's status block (GET /api/prs/{n}/status). */
export interface PRStatus {
  // Null for a PR that is not open.
  standing: AutomationStanding | null;
  stages: PRStage[];
  tried: PRTried[];
  issue: number | null;
  seed: string | null;
}
/** Where a moving PR stands in its lane's queue (GET /api/prs/{n}/status/next). */
export interface NextStep {
  lane: "security" | "verify" | "design" | "fix";
  position: number;
  of: number;
  eta_hours: number | null;
}
/** One PR's standing with the automation, as the backend derives it. */
export interface AutomationStanding {
  column: AutomationColumn;
  bucket: string;
  owner: AutomationOwner;
  state: AutomationState;
  reason: string;
  // The check whose blocking feedback the author answered (bucket "answered").
  answer?: "design" | "review" | "ci";
}

/** One PR's or issue's verdict from Deep Search — a match and a short why. */
interface DeepMatch { number: number; reason: string }
export interface DeepProgress { done: number; total: number }
export type DeepKind = "prs" | "issues";
export interface DeepResult {
  matches: DeepMatch[];
  total: number;       // candidates actually judged (after the cap)
  capped: boolean;     // the candidate set hit MAX_CANDIDATES and was trimmed
  judged: number;      // freshly agent-judged this run
  from_cache: number;  // reused from a prior run
}

/** Who marked a PR's response signal seen, and when. Shared across operators. */
export interface PRResponseAck {
  at: string;
  by: string;
}

/** One worker lane's health on a machine, from the shared worker_health registry. */
export interface MachineLaneHealth {
  tripped: boolean;
  consecutive_failures: number;
  last_success_at: string | null;
}
/** One lane's heartbeat on a machine (verify, fix, or issue-fix worker). */
export interface MachineBeat {
  last_beat: string | null;
  online: boolean;
  current_pr: number | null;
  current_issue: number | null;
  current_issues: number[];
  current_reviews: number[];
  autohunt: boolean;
}
/** One worker machine the shared store knows. */
export interface MachineRow {
  host: string;
  lanes: Record<string, MachineLaneHealth>;
  beats: Record<string, MachineBeat>;
  online: boolean;
  base_pinned: boolean;
  /** The AI account the machine's Claude CLI is signed in to, when it has reported one. */
  ai_account: { key: string; label: string } | null;
}
export interface MachinesRoster {
  machines: MachineRow[];
  local: string;
}

/** The kinds of work Recent activity counts per machine. */
export type ActivityLane = "security" | "verify" | "autofix" | "issue_fix";
/** One outcome within a lane: how many runs ended this way, and the PRs (or,
 *  for issue fixes, issues) behind them. */
export interface ActivityOutcome { label: string; count: number; numbers: number[] }
export interface LaneActivity { count: number; numbers: number[]; outcomes: ActivityOutcome[] }
/** What one machine did in the past day, with its status. `unattributed`
 *  gathers ledger rows written before machines were recorded on them. */
export interface MachineActivity {
  host: string;
  local: boolean;
  online: boolean;
  offline_since: string | null;
  /** Silent long enough to read as down rather than restarting. */
  stalled: boolean;
  has_worker: boolean;
  tripped: string[];
  current: { pr: number | null; issue: number | null };
  lanes: Partial<Record<ActivityLane, LaneActivity>>;
  background: { label: string; count: number }[];
  /** Jobs a person started, one entry per kind: how many stand at each status,
   *  and by this app's job id the latest and the earliest still running. */
  jobs: ActivityJobs[];
  cost_usd: number;
}
export interface ActivityJobs {
  label: string;
  kind: string;
  counts: Partial<Record<JobStatus, number>>;
  job_id: number | null;
  running_id: number | null;
}
export interface ActivityView { local: string; window_hours: number; machines: MachineActivity[] }

export type OverviewCellState = "on" | "off" | "paused" | "tripped" | "ai-paused" | "stood-down" | "offline";
export interface OverviewCell { host: string; state: OverviewCellState }
export interface OverviewNowItem { host: string | null; pr: number | null; issue: number | null; title: string | null; step: string | null; started_at: string | null }
export interface OverviewQueueItem { pr: number | null; issue: number | null; title: string | null; status: string; source: string | null; queued_at: string | null; priority: number | null }
export interface OverviewPick { pr: number; title: string | null; action: string | null }
export interface OverviewLane {
  lane: string; label: string; cells: OverviewCell[]; now: OverviewNowItem[]; queue: OverviewQueueItem[]; picks: OverviewPick[];
  parked: number; pool: number | null; ended_24h: number; faults_24h: number;
}
export interface OverviewLoop { loop: string; label: string; hint: string | null; host: string; last_at: string | null; next_at: string | null }
export interface OverviewMachine { host: string; local: boolean; state: "working" | "idle" | "off" | "offline"; last_beat: string | null; lanes_on: number; stood_down: boolean; stood_down_note: string | null }
export interface OverviewNeed {
  key: string; kind: "trip" | "offline" | "pins" | "failed-runs" | "parked"; title: string; at: string | null;
  host: string | null; lane: string | null; detail: string | null; count: number;
  groups: { lane: "security" | "verify"; reason: string; prs: number[] }[];
}
export interface OverviewTimelineItem { when: "past" | "now" | "upcoming"; at: string; lane: string; host: string | null; pr: number | null; issue: number | null; text: string; hint: string | null; bad: boolean }
export interface ControlOverview {
  local: string; machines: OverviewMachine[]; lanes: OverviewLane[]; loops: OverviewLoop[];
  needs: OverviewNeed[]; timeline: OverviewTimelineItem[]; ai_paused: { reason: string; retry_at: string | null } | null;
}

/** One usage window of an AI account: the share used (0–1) and when it resets. */
export interface CapacityWindow {
  utilization: number;
  resets_at: string;
}
/** The newest observation of an AI account's usage windows, from any machine on it. */
export interface CapacityReading {
  five_hour: CapacityWindow | null;
  seven_day: CapacityWindow | null;
  status: string;
  at: string;
  by: string;
}
/** An AI account's capacity policy. The caps are 0–1 fractions of the 5-hour
 *  window; `day_start`/`day_end` are "HH:MM" read in `timezone`. */
export interface CapacityPolicy {
  timezone: string;
  day_start: string;
  day_end: string;
  day_cap: number;
  night_cap: number;
  weekly_pacing: boolean;
  daily_budget_usd: number | null;
}
/** Whether unattended agent work may start on an account now, and when it is looked at again. */
export interface CapacityDecision {
  allowed: boolean;
  reason: string;
  retry_at: string | null;
}
/** One AI account as `/api/capacity` serves it. `cap_now`, `next_boundary` and
 *  `pacing_line` are null on an API-key account. */
export interface CapacityAccount {
  key: string;
  label: string;
  billing: "subscription" | "api";
  machines: string[];
  this_machine: boolean;
  policy: CapacityPolicy;
  policy_saved: boolean;
  reading: CapacityReading | null;
  reading_age_seconds: number | null;
  cap_now: number | null;
  next_boundary: string | null;
  pacing_line: number | null;
  weekly_resets_at: string | null;
  decision: CapacityDecision;
  cost_today_by_lane: Record<string, number>;
}
/** Every known AI account, this machine's first, and this machine's account key. */
export interface CapacityState {
  accounts: CapacityAccount[];
  this_account: string | null;
}

/** How the community responded to our triage since we acted (replied / reopened /
 *  pushed a fix). Null when there's no detected response. */
export interface PRResponses {
  reopened: boolean;
  new_commits: boolean;
  replied: boolean;
  resubmitted: boolean;
  resubmitted_pr: number | null;
  last_response_at: string | null;
  snippet: string | null;
  by: string | null;
  ack: PRResponseAck | null;
}

export interface QueryResult {
  items: PRRow[];
  total: number;
  offset: number;
  limit: number;
  match_ids: number[];
}

export interface BulkResult {
  pr: number;
  action: string;
  status: string;
  detail: string;
  job_id?: number;
}

export type ClusterState =
  | "needs-analysis" | "awaiting-authors" | "needs-first-party-work"
  | "blocked-on-decision" | "security-pending" | "ready" | "done";

export interface PainBreakdown {
  issue_pain: number;
  linked_issues: number;
  pr_comments: number;
  pr_reactions: number;
}

export interface ClusterSummary {
  cluster_id: number;
  root_problem: string;
  pr_count: number;
  state: ClusterState;
  blockers: string[];
  outcome: string | null;
  dispositions: Record<string, number>;
  security: SafetyRollup;
  security_prs?: { pr: number; verdict: string; fresh?: boolean | null; title: string | null; gating?: boolean; findings: { severity: string; title: string }[] }[];
  analyzed_at: string | null;
  notes?: string | null;
  pain_score?: number | null;
  pain_breakdown?: PainBreakdown | null;
}

interface ProposedAction {
  action: Disposition | null;
  canonical?: number | null;
  upstream_pr?: number | null;
  upstream_commit?: string | null;
  upstream_date?: string | null;
  asks?: string[] | null;
  rationale?: string | null;
  fresh?: boolean;
}

export type ReviewerKind = "review" | "scanner";
export type BarStatus = "pass" | "fail" | "stale" | "pending" | "na";

/** One automated reviewer or security scanner the backend knows, from GET
 *  /api/capabilities — `active` means it gates this repository. Drives the
 *  Review/Scans columns, their filters, the PR page's per-reviewer blocks and
 *  the re-trigger controls. */
export interface ReviewerCap {
  id: string;
  label: string;
  kind: ReviewerKind;
  active: boolean;
  retrigger: boolean;
  score_max: number | null;
  threshold: number | null;
  bar_label: string;
}

/** A reviewer's compact verdict on one PR row (service.pr_row `reviews[id]`). */
export interface ReviewDigest {
  id: string;
  label: string;
  kind: ReviewerKind;
  status: BarStatus;
  reason: string | null;
  score: number | null;
  score_max: number | null;
  reviewed_sha: string | null;
  stale: boolean | null;
  open: Record<string, number>;
  observed_at: string | null;
  checks: { name: string | null; conclusion: string | null; status: string | null; title: string | null }[];
  extra: Record<string, unknown>;
  advisory: boolean;        // a bar shown without gating (the design review unless it gates)
  summary_line: string;
}

export interface ReviewFinding {
  path: string | null;
  line: number | null;
  severity: string | null;
  title: string | null;
  body: string;
  resolved: boolean;
  outdated: boolean;
  commit: string | null;
  url: string | null;
  /** The design review's refuting verifier on a blocking or major finding. */
  verification?: { verdict: "confirmed" | "refuted" | "unsure" | "unverified"; reason: string };
  /** The severity the design reviewer gave a finding its verifier was unsure of. */
  claimed_severity?: string;
}

/** A reviewer's stored entry on one PR (the `reviews` section). */
export interface ReviewEntry {
  kind: ReviewerKind;
  reviewed_sha: string | null;
  observed_at: string | null;
  score: number | null;
  findings: ReviewFinding[];
  summary: string | null;
  checks: ReviewDigest["checks"];
  extra: Record<string, unknown>;
  override?: StageApproval | null;
}

export type ReviewsDetail = Record<string, { entry: ReviewEntry | null; digest: ReviewDigest }>;

interface SignalSummary {
  greptile: number | null;
  greptile_stale: boolean | null;
  greptile_severity: "defects" | "nits" | "clean" | null;
  ci: string | null;
  conflicts: boolean | null;
  additions: number | null;
  deletions: number | null;
  changed_files: number | null;
}

// `state`/`state_reason` ride only the PR detail, from the issue store.
export interface IssueLink {
  issue: number;
  pain: number | null;
  how: string;
  state?: "open" | "closed";
  state_reason?: string | null;
}

// The threat scan's word on a PR: a verdict at any head, `clear` only for a
// clear scan of the current head, `unscanned` when the head has none.
export type ThreatState = "malicious" | "suspicious" | "clear" | "unscanned";

export interface PRRow {
  number: number;
  title: string | null;
  author: string | null;
  threat?: ThreatState;
  head_sha?: string;
  url?: string;
  created_at?: string;
  updated_at?: string;
  draft?: boolean;
  // base is another PR's branch, not the default branch; stacked_on is the
  // open PR heading that branch, when one does
  stacked?: boolean;
  stacked_on?: number | null;
  base_ref?: string | null;
  clusters: number[];
  disposition: Disposition | null;
  // deferred out of triage (dependency bump handled upstream) — see suggest.py
  out_of_scope?: boolean;
  safety: Safety;
  safety_fresh?: boolean;
  safety_findings: number;
  drift_state: string | null;
  github_state?: string | null;
  clean?: boolean;
  clean_reasons?: string[];
  stale_sections?: string[];
  live_head_sha?: string | null;
  issues?: IssueLink[];
  trusted_author?: boolean;
  author_kind?: AuthorKind;
  proposed_action?: ProposedAction;
  suggestion?: Suggestion;
  signals?: SignalSummary | null;
  // every reviewer with an entry on this PR or active on the repository, by id
  reviews?: Record<string, ReviewDigest> | null;
  summary?: { one_liner?: string | null; primary_change?: string | null } | null;
  size_split?: SizeSplit | null;
  loc_breakdown?: LocBreakdown | null;
  human_merge?: HumanMerge | null;
  safety_titles?: { severity: string; title: string; location: string }[];
  author_stats?: AuthorStats | null;
  checks?: ChecksRollup;
  merge_gate?: MergeGate;
  age_days?: number | null;
  responses?: PRResponses | null;
  author_return?: OpenAuthorReturn | null;
  backing?: PRBacking | null;
  pain_score?: number | null;
  automation?: AutomationStanding | null;
  pain_breakdown?: PainBreakdown | null;
  // path-based blast-radius tier (0 = core/supply chain … 3 = leaf);
  // null until the diff is cached ("unknown", rendered as absence)
  risk_tier?: number | null;
}

interface SizeBucket { additions: number; deletions: number; files: number }
interface SizeSplit { test: SizeBucket; non_test: SizeBucket; removes_tests: boolean }

/** Effective-LOC breakdown of a diff: `effective` = source+test lines (what a
 *  human wrote), `raw` = all lines, `artifact` = raw − effective (generated /
 *  vendored / lockfile / locale / migration noise). `by_category` holds the
 *  per-category buckets that are non-empty; `dominant_artifact` is the biggest
 *  artifact category, for a one-glance "why it's huge". */
export interface LocBreakdown {
  effective: number;
  raw: number;
  artifact: number;
  dominant_artifact: string | null;
  by_category: Record<string, SizeBucket>;
}
export interface HumanMerge { required: boolean; paths: string[]; owners: string[] }
// The executor's refusal payload when a write would quote facts the author has
// moved past — mirrors executor._stale_gate.
export interface StaleBlock {
  was?: string | null;
  now?: string | null;
  sections: { section: string; checked_at?: string | null }[];
}

export interface Divergence { kind: string; was?: string; now?: string; message: string }
export interface FreshnessItem { number: number; reachable: boolean; diverged: Divergence[]; state?: string; head?: string }

// Mirrors backend models.CloseAction — the POST /api/execute/pr/{n} body.
export interface CloseActionBody {
  pr?: number;
  action: string;
  // The body the backend accepts; this frontend resolves any override into
  // `action` before sending, so it never populates `override_action` itself.
  override_action?: string | null;
  canonical?: number;
  upstream_pr?: number | null;
  upstream_commit?: string | null;
  upstream_date?: string | null;
  merge_prs?: number[] | null;
  dup_reason?: string | null;
  comment?: string;
  reason?: string;
  tags?: string[];
  // Post over a "head moved since we analyzed this" refusal, after the operator
  // confirms the drift the app showed them.
  override_stale?: boolean;
}

// Mirrors backend models.SuggestAccept (CloseAccept | ReviewAccept | MergeAccept),
// discriminated on `kind`. Keep field names in sync with prospector_app/backend/models.py.
interface SuggestAccept {
  kind: "close" | "review" | "merge";
  action?: string;
  canonical?: number;
  upstream_pr?: number | null;
  upstream_commit?: string | null;
  upstream_date?: string | null;
  event?: string;
  body?: string;
  method?: string;
  tags?: string[];
  merge_prs?: number[] | null;
}
export interface Suggestion {
  action: string;
  label: string;
  tone: "green" | "yellow" | "red" | "muted";
  rationale: string;
  comment?: string;
  bot_comment?: string | null;  // verbatim text the configured bot will post (null for merge/no-op)
  reversible?: boolean;         // false only for merge (permanent)
  needs_verify?: string | null; // reason to eyeball this before firing, or null
  blocker?: "security" | null;  // when action==="BLOCKED": security is what re-running would clear
  accept: SuggestAccept | null;
}

/** Changed-line coverage the design lane measured (`pipeline/coverage.py`),
 *  carried as the design review's `extra.coverage`. */
export interface CoverageRecord {
  status: "measured" | "untested" | "skipped" | "error" | "fault";
  reason: string | null;
  base_sha: string;
  tests: string[];
  runs: { files: number; failed_files: number; passed: number; failed: number; skipped: number } | null;
  executable: number;
  hit: number;
  files: { path: string; measured: boolean; executable: number; hit: number; uncovered: [number, number][] }[];
  duration_s: number;
}

// `stale`: the row describes `against`, an older commit than the PR's head.
// An operator's approval of a stage past what holds it (pipeline/approvals.py).
export interface StageApproval { reason: string; by: string | null; at: string }
export interface CheckItem {
  key: string; name: string; status: "pass" | "warn" | "fail" | "na"; detail: string; at?: string | null;
  advisory?: boolean; stale?: boolean; pending?: boolean; against?: string | null;
  // the stage's approval, or the head an operator may approve it at
  approval?: StageApproval | null; approve_head?: string | null;
}
export interface ChecksRollup { checks: CheckItem[]; passed: number; total: number }

export interface AuthorStats {
  handle: string;
  url: string;
  merge_rate?: number;
  merge_rate_shrunk?: number;
  total?: number;
  open?: number;
  merged?: number;
  closed_unmerged?: number;
  comments?: number;
  issues_filed?: number;
  issues_resolved?: number;
}

export interface SafetyFinding {
  severity: string;
  lens: string;
  category: string;
  title: string;
  detail: string;
  location: string;
}

interface SafetyVerdict {
  pr: number;
  head_sha: string;
  reviewed_at: string;
  verdict: Safety;
  findings: SafetyFinding[];
  signals?: Record<string, unknown>;
  cluster?: number;
  override?: unknown;
}

export interface ClusterDetail {
  cluster_id: number;
  root_problem: string;
  outcome: string | null;
  state: ClusterState;
  blockers: string[];
  narrative_stale: string[];
  rationale: string | null;
  rationale_summary: string | null;
  notes: string | null;
  analyzed_at: string | null;
  prs: PRRow[];
  buckets: Record<string, PRRow[]>;
}

interface SafetySummary {
  verdict: Safety | null;
  level: "safe" | "caution" | "risk" | "unknown";
  headline: string;
  detail: string;
}

// --- VERIFY (dynamic verification) — mirrors backend verify_view.py ---

/** Signal 1: the blind adequacy verdict, committed to the store BEFORE any
 *  sandbox run — so it cannot be rationalized backward from a green result. */
interface VerifyBlind {
  has_test?: boolean;
  faithful?: boolean | null;
  confidence?: string | null;
  claimed_symptom?: string | null;
  expected_red_signature?: string | null;
  expected_repro_signature?: string | null;
  requires_live_agent?: boolean;
  from_linked_issue?: boolean;
  test_cmd?: string | null;
  repro_command?: string | null;
  reasoning?: string | null;
}

/** Signal 2: host-observed exit codes (trusted facts) plus the captured output
 *  tails — the PR's own test output: untrusted, attacker-influenced text. */
interface VerifyRedGreen {
  apply_exit?: number | null;
  red_exit?: number | null;
  green_exit?: number | null;
  red_output_tail?: string | null;
  green_output_tail?: string | null;
  // the confirm re-run (rules out a flaky red→green); null when the first run
  // was not clean, so no confirm ran
  red_exit_confirm?: number | null;
  green_exit_confirm?: number | null;
}

/** Signals 3/5: the judge's reason-match rating over untrusted output.
 *  `applicable` is set on repro_reason_match only (false = no repro ran). */
export interface VerifyReasonMatch {
  matches?: boolean | null;
  confidence?: string | null;
  reasoning?: string | null;
  applicable?: boolean;
}

/** Signal 4: the agent-authored independent repro — corroborating evidence,
 *  never a gate. `output_tail` is untrusted test output. */
interface VerifyRepro {
  ran?: boolean;
  exit_code?: number | null;
  from_linked_issue?: boolean;
  output_tail?: string | null;
}

/** The agent-authored test lane (no-test PRs) — corroborating evidence only,
 *  never an auto-merge signal. Exit codes are host-observed sentinels. */
interface VerifyAuthoredTest {
  attempted?: boolean;
  can_author?: boolean;
  files?: { path: string; contents: string }[];
  test_cmd?: string | null;
  expected_red_signature?: string | null;
  confidence?: string;
  reasoning?: string;
  skipped_reason?: string | null;
  red_exit?: number | null;
  green_exit?: number | null;
  red_exit_confirm?: number | null;
  green_exit_confirm?: number | null;
  red_output_tail?: string;
  green_output_tail?: string;
}

export interface VerifySignals {
  blind_adequacy?: VerifyBlind;
  red_green?: VerifyRedGreen;
  red_reason_match?: VerifyReasonMatch;
  independent_repro?: VerifyRepro;
  repro_reason_match?: VerifyReasonMatch;
  authored_test?: VerifyAuthoredTest;
  lanes?: Record<string, {
    cmd?: string;
    exit?: number;
    ok?: boolean;
    duration_s?: number;
    error_excerpt?: string;
    skipped?: string;
  }>;
  e2e?: {
    ran?: boolean;
    skipped_reason?: string;
    baseline_tests?: number;
    failing_first?: string[];
    regressions?: string[];
    regression_count?: number;
    edited?: string[];
    problem?: string | null;
  };
}

interface VerifyFinding {
  title: string;
  detail: string;
  confidence: string | null;
  signal: string | null;
}

export type VerifyLevel = "verified" | "attention" | "blocked" | "info" | "pending";

/** One check in the run's plain-English storyline, derived server-side from
 *  the same trusted inputs the gate reads — explanation only, never policy. */
export interface VerifyStep {
  key: string;
  label: string;
  result: "pass" | "fail" | "warn" | "skip" | "info";
  note: string;
  reasoning: string | null;
}

/** A PR's VERIFY record rendered for the detail view. `outcome` is verbatim
 *  from the store (gates.py is the one policy — the UI never recomputes or
 *  softens it); null = blind verdict committed, no conclusion yet. `cause`
 *  names the specific check that broke; `story` is the run's checks in order. */
export interface VerifyDetail {
  outcome: string | null;
  tier: number | null;
  checked_at: string | null;
  against_base_sha: string | null;
  against_head_sha: string | null;
  stale_reason: string | null;
  signals_incomplete: string | null;
  level: VerifyLevel;
  // the four-state operator label ("Verified" / "Not verified" / "Needs your
  // call" / "Couldn't run") — the glanceable lead; `outcome` is the raw detail
  state: string;
  headline: string;
  detail: string;
  // whose fault a non-green outcome is: "pr" (the PR), "system" (the harness —
  // not the PR's fault), "judgment" (a human must decide), or null (no fault)
  fault: VerifyFault;
  cause: string | null;
  story: VerifyStep[];
  signals: VerifySignals;
  findings: VerifyFinding[];
}

export type VerifyFault = "pr" | "system" | "judgment" | null;

/** A PR's sandbox-verification queue state (the verify_request section):
 *  queued from any app, run by the verification worker on the sandbox
 *  machine, parked as waiting-for-base while the runner has no usable pinned
 *  base (retried, bounded), finished as done / error / cancelled. */
export interface VerifyRequest {
  status: "queued" | "running" | "waiting-for-base" | "done" | "error" | "cancelled";
  source?: "operator" | "auto" | "auto-resweep" | null;
  step?: string | null;
  queued_at?: string | null;
  started_at?: string | null;
  finished_at?: string | null;
  error_kind?: string | null;
  error?: string | null;
  log_tail?: string | null;
  checked_at?: string | null;
  fault?: VerifyFault;
}

/** Verification-runner liveness, from the verify_worker heartbeat registry.
 *  `configured` = this backend runs the worker; `online` = some machine's
 *  worker beat recently (the queue is shared, the runner may be elsewhere). */
export interface VerifyRunner {
  configured: boolean;
  online: boolean;
  host?: string | null;
  current_pr?: number | null;
  last_beat?: string | null;
  hosts: RunnerHost[];
}

/** One machine's worker heartbeat, from either lane's registry. */
export interface RunnerHost {
  host?: string | null;
  online: boolean;
  last_beat?: string | null;
  current_pr?: number | null;
  autohunt: boolean;
}

/** An autofix action the push bot may run on a contributor's PR head branch.
 *  `update` merges the base branch in, `rebase` replays the PR onto current
 *  base behind a pinned lease, `fix` has an agent author a change. */
export type FixAction = "update" | "rebase" | "fix" | "describe";

/** Every action a request can carry: the four queueable actions plus
 *  `resolve`, which the worker records when it escalates a conflicted rebase
 *  to an agent-authored merge resolution. */
export type FixRequestAction = FixAction | "resolve";

/** The autofix queue state for one PR: queued in any app, run by the fix
 *  worker on the machine holding the push key, parked as awaiting-review with
 *  the authored diff, approved by a human, then pushed. `refused` means a gate
 *  or the compile preflight blocked it and nothing reached upstream. */
export interface FixRequest {
  status: "queued" | "running" | "awaiting-review" | "approved" | "pushing"
        | "pushed" | "refused" | "failed" | "cancelled";
  action: FixRequestAction;
  source?: "operator" | "auto" | "objection" | null;
  step?: string | null;
  queued_at?: string | null;
  started_at?: string | null;
  finished_at?: string | null;
  error?: string | null;
  refused_reason?: string | null;
  result?: FixResult | null;
  host?: string | null;
  base_sha?: string | null;
  /** The operator's own instruction for an agent-authored fix, and what
   *  authorizes one where the profile names no fixable gates. */
  guidance?: string | null;
  checked_at?: string | null;
  against_head_sha?: string | null;
}

/** One sandbox run the authoring agent made (action `fix`): the lane it chose,
 *  the files it named, and how the run ended. `exit` is the sandbox's sentinel
 *  exit when the command ran and null when it did not; `error_kind` names why
 *  it did not — `infrastructure`, `refused`, or the preflight's own kind. */
export interface SandboxCheck {
  kind: string;
  files: string[];
  cmd?: string | null;
  exit?: number | null;
  error_kind?: string | null;
  error?: string | null;
  error_excerpt?: string | null;
  duration_s?: number | null;
  at?: string | null;
}

/** What the worker authored, carried on the request so the review view can
 *  show the diff before anything is pushed. A conflicted rebase carries the
 *  paused worktree's conflict diff (merge_diff + conflict_paths) — on a
 *  refusal and on a parked `resolve` alike — so the diff panel can show the
 *  conflicted hunks. */
export interface FixResult {
  patch?: string | null;
  /** The patch was cut at the queue's size cap, so `patch` is its start only. */
  patch_truncated?: boolean | null;
  message?: string | null;
  output?: string | null;
  detail?: string | null;
  merge_diff?: string | null;
  conflict_paths?: string[] | null;
  /** Per-file rationale from the conflict-resolution agent (action `resolve`). */
  resolutions?: { path: string; rationale: string }[] | null;
  /** Per-file rationale from the authoring agent (action `fix`). */
  changes?: { path: string; rationale: string }[] | null;
  /** The rewritten PR description (action `describe`), and the author's text
   *  it replaces. */
  body?: string | null;
  previous_body?: string | null;
  /** The refuting reviewer's judgment of an authored fix. Present on a parked
   *  fix and on one it rejected — a rejection is the interesting half. */
  review_verdict?: { verdict: "safe" | "unsafe"; reason: string;
                     concerns: string[] } | null;
  compile_preflight?: { exit?: number | null; refused?: string | null;
                        error?: string | null; error_excerpt?: string | null } | null;
  /** The repository's lint (verify.lint_cmd) over an authored fix. A failure the
   *  default branch (`error_kind` "base-lint") or the PR's own tree
   *  (`tree_fails`) shares is not held against the fix. */
  lint?: { exit?: number | null; error?: string | null; error_kind?: string | null;
           error_excerpt?: string | null; tree_fails?: boolean | null } | null;
  /** The sandbox runs the authoring agent made (action `fix`), oldest first. */
  checks?: SandboxCheck[] | null;
  /** The unattended-push judgment stamped on a parked `resolve` when the
   *  deployment autopushes them: two refuting reviewers, the related-tests
   *  sandbox run, the risk tier, and the bar's decision. */
  auto_review?: {
    against_head_sha?: string | null;
    at?: string | null;
    tier?: { tier: number | null; pinned_by: string[] } | null;
    reviews: { lens: string; verdict: "safe" | "unsafe"; reason: string;
               concerns?: string[]; failed?: boolean }[];
    tests?: { files: string[]; run: { exit?: number | null } } | null;
    bar?: { ok: boolean; reason: string } | null;
  } | null;
}

/** Autofix-runner liveness plus this backend's push configuration.
 *  `can_queue` is what disables the actions — it asks whether ANY worker is
 *  reachable against the shared store, not whether this backend holds the key,
 *  since queueing from a laptop is the point. `push_identity` is this
 *  backend's own credential, for diagnostics. */
export interface FixRunner {
  configured: boolean;
  online: boolean;
  can_queue: boolean;
  push_identity: boolean;
  push_login?: string | null;
  autopush: FixAction[];
  /** Today's objection continuations on the freshest worker, against its daily cap. */
  objection_budget?: { used: number; limit: number } | null;
  host?: string | null;
  current_pr?: number | null;
  last_beat?: string | null;
  hosts: RunnerHost[];
}

/** One row of the autofix queue: a request in flight, or one that ended within
 *  the last half hour and is held here so a run finishing between two polls is
 *  still readable. `finished_at` is what tells the two apart. `resolvable` is
 *  the claim a parked row makes: the action produced a change and the compile
 *  preflight did not reject it. `base_sha` is the base it was proven against —
 *  approving re-runs the action against whatever base is current then, so this
 *  dates the proof rather than gating it. */
export interface FixQueueEntry {
  pr: number;
  title?: string | null;
  status: FixRequest["status"];
  action: FixRequestAction;
  source?: "operator" | "auto" | "objection" | null;
  step?: string | null;
  started_at?: string | null;
  finished_at?: string | null;
  host?: string | null;
  queued_at?: string | null;
  base_sha?: string | null;
  /** The operator's own instruction for an agent-authored fix. */
  guidance?: string | null;
  /** The machine judgment a continuation authored from, when this request is one. */
  objection?: { kind: string; text: string } | null;
  /** How many author-and-review rounds the request has been through. */
  rounds: number;
  /** The one line worth reading about where this request stands: why it was
   *  refused, what it failed on, or the message a proven change carries. */
  detail?: string | null;
  /** The paths a conflicted rebase paused on — what an agent resolve would be
   *  asked to settle. Empty on every other ending. */
  conflict_paths: string[];
  resolvable: boolean;
  /** The stamped auto-review outcome on a parked `resolve`, or null when no
   *  auto-review has judged it. `reviewed` counts the agent reviews recorded;
   *  `objected` says whether one judged the change unsafe. */
  auto_review?: { ok: boolean; reason: string; reviewed: number; objected: boolean } | null;
  /** The sandbox runs the authoring agent made, empty for every other action. */
  checks: SandboxCheck[];
}

export interface FixQueue {
  queue: FixQueueEntry[];
  runner: FixRunner;
  /** The newest fix runs in the window, capped at the request's limit. */
  history: AutohuntRun[];
  /** Every fix run in the window, counted by result. */
  summary: AutohuntResultCounts;
}

/** One security, verify, or fix run from the store's runs ledger, normalized
 *  for the panel that reports its lane. `trigger` is "autohunt" on hunter-fired
 *  runs, null on operator-fired or unstamped entries. `action` and `detail`
 *  belong to the fix lane and are null in the other two. */
export interface AutohuntRun {
  phase: "security" | "verify" | "fix";
  pr: number;
  title?: string | null;
  started?: string | null;
  finished?: string | null;
  trigger?: string | null;
  result?: string | null;
  action?: FixRequestAction | null;
  detail?: string | null;
}

/** One machine's pinned sandbox base. `age_hours` and `stale` are null/false
 *  when its timestamp does not parse — a malformed stamp is not evidence the
 *  lane is broken. `refresh_failures` counts consecutive failed daily
 *  refreshes, reset by any successful one. */
export interface VerifyBaseHost {
  host: string;
  base_sha?: string | null;
  tier?: number | null;
  pinned_at?: string | null;
  age_hours?: number | null;
  stale: boolean;
  refresh_ok?: boolean | null;
  refresh_error?: string | null;
  refresh_failures: number;
}

/** Every verification machine's pinned base. Each holds its own and tracks the
 *  default branch on its own daily cadence, so they are reported side by side;
 *  an empty list means no machine has prepared one. */
export interface VerifyBaseHealth {
  hosts: VerifyBaseHost[];
}

/** The idle hunter's live status: worker opt-in + liveness, pool sizes
 *  computed with the hunter's own gates, and its failure parking lots —
 *  security runs parked by the worker's failure memory, and verify requests
 *  that ended in error (the harness's own are retried by the hunter, the
 *  PR's await an operator re-queue), auto-queued or
 *  operator-queued alike. */
interface AutohuntStatus {
  enabled: boolean;
  runner: VerifyRunner;
  base: VerifyBaseHealth;
  health: WorkerHealth;
  security_pool: number;
  verify_pool: number;
  security_failed: number[];
  security_failed_reasons: Record<string, string>;
  verify_failed: { pr: number; error_kind?: string | null; source?: string | null }[];
}

/** One machine failure a worker lane booked: when, what kind, why, on which PR. */
export interface WorkerLaneFailure {
  at?: string | null;
  kind?: string | null;
  reason?: string | null;
  pr?: number | null;
}

/** One worker lane's health: the run of consecutive machine failures, the
 *  trip stamp while it is closed, and its last self-test. */
export interface WorkerLaneHealth {
  consecutive_failures?: number | null;
  tripped?: { at?: string | null; kind?: string | null; reason?: string | null } | null;
  retest?: { at?: string | null; ok?: boolean | null; detail?: string | null } | null;
  recent?: WorkerLaneFailure[] | null;
  last_success_at?: string | null;
  /** What the operator does to clear the trip, present while tripped. */
  remedy?: string | null;
}

export interface WorkerHealthHost {
  host: string;
  lanes: Record<string, WorkerLaneHealth>;
  tripped: string[];
}

/** Every worker's lane health, tripped workers first. */
export interface WorkerHealth {
  hosts: WorkerHealthHost[];
  any_tripped: boolean;
}

/** Run counts + result breakdown for one lane (security or verify) within
 *  the summary's selected window. `pr_ids_by_result` carries the distinct PR
 *  numbers behind each result bucket, so a result chip can open exactly those
 *  PRs in the Explorer. */
export interface AutohuntResultCounts {
  total: number;
  by_result: Record<string, number>;
  pr_ids_by_result: Record<string, number[]>;
}

/** Windowed digest of the runs ledger: totals + per-result breakdown for each
 *  lane over the last `days` days (`days` is null for the all-time window). */
interface AutohuntSummary {
  days: number | null;
  security: AutohuntResultCounts;
  verify: AutohuntResultCounts;
}

export interface Autohunt { status: AutohuntStatus; summary: AutohuntSummary; history: AutohuntRun[]; }

/** One PR with a sandbox-verification request in flight: running, waiting on
 *  a base refresh, or queued. `source` distinguishes an operator pick, the
 *  idle hunter's first pass, and its re-sweep of an older conclusion. */
export interface VerifyQueueEntry {
  pr: number;
  title?: string | null;
  status: "queued" | "running" | "waiting-for-base";
  source?: "operator" | "auto" | "auto-resweep" | null;
  step?: string | null;
  queued_at?: string | null;
  started_at?: string | null;
  host?: string | null;
}

/** One in-flight run anywhere on the deployment, for the header status label.
 *  `worker_online` asks whether the claiming host's worker is still beating —
 *  a claimed run whose worker went quiet is stuck, not slow — and
 *  `worker_outdated` whether that host's code is behind the store's schema. */
export interface WorkActive {
  lane: "verify" | "fix";
  pr: number;
  title?: string | null;
  action?: string | null;
  step?: string | null;
  host?: string | null;
  started_at?: string | null;
  source?: string | null;
  worker_online: boolean;
  worker_outdated: boolean;
}

/** One lane's worker heartbeat on one machine, for the header flyout. */
export interface WorkWorker {
  lane: "verify" | "fix";
  host?: string | null;
  online: boolean;
  last_beat?: string | null;
  current_pr?: number | null;
  autohunt: boolean;
}

/** What the system is doing right now, across every machine on this store —
 *  the header status label's feed. `jobs` is this backend's own Control-tab
 *  jobs; everything else is deployment-wide via the shared store. */
export interface WorkStatus {
  active: WorkActive[];
  queued: { verify: number; fix: number };
  awaiting_review: number;
  workers: WorkWorker[];
  jobs: { running: number; labels: string[] };
}

/** The sandbox-verification queue: PRs currently in flight, plus verify-only
 *  run history from the runs ledger over the selected window. */
export interface VerifyQueue { queue: VerifyQueueEntry[]; history: AutohuntRun[]; }

/** One problem the health strip names: a lane count, an offline worker, a
 *  worker whose Docker disk is filling, a stale ingest, or an AI account whose
 *  background work is paused.
 *  `detail` is the hover tooltip, shown inline on a capacity line. */
export interface SystemHealthItem {
  kind: "lanes" | "offline" | "outdated" | "profile-drift" | "ingest" | "capacity" | "disk";
  severity: "amber" | "red";
  label: string;
  detail?: string | null;
  host?: string | null;
}

/** A worker lane the trip banner names: tripped now, or open but tripped
 *  repeatedly in the last day. `at`, `kind` and `reason` are its latest trip's. */
export interface TripAlert {
  host: string;
  lane: string;
  tripped: boolean;
  at: string | null;
  kind: string | null;
  reason: string | null;
  remedy: string | null;
  trips_24h: number;
}

/** Systemwide health across every machine on this store: worker lanes down
 *  and stale ingests. `workers_stalled` means every known worker lane is
 *  down, so nothing "in motion" is actually moving. */
export interface SystemHealth {
  severity: "ok" | "amber" | "red";
  items: SystemHealthItem[];
  trip_alerts: TripAlert[];
  lanes_total: number;
  lanes_down: number;
  workers_stalled: boolean;
  // Open PRs flagged malicious and credentials to rotate, for the threat banner.
  threats?: ThreatSummary;
}

/** An open PR the threat scan flagged, with the day its incident was first noticed. */
export interface FlaggedPr {
  pr: number;
  title: string | null;
  author: string | null;
  url: string | null;
  verdict: "malicious" | "suspicious";
  signatures: string[];
  noticed: string | null;
}

/** What the threat banner on every page says. `secrets` names the PRs
 *  holding a live-looking credential a maintainer leaked, lowest first. */
export interface ThreatSummary {
  malicious: FlaggedPr[];
  suspicious: number;
  secrets: number[];
}

/** An open rotate-secret item with its PR's author. */
export interface ThreatSecret {
  id: string;
  pr: number;
  summary: string | null;
  evidence: string | null;
  created: string | null;
  author: string | null;
  // A maintainer (or a profile priority author) wrote the PR.
  maintainer: boolean;
  // The evidence reads as a test fixture, not a live leak.
  fixture: boolean;
}

/** One entry of the durable incident log, with the PR's state now. */
export interface ThreatIncident {
  pr: number;
  author: string | null;
  head_sha: string | null;
  signatures: string[];
  noticed: string | null;
  state: string | null;
  title: string | null;
}

/** An author on the threat scan's blocklist, with their PRs still open. */
export interface BlockedActor {
  login: string;
  reason: string | null;
  added: string | null;
  incidents: number[];
  open_prs: number[];
}

/** The Security tab's Threats view (GET /api/threats). */
export interface ThreatDetail {
  // True while the backend's PR snapshot is still on its first load.
  loading: boolean;
  flagged: FlaggedPr[];
  incidents: ThreatIncident[];
  actors: BlockedActor[];
  // The maintainers' leaks the banner counts.
  secrets: ThreatSecret[];
  // Every other open rotate-secret item: a contributor's, or a test fixture.
  quiet_secrets: ThreatSecret[];
}

/** One close-dup coverage-map entry: a substantive change in the PR and where
 *  it is covered — landed on the default branch, carried by another PR, or
 *  nowhere (unique work). */
export interface DupConcern {
  label: string;
  coverage: "landed" | "pr" | "unique";
  paths?: string[];
  covered_by?: number;
  landed_sha?: string;
  evidence?: string;
}

/** The threat scan's stamp on a PR: the signatures that fired with their
 *  evidence, at the head it judged, and an operator's clearing of a
 *  secret-leak finding. */
export interface ThreatStamp {
  verdict: string;
  signatures: string[];
  detail?: Record<string, string>;
  against_head_sha?: string;
  cleared?: { "secret-leak"?: { by: string; at: string; evidence: string | null } };
}

export interface PRDisplay { problem: string; fix: string; how: string[] }

export interface PRDetail extends PRRow {
  body?: string | null;
  security_detail?: SafetyVerdict | null;
  threat_detail?: ThreatStamp | null;
  safety_summary?: SafetySummary;
  verify_detail?: VerifyDetail | null;
  verify_request?: VerifyRequest | null;
  fix_request?: FixRequest | null;
  analysis_detail?: unknown;
  concerns?: DupConcern[];
  sanity_trips?: string[];
  size?: { additions: number | null; deletions: number | null; changed_files: number | null };
  reviews_detail?: ReviewsDetail | null;
  ci_checks?: { name: string; conclusion: string; status: string }[];
  summary?: { one_liner?: string | null } | null;
  // the plain-language card (pipeline/display_pass.py); null until written for this head and verdict
  display?: PRDisplay | null;
  // the processing rows ahead of the checks: summary, cluster, analysis
  stages?: CheckItem[];
  merge_gate?: MergeGate;
  // the changed paths that pinned risk_tier (the detail view's "why this tier")
  risk_tier_paths?: string[];
  // each changed path above the leaf tier, with its tier (0 = core … 2)
  risk_tier_files?: Record<string, number>;
}

export interface DiffResult {
  diff: string;
  note: string | null;
  error: string | null;
  file_count: number;
  truncated: boolean;
  source: string;
}

/** Send a JSON body; resolves to the JSON reply, and rejects with the
 *  server's `detail` (or the status line) when the reply is not ok. */
async function sendJson<T>(method: "POST" | "PUT", url: string, body: unknown): Promise<T> {
  const r = await fetch(url, {
    method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  });
  if (!r.ok) {
    let detail = `${r.status} ${r.statusText}`;
    try { detail = ((await r.json()) as { detail?: string }).detail ?? detail; } catch { /* no body */ }
    throw new Error(detail);
  }
  return (await r.json()) as T;
}

function postJson<T = { ok: boolean; detail: string }>(url: string, body: unknown): Promise<T> {
  return sendJson<T>("POST", url, body);
}

function putJson<T>(url: string, body: unknown): Promise<T> {
  return sendJson<T>("PUT", url, body);
}

/** GET a JSON reply in one of the shared read slots (readSlots.ts). An
 *  `urgent` read skips them: kept for the few a page cannot start without. */
function get<T>(url: string, { urgent = false }: { urgent?: boolean } = {}): Promise<T> {
  return urgent ? getJson<T>(url) : withReadSlot(() => getJson<T>(url));
}

async function getJson<T>(url: string): Promise<T> {
  let r: Response;
  try {
    r = await fetch(url, { cache: "no-store" });
  } catch (e) {
    markReachable(false); // never reached the server (connection refused / DNS)
    throw e;
  }
  if (isProxyDown(r.status)) { markReachable(false); throw new Error(`${url} → ${r.status}`); }
  markReachable(true); // server answered, even if with an app-level error below
  if (!r.ok) throw new HttpError(url, r.status);
  return r.json();
}

/** POST `body` to an SSE endpoint and hand each frame's event name and raw
 *  data to `onEvent`, resolving when the stream ends. */
async function postSse(url: string, body: unknown, onEvent: (event: string, data: string) => void): Promise<void> {
  const resp = await fetch(url, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  });
  if (!resp.ok || !resp.body) throw new HttpError(url, resp.status);
  const reader = resp.body.getReader();
  const dec = new TextDecoder();
  let buf = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    // sse_starlette frames are CRLF-delimited; normalize so the blank-line
    // split works regardless of the server's line endings.
    buf = (buf + dec.decode(value, { stream: true })).replace(/\r\n/g, "\n");
    const frames = buf.split("\n\n");
    buf = frames.pop() ?? "";
    for (const f of frames) {
      const ev = /event: (\w+)/.exec(f)?.[1];
      const data = /data: (.*)/s.exec(f)?.[1];
      if (ev && data) onEvent(ev, data);
    }
  }
}

export interface ActivityScopeParams {
  prAuthor?: string;
  operator?: string;
}

function activitySearch(scope: ActivityScopeParams = {}, initial?: Record<string, string>): URLSearchParams {
  const qs = new URLSearchParams(initial);
  if (scope.prAuthor) qs.set("pr_author", scope.prAuthor);
  if (scope.operator) qs.set("operator", scope.operator);
  return qs;
}

// --- GitHub Issues, folded into the app (#192) ---
export interface IssuePR {
  pr: number; title?: string | null;
  // The vocabulary issue_triage/issue_links.py ranks — strongest evidence first.
  how?: "explicit" | "github" | "fix-found" | "issue-ref" | "body-ref" | "subsystem" | null;
  in_store?: boolean; state?: "open" | "merged" | "closed" | null; draft?: boolean;
  /** The issue page's row facts (service.linked_pr_facts); null when the PR store lacks the PR. */
  facts?: LinkedPRFacts | null;
}
export interface LinkedPRFacts {
  author: string | null;
  author_kind: AuthorKind;
  checks: { passed: number; total: number; failed: boolean };
  risk_tier: number | null;
  disposition: Disposition | null;
  safety: Safety;
}
/** How an author came back after we closed their PR or issue
 *  (prospector_app/backend/author_returns.py): they reopened it, or opened a
 *  new PR or issue that links it. */
export type AuthorReturnSignal = "reopened" | "follow-up";
export type AuthorAnswerFilter = AuthorReturnSignal | "answer";

export interface ItemRef {
  kind: "pr" | "issue";
  number: number;
  title: string | null;
  url: string | null;
  created_at: string | null;
}

/** On an open PR or issue row: the closed item it returns to (itself, when
 *  reopened) and our close. */
export interface OpenAuthorReturn {
  signal: AuthorReturnSignal;
  closed: ItemRef;
  reason: string | null;
  closed_at: string | null;
}

/** A closed-by-us item its author came back to, with the follow-ups. */
export interface AuthorReturn extends ItemRef {
  author: string | null;
  closed_at: string | null;
  reason: string | null;
  signal: AuthorReturnSignal;
  follow_ups: ItemRef[];
  last_at: string | null;
}

export interface IssueRow {
  author_return?: OpenAuthorReturn | null;
  number: number;
  title: string | null;
  author: string | null;
  trusted_author?: boolean;
  author_stats?: AuthorStats | null;
  labels: string[];
  comments: number;
  reactions: number;
  thumbs_up: number;
  created_at?: string;
  /** Whole days since the issue was filed. */
  age_days: number | null;
  updated_at?: string;
  state: string;
  url: string;
  subsystem: string | null;
  repro_grade: string | null;
  repro_score: number | null;
  pain: number | null;
  cluster: number | null;
  cluster_size: number;
  canonical: number | null;
  is_dup: boolean;
  duplicates: number[];
  disposition: IssueTriageDisposition | null;
  fixed_by: number | null;
  linked_prs: IssuePR[];
  linked_pr_count: number;
  referenced_pr_count: number;
  referenced_merged_count: number;
  /** The author is a gates.priority_author, whose issues the fix worker takes first. */
  maintainer?: boolean;
  /** Whose move the issue's fix attempt waits on (issue_triage/fix_review.py). */
  fix_status?: IssueFixStatus | null;
  fix_reason?: string | null;
  /** The attempt is a proven fix for only part of its report (fix_review.partial). */
  fix_partial?: boolean;
  /** Where the issue stands, in one plain sentence (fix_review.status_line). */
  status_line: IssueStatusLine;
  /** Dup-group members folded under this row when the query collapsed dups. */
  dup_rows?: IssueRow[];
}
/** fix_review.STATUSES — the operator's moves first. */
export type IssueFixStatus = "review" | "question" | "running" | "reporter" | "pr-open" | "chosen"
  | "pr-closed" | "failed" | "declined" | "pr-merged";
/** Another author's PR an operator chose as the issue's fix (issue_triage/fix_choice.py). */
export interface IssueFixChoice { pr: number; by: string; at: string; reason: string | null }
/** The issue a PR was chosen as the fix for (issue_triage/fix_choice.py). */
export interface PRBacking { issue: number; by: string; at: string; reason: string | null }
export type IssueFixAction = "solve" | "send-back" | "answer" | "ask-reporter" | "propose";
export interface IssueFixRequest {
  action: IssueFixAction;
  status: "queued" | "running" | "done" | "failed" | "cancelled";
  source: "operator" | "hunter" | "reporter";
  requested_by?: string;
  queued_at?: string;
  host?: string;
  started_at?: string;
  finished_at?: string;
  guidance?: string;
  answer?: { label?: string; text?: string };
  dry_run?: boolean;
  reason?: string;
}
export interface IssueFixChange { path: string; rationale: string }
/** One candidate agent's own account of its attempt. `passes` maps each
 *  reproduction's candidate index to whether this candidate's fix passed it. */
export interface IssueFixCandidate {
  index: number;
  model: string | null;
  ending: string | null;
  detail: string | null;
  reproduces: boolean | null;
  passes: Record<string, boolean> | null;
  fix_lines: number | null;
  tests: string[] | null;
  summary: string | null;
  root_cause: string | null;
  changes: IssueFixChange[] | null;
}
export interface IssueFixReview {
  lens: string | null;
  /** The model that reviewed, e.g. `opus` or `codex:<model>`; absent on older runs. */
  model?: string | null;
  verdict: string | null;
  failed?: boolean | null;
  reason: string | null;
  concerns: string[];
  unasked: string[];
  /** Each defect the report names, as the scope reviewer found the change covers it. */
  coverage?: IssueFixCoverage[];
}
export interface IssueFixCoverage {
  defect: string;
  status: "addressed" | "not-addressed" | "already-fixed" | "out-of-scope";
  evidence: string;
}
/** A defect as the issue page shows it, with the host's latest claim test of it. */
export interface IssueFixDefect extends IssueFixCoverage {
  claim?: Pick<IssueFixClaim, "status" | "why" | "ruling">;
}
/** The reviews' coverage merged into one account (issue_gates.fix_coverage).
 *  `unshown` holds the defects left that no claim test could show remain. */
export interface IssueFixCoverageView {
  state: "complete" | "partial" | "unchecked";
  defects: IssueFixDefect[];
  unshown: IssueFixDefect[];
  /** What a partial fix leaves, in one sentence (fix_review.partial_note). */
  note: string | null;
}
/** One reason a fixed attempt waits for an operator (trust_boundary.holds):
 *  a "rival" hold's open PRs, a "boundary" hold's crossings. */
export interface IssueFixHold {
  kind: "intake" | "rival" | "single" | "boundary";
  text: string;
  prs?: number[];
  crossings?: IssueFixCrossing[];
}
/** One trust boundary a fix crosses (issue_triage/trust_boundary.py). */
export interface IssueFixCrossing {
  kind: string;
  where: string;
  what: string;
  requested: boolean;
  source?: "scan";
}
export interface IssueFixBoundary {
  crossings: IssueFixCrossing[];
  failed?: boolean;
  reason?: string;
}
/** What the intake audit made of an outsider's report (issue_triage/intake_audit.py). */
export interface IssueFixIntake {
  verdict: "clear" | "suspicious" | "malicious";
  findings: { kind: string; quote: string; why: string }[];
  reason?: string;
  hidden?: string[];
  blocked?: boolean;
  failed?: boolean;
}
/** How another author's pull request judged the fix (issue_triage/second_opinion.py). */
export interface IssueFixRivalEntry {
  pr: number;
  author: string | null;
  verdict: "covered" | "gap" | "gap-closed" | "gap-open" | "skipped";
  why: string;
  /** Cases the comparison judge found the fix misses. */
  missed?: string[];
  /** The tail of its tests' run against our fix, with terminal colour codes. */
  output?: string;
  /** What its failing tests check instead of the report's ask; set, they hold nothing. */
  set_aside?: string;
  /** Changes it makes that the report does not ask for. */
  extras?: string[];
}
export interface IssueFixQuestion {
  question: string;
  options: { label: string; behavior: string }[];
  default: string;
  default_reason: string;
  labels?: string[];
  asked?: { url?: string | null; at?: string };
  answered?: { label?: string; text?: string };
  no_question?: string;
}
export interface IssueFixProof {
  compile?: { exit?: number; tree_fails?: boolean; error?: string; excerpt?: string };
  lint?: { exit?: number; base_fails: boolean; error?: string; excerpt?: string };
  related_tests?: { files: string[]; exit?: number | null; base_fails?: boolean };
  suite?: { skipped?: string; confirmed?: boolean; flake?: boolean; excluded?: number;
            new_failures?: string[]; rebaselined?: string[] };
}
/** What the host's test of a reviewer's claim showed (issue_triage/claim_test.py). */
export interface IssueFixClaim {
  defect: string;
  /** The fix the test ran against (claim_test.fix_digest). */
  fix?: string;
  status: "shown" | "unshown";
  why: string;
  /** Why an unshown claim's agent gave up (claim_test.RULINGS); "outside-report"
   *  and "deliberate" take the defect out of the fix's coverage. */
  ruling?: "handled" | "deliberate" | "outside-report" | "untestable" | null;
  paths: string[];
  round?: number;
}
/** One round of code review the fix was revised in (cross_lane._revise). */
export interface IssueFixRound {
  round: number;
  answering: string[];
  claims: IssueFixClaim[];
  responses: { comment: string; answer: "changed" | "disputed"; why: string }[];
  ending: string;
  detail: string;
  required_pass?: boolean | null;
}
/** The latest fix attempt, distilled for display (fix_review.distill). */
export interface IssueFixRun {
  lane: string | null;
  ending: string;
  fault: boolean;
  detail: string | null;
  host: string | null;
  base_sha: string | null;
  models: string[];
  started: string | null;
  finished: string | null;
  agent_runs: number | null;
  summary: string | null;
  root_cause: string | null;
  changes: IssueFixChange[];
  pick: number | null;
  patch: string;
  patch_truncated: boolean;
  tests: string[];
  agreement: { reproductions?: number[]; agreed?: number[]; shipped?: number[] } | null;
  readings: number[][] | null;
  tier: { tier: number | null; pinned_by: string[] } | null;
  proof: IssueFixProof;
  reviews: IssueFixReview[];
  boundary?: IssueFixBoundary | null;
  intake?: IssueFixIntake | null;
  second_opinion?: IssueFixRivalEntry[] | null;
  revisions?: IssueFixRound[];
  claims?: IssueFixClaim[];
  candidates: IssueFixCandidate[];
  question: IssueFixQuestion | null;
  proposal: { pr: number | string | null; url: string | null } | null;
}
export interface IssueFixThreadEntry {
  at: string;
  by: string;
  kind: "comment" | "answer" | "note";
  action?: IssueFixAction;
  text: string;
}
/** One reviewer configuration's counts (reviewer_ratchet.Card). */
export interface ReviewerCard {
  reviewer: string;
  prompt_sha: string;
  model: string;
  labeled: number;
  runs: number;
  failed: number;
  must_catch: number;
  caught: number;
  should_pass: number;
  blocked: number;
  under: number;
  over: number;
}

/** A recorded run whose outcome suggests a label (reviewer_ratchet.Signal). */
export interface ReviewerSignal {
  verdict_id: number;
  reviewer: string;
  subject_kind: "pr" | "issue";
  subject: number;
  verdict: string;
  suggests: string;
  why: string;
  key: string;
}

export interface ReviewerPolicy {
  scorecard: ReviewerCard[];
  queue: ReviewerSignal[];
  min_cases: number;
  window_days: number;
}

/** Where the lanes' attempts stopped (prospector_app/backend/outcome_summary.py). */
export interface ResultCase {
  issue: number | null;
  pr: number | null;
  at: string;
  trigger: string;
  by: string | null;
  words: string;
  asked: { by: string; words: string } | null;
  leaves: string[];
}

export interface ResultGroup {
  lane: string;
  stage: string;
  fault: "machine" | "subject" | "judged" | null;
  count: number;
  cases: ResultCase[];
}

export interface ResultRepeat {
  lane: string;
  stage: string;
  kind: "pr" | "issue";
  number: number;
  issue: number | null;
  count: number;
  last: string;
}

export interface ResultWeek {
  week: string;
  ok: number;
  machine: number;
  subject: number;
  judged: number;
}

export interface ResultParked {
  kind: string;
  count: number;
  cases: { issue: number; title: string | null; why: string }[];
}

export interface LaneResults {
  days: number;
  since: string;
  attempts: number;
  groups: ResultGroup[];
  repeats: ResultRepeat[];
  weeks: ResultWeek[];
  parked: ResultParked[];
}

/** A label on a recorded reviewer run (pipeline/verdict_labels.py). */
export interface VerdictLabel {
  expected: string;
  findings: Record<string, string>;
  note: string;
  by: string;
  at: string;
  source: string;
}

/** One recorded run of a Prospector-run reviewer (`review_verdicts`). */
export interface ReviewVerdict {
  id: number;
  at: string;
  reviewer: string;
  subject_kind: "pr" | "issue" | "replay";
  subject: number;
  head_sha: string | null;
  base_sha: string | null;
  prompt_sha: string;
  model: string;
  verdict: string;
  data: Record<string, unknown>;
  label: VerdictLabel | null;
}

export interface IssueFixBody {
  action: IssueFixAction;
  guidance?: string;
  answer_label?: string;
  answer_text?: string;
  dry_run?: boolean;
}
/** Per-column filters for the Issues table (#494) — the issue-side analog of
 *  PR Explorer's FilterSpec. `author` is a starts-with match, `subsystem` and
 *  `labels` are substring matches (`labels` against any of the issue's
 *  labels); `repro_grade` accepts one value or several (OR'd); `pain`, `dups`
 *  (duplicate count), and `linked_prs` (linked-PR count) are numeric compares. */
export interface IssueFilterSpec {
  author?: string;
  pain?: NumCmp;
  repro_grade?: string | string[];
  subsystem?: string;
  dups?: NumCmp;
  linked_prs?: NumCmp;
  labels?: string;
}
/** What the Issues search bar's translator may set: the per-column filters
 *  plus the toolbar's own controls (issue_search.coerce). */
export interface IssueSearchSpec extends IssueFilterSpec {
  q?: string;
  state?: "open" | "closed" | "all";
  disposition?: IssueTriageDisposition | "none";
  fix_status?: string;
  maintainer?: boolean;
  author_return?: boolean;
}
export type IssueDisposition = "not-planned" | "completed" | "fixed" | "dup";
/** The issue pipeline's per-issue triage verdict (issue ANALYZE). */
export type IssueTriageDisposition = "close-dup" | "close-fixed" | "request-changes" | "request-repro"
  | "link-pr" | "needs-human" | "close-disputed";
/** The stored analysis section: the verdict plus the agent's written reasons. */
interface IssueAnalysis {
  disposition: IssueTriageDisposition;
  gist?: string | null;
  rationale?: string | null;
  asks?: string[] | null;
  canonical?: number | null;
  fixed_by?: number | null;
  checked_at?: string | null;
}
/** One plain sentence on where an issue stands, and the phrase in it that
 *  points at a section of its page (fix_review.status_line). */
export interface IssueStatusLine {
  text: string;
  see: { section: "rivals"; phrase: string } | null;
}
/** Full issue detail for the flyout: the table row plus body + analysis. */
/** The issue page's plain-language card (issue_triage/issue_display.py). */
export interface IssueDisplay { bug: string; fix: string }
/** The screener's reading of a feature request (issue_triage/feature_screen.py);
 *  the mockup page itself is fetched on demand. */
export interface FeatureScreen {
  verdict: "consider" | "not-a-fit" | "unclear";
  why: string | null;
  size: "small" | "medium" | "large" | null;
  precedents: number[];
  has_mockup: boolean;
  mockup_refused?: string | null;
}
/** A maintainer's call on a feature request. */
export interface FeatureDecision {
  decision: "implement" | "decline";
  by: string;
  at: string;
  guidance?: string;
}
/** One row of the Home card's shortlist. */
export interface FeatureRequestItem {
  issue: number;
  title: string | null;
  url: string;
  why: string | null;
  size: FeatureScreen["size"];
  precedents: number[];
  has_mockup: boolean;
  screened_at: string | null;
}
export interface IssueDetail extends IssueRow {
  feature_screen: FeatureScreen | null;
  feature_decision: FeatureDecision | null;
  is_feature_request: boolean;
  body: string | null;
  display: IssueDisplay | null;
  /** What happened to Prospector's fix and why it waits on you, in plain
   *  words (issue_display.current_story). */
  story: { text: string } | null;
  /** What in Prospector itself broke: `certain` for a failed request or a run
   *  that faulted (fix_review.machine_fault), else the story's reading. */
  prospector_fault: { text: string; certain: boolean } | null;
  analysis: IssueAnalysis | null;
  fixed_comment: string | null;
  dup_comment: string | null;
  cluster_label: string | null;
  fix_request?: IssueFixRequest | null;
  /** Whether an operator's action takes the queued request's place (fix_review.replaceable). */
  fix_request_replaceable?: boolean;
  fix_run?: IssueFixRun | null;
  fix_thread?: IssueFixThreadEntry[];
  fix_followup?: IssueFixFollowup | null;
  /** The pull request the fix attempt is open as (fix_review.open_pr). */
  fix_pr?: number | null;
  /** Every reason the fixed attempt waits for an operator to open its PR,
   *  most pressing first (trust_boundary.holds). */
  fix_holds?: IssueFixHold[];
  /** What the fixed attempt covers of its report, defect by defect (fix_review.coverage). */
  fix_coverage?: IssueFixCoverageView | null;
  /** The PR going ahead as the fix in place of ours, while the choice stands. */
  fix_choice?: IssueFixChoice | null;
  /** The operator's approval of the open PR while it holds (fix_review.approval). */
  fix_approved?: IssueFixApproval | null;
  /** The fixability triage against the report bar (issue_triage/fixability.py). */
  fix_triage?: IssueFixTriage | null;
  /** Prospector's unattended close (issue_triage/close_out.py), with the
   *  author's reply once they disputed it. */
  fix_closed?: IssueFixClosed | null;
}
export interface IssueFixClosed {
  kind: "not-in-repo" | "external" | "already-fixed";
  at: string;
  disputed?: { at: string; by: string; reply: string } | null;
  reopened?: string | null;
}
/** Whether an issue meets the report bar: `gaps` its author was asked to close,
 *  `asked` what became of that comment, `current` false once a reply or edit
 *  waits to be judged again. */
export interface IssueFixTriage {
  verdict: "go" | "ask" | "skip";
  kind: string | null;
  gaps: { kind: "several-asks" | "no-repro" | "unsettled"; ask: string }[] | null;
  readings: string[] | null;
  approach: string | null;
  reason: string | null;
  asked: string | null;
  current: boolean;
}
/** An open fix PR approved as it stands and left to the maintainers. */
export interface IssueFixApproval { by: string; at: string; partial: boolean }
/** Where the follow-up on an issue's proposed pull request stands
 *  (issue_triage/followup.py): the last step it took or waits on, and why. */
export interface IssueFixFollowup {
  pr: number;
  state: "watching" | "ready" | "handed-back" | "done";
  /** How the pull request ended, once `state` is "done". */
  closed_as?: "merged" | "closed" | null;
  step?: string | null;
  reason?: string | null;
  /** Why the follow-up last decided as it did, at the head it judged. */
  judged?: { reason?: string | null; head_sha?: string | null } | null;
  head_sha?: string | null;
  checked_at?: string | null;
  revisions?: number | null;
}
// One item of a bulk issue close; `action` picks the executor path and its gate.
export type IssueCloseItem =
  | { issue: number; action: "close"; disposition: IssueDisposition; comment: string; fixed_by?: number; canonical?: number }
  | { issue: number; action: "close-dup"; canonical: number; comment?: string }
  | { issue: number; action: "close-fixed"; fixed_by: number; comment?: string };
export interface IssueExecResult { issue: number; action: string; status: string; detail: string; canonical?: number | null; forced?: boolean }

export type AlertSource = "code-scanning" | "dependabot" | "secret-scanning";
export type AlertState = "open" | "dismissed" | "fixed";
export type AlertSeverity = "critical" | "high" | "medium" | "low";
export type AlertVerdict = "fixed" | "likely-fixed" | "not-fixed";
export interface AlertLink { kind: "pr" | "issue"; number: number; how: string; note?: string | null; state?: string | null }
export interface AlertRow {
  id: number;
  source: AlertSource;
  number: number;
  state: AlertState;
  raw_state: string | null;
  severity: AlertSeverity;
  title: string | null;
  rule_id: string | null;
  package: string | null;
  ecosystem: string | null;
  manifest_path: string | null;
  secret_type: string | null;
  path: string | null;
  start_line: number | null;
  html_url: string;
  created_at: string | null;
  updated_at: string | null;
  verdict: AlertVerdict | null;
  action: string | null;
  evidence: string | null;
  links: AlertLink[];
  link_count: number;
  dismissed_reason: string | null;
  quality: boolean;
  /** Dependabot rows folded under this one when the query grouped by package. */
  group_rows?: AlertRow[];
  group_count?: number;
}
/** Full alert detail for the side panel: the row plus the raw meta section and
 *  the valid dismissal reasons for the alert's source. */
export interface AlertDetail extends AlertRow {
  meta: Record<string, unknown>;
  dismiss_reasons: string[];
}
export interface AlertQueryResult { items: AlertRow[]; total: number; offset: number; limit: number; pr_states_loading: boolean }
export interface AlertCaps { available: boolean; sources: Record<AlertSource | "advisory", boolean> }
export interface AlertDismissResult { source: AlertSource; alert: number; action: string; status: string; detail: string; reason: string; forced?: boolean }
export type AdvisoryState = "triage" | "draft" | "published" | "closed" | "withdrawn";
export type AdvisorySeverity = AlertSeverity | "unknown";
export type AdvisoryVerdict = "fixed" | "likely-fixed" | "not-fixed" | "duplicate";
export interface AdvisoryRow {
  id: number;
  ghsa_id: string;
  state: AdvisoryState;
  severity: AdvisorySeverity;
  summary: string | null;
  reporter: string | null;
  cve_id: string | null;
  created_at: string | null;
  updated_at: string | null;
  html_url: string;
  verdict: AdvisoryVerdict | null;
  by: "deterministic" | "agent" | null;
  duplicate_of: string | null;
  fix_commit: string | null;
  evidence: string | null;
  links: AlertLink[];
  link_count: number;
  /** The dup group's resolved lead — this row's own GHSA when it is the lead. */
  canonical: string;
  /** Group members folded under this row when the query collapsed dups. */
  dup_rows?: AdvisoryRow[];
  dup_count?: number;
}
/** Detail for the side panel: the row plus the report body and the full fix-scan section. */
export interface AdvisoryDetail extends AdvisoryRow {
  description: string;
  cwe_ids: string[];
  vulnerable_range: string | null;
  patched_versions: string | null;
  fix_scan: Record<string, unknown> | null;
}
export interface AdvisoryQueryResult { items: AdvisoryRow[]; total: number; offset: number; limit: number; pr_states_loading: boolean }
interface IssueDup {
  number: number;
  title: string | null;
  author: string | null;
  trusted_author?: boolean;
  repro_grade: string | null;
  url: string;
}
export interface IssueDupGroup {
  canonical: number;
  canonical_title: string | null;
  canonical_url: string;
  cluster: number | null;
  label: string | null;
  pain: number | null;
  subsystem: string | null;
  linked_prs: IssuePR[];
  dups: IssueDup[];
  dup_comment: string;            // default note for close-as-dup, prefilled into the box
  fixed_by: number | null;        // the merged fixer the card closes against, or null when none
  fixed_comment: string | null;   // default note for close-as-fixed, written from fixed_by
}
/** One tier-1 already-fixed issue: open, close-fixed disposition, current fix
 *  scan, and a fixer PR a live check shows merged. `comment` is the templated
 *  close note the executor posts by default. */
export interface IssueFixedItem {
  number: number;
  title: string | null;
  fixed_by: number;
  gist: string | null;
  rationale: string | null;
  upstream_date: string | null;
  pain: number | null;
  comment: string;
  url: string;
  fixer_url: string;
}
/** One tier-2 likely-fixed issue, surfaced for human review in the flyout. */
export interface IssueLikelyFixedItem {
  number: number;
  title: string | null;
  gist: string | null;
  rationale: string | null;
  pain: number | null;
  url: string;
}

/** Where the app's 🐞 Feedback button files issues, plus the operator login
 *  to pre-assign and this checkout's branch/worktree for the issue's context
 *  footer. The frontend can't resolve repo or login on its own; a null repo
 *  means no feedback repo is configured and the button is hidden. */
export interface FeedbackTarget {
  repo: string | null;
  assignee: string | null;
  labels: string[];
  branch: string | null;
  worktree: string | null;
}

/** The configured upstream repository's identity — every upstream link, the tab
 *  title, and repo-naming copy derive from this (backend /api/meta, cached once
 *  at bootstrap by RepoMetaProvider). */
export interface RepoMeta {
  configured: boolean;
  repo: string;
  owner: string;
  name: string;
  url: string;
  default_branch: string;
  display_name: string;
  feedback_repo: string | null;
  agent_provider: string;
  test_paths: { dir_pattern: string; file_pattern: string };
}

export interface TableColumn { name: string; json: boolean }
export interface TableSummary {
  name: string;
  description: string;
  row_count: number;
  columns: TableColumn[];
  preview: Record<string, unknown>[];
}
export interface TablePage {
  name: string;
  columns: TableColumn[];
  rows: Record<string, unknown>[];
  total: number;
}

/** One readiness check on this machine. `blocking` says whether failing it stops
 *  the machine processing work at all — a missing push identity limits it to
 *  verification rather than breaking it. */
export interface SetupCheck {
  key: string;
  label: string;
  ok: boolean;
  detail: string;
  remedy?: string | null;
  blocking: boolean;
}

/** What the backend serving this page still needs before it can process work.
 *  Always the local machine — the Setup view provisions the box you loaded it
 *  from, and the Control tab is where the whole fleet is reported. */
export interface SetupReadiness {
  host: string;
  checks: SetupCheck[];
  ready: boolean;
  autofix_ready: boolean;
}

export interface BotPermissionReadiness {
  configured: boolean;
  available: boolean;
  actions: string | null;
}

/** The six worker lane switches, the only .env keys the lane writer may touch. */
export type WorkerFlags = Record<string, string>;
/** One setting the code reads (pipeline/settings_registry.py) as this machine
 *  runs it. A secret's value is only ever "set" or empty. */
export interface SettingRow {
  name: string;
  label: string;
  group: string;
  kind: "bool" | "int" | "choice" | "list" | "text" | "path" | "secret";
  value: string;
  default: string;
  help: string;
  editable: boolean;
  choices: string[];
  minimum: number;
  maximum: number | null;
  source: ".env" | "environment" | "default";
  effective?: string;
}
/** A setting the code no longer reads that this machine still sets. */
export interface RetiredSetting {
  name: string;
  value: string;
  help: string;
  source: ".env" | "environment";
}
export interface SettingsReport {
  groups: { id: string; label: string }[];
  settings: SettingRow[];
  retired: RetiredSetting[];
}

/** Where this checkout stands on the setup ladder. */
export interface OnboardingState {
  configured: boolean;
  /** The store snapshot is still on its cold load; `counts` is empty until
   *  it lands, and the wizard polls. */
  loading: boolean;
  repo: string;
  display_name: string;
  bot_login: string;
  writes_ready: boolean;
  worker_ready: boolean;
  /** The raw choice: null until the operator picks a provider. */
  agent_provider: string | null;
  /** Whether this machine has a Slack alerts webhook set; never the URL. */
  slack_alerts: boolean;
  counts: { prs?: number; clusters?: number };
}

/** One thing `probe` looked at. `problem` is a category, never raw error text. */
export interface ProbeFinding {
  ok: boolean;
  problem?: string;
  prs?: number;
  clusters?: number;
}

export interface ProbeResult {
  store?: ProbeFinding;
  repo?: ProbeFinding;
  key_file?: ProbeFinding;
  agent?: ProbeFinding;
}

/** One stored turn of an agent chat thread. */
export interface ChatTurn { role: "user" | "assistant"; text: string }

/** Whether this machine can run the agent pane with the selected local CLI. */
export interface ChatReady {
  provider: string;
  ok: boolean;
  problem?: string;
  auth_method?: string;
  subscription?: string;
}

/** A GitHub user as the push-identity card needs it: the login, its id, and
 *  GitHub's per-account no-reply email. */
export interface PushAccount {
  login: string;
  id: number;
  email: string;
}

/** This machine's contributor-push key for a login: where it is and the public
 *  half the operator adds to the account. */
export interface PushKeyInfo {
  path: string;
  public_key: string;
}

/** What GitHub said about a key: `login` is the account it greeted, `ok`
 *  whether that is the one asked for. */
export interface PushProbeResult {
  ok: boolean;
  login: string | null;
  problem: string | null;
}

/** The Home progress row's four tiles: each a current number, a daily series
 *  for its sparkline, and last-7-days vs the 7 before for its delta. Rate and
 *  median entries are null where no decisions or touches exist to measure. */
export interface HomeProgress {
  days: string[];
  /** When the last full ingest finished — the sparklines grey the days after
   *  it instead of drawing them as zero. Null: no ingest has ever run. */
  last_ingest_at: string | null;
  backlog: { current: number; series: number[]; delta_7d: number };
  resolved: { series: number[]; week_total: number; prev_week_total: number;
              auto_7d: number; person_7d: number };
  escalation: { series: (number | null)[]; rate_7d: number | null;
                prev_rate_7d: number | null; decisions_7d: number; escalated_7d: number };
  first_action: { series: (number | null)[]; median_hours_7d: number | null;
                  prev_median_hours_7d: number | null; sampled_7d: number };
}

/** One step of setup. `bundle` supplies `env` and `profile` in their place. */
export interface OnboardingApplyBody {
  step: "connect" | "join" | "writes" | "worker" | "profile" | "agent" | "notify";
  env?: Record<string, string>;
  profile?: Record<string, unknown> | null;
  bundle?: string;
}

export const api = {
  setupReadiness: () =>
    get<{ readiness: SetupReadiness; flags: WorkerFlags; bot_permissions: BotPermissionReadiness }>("/api/setup/readiness"),
  /** This machine's worker lane switches alone — cheap enough for the header's
   *  autonomy disclosure to poll. */
  autonomy: () => get<{ flags: WorkerFlags }>("/api/autonomy"),
  homeProgress: () => get<HomeProgress>("/api/home/progress"),
  /** The deployment bundle a teammate pastes. `includeKey` adds the bot's
   *  private key, so their machine executes approved writes too;
   *  `includePushKey` the contributor-push identity, so it runs autofix. */
  setupShare: async (includeKey: boolean, includePushKey: boolean) => {
    const r = await fetch("/api/setup/share", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ include_key: includeKey, include_push_key: includePushKey }),
    });
    if (!r.ok) {
      const problem = await r.json().catch(() => ({ detail: `${r.status}` }));
      throw new Error(problem.detail ?? `${r.status}`);
    }
    return r.json() as Promise<{ bundle: string }>;
  },
  onboardingState: () => get<OnboardingState>("/api/onboarding/state"),
  /** The operator's own gh login with no argument, else the named account. */
  pushAccount: async (login?: string) => {
    const q = login ? `?login=${encodeURIComponent(login)}` : "";
    const r = await fetch(`/api/onboarding/push-identity/account${q}`);
    if (!r.ok) {
      const problem = await r.json().catch(() => ({ detail: `${r.status}` }));
      throw new Error(problem.detail ?? `${r.status}`);
    }
    return r.json() as Promise<PushAccount>;
  },
  pushKey: async (login: string) => {
    const r = await fetch("/api/onboarding/push-identity/key", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ login }),
    });
    if (!r.ok) {
      const problem = await r.json().catch(() => ({ detail: `${r.status}` }));
      throw new Error(problem.detail ?? `${r.status}`);
    }
    return r.json() as Promise<PushKeyInfo>;
  },
  pushProbe: async (login: string, keyFile?: string) => {
    const r = await fetch("/api/onboarding/push-identity/probe", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ login, key_file: keyFile ?? null }),
    });
    if (!r.ok) throw new Error(`/api/onboarding/push-identity/probe → ${r.status}`);
    return r.json() as Promise<PushProbeResult>;
  },
  chatReady: () => get<ChatReady>("/api/chat/ready"),
  chatHistory: (params: URLSearchParams) =>
    get<{ messages: ChatTurn[]; running: boolean }>(`/api/chat/history?${params}`),
  chatTitle: (question: string) =>
    postJson<{ title: string }>("/api/chat/title", { question }),
  onboardingProbe: async (body: {
    store_url?: string; repo?: string; key_file?: string; agent?: boolean;
    agent_provider?: string;
  }) => {
    const r = await fetch("/api/onboarding/probe", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    if (!r.ok) throw new Error(`/api/onboarding/probe → ${r.status}`);
    return r.json() as Promise<ProbeResult>;
  },
  /** Posts a test message to this machine's Slack webhook; `ok` says whether Slack took it. */
  notifyTest: async (): Promise<{ ok: boolean }> => {
    const r = await fetch("/api/onboarding/notify/test", { method: "POST" });
    if (!r.ok) {
      const problem = await r.json().catch(() => ({ detail: `${r.status}` }));
      throw new Error(problem.detail ?? `${r.status}`);
    }
    return r.json() as Promise<{ ok: boolean }>;
  },
  onboardingApply: async (body: OnboardingApplyBody) => {
    const r = await fetch("/api/onboarding/apply", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    if (!r.ok) {
      const problem = await r.json().catch(() => ({ detail: `${r.status}` }));
      throw new Error(problem.detail ?? `${r.status}`);
    }
    return r.json() as Promise<OnboardingState>;
  },
  /** Every setting the code reads, as this machine runs it. */
  setupSettings: () => get<SettingsReport>("/api/setup/settings"),
  setSetupFlags: async (flags: WorkerFlags) => {
    const r = await fetch("/api/setup/flags", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ flags }),
    });
    if (!r.ok) {
      const body = await r.json().catch(() => ({ detail: `${r.status}` }));
      throw new Error(body.detail ?? `${r.status}`);
    }
    return r.json() as Promise<{
      applied: { lanes: Record<string, string>; flags: WorkerFlags };
      readiness: SetupReadiness;
    }>;
  },
  clusters: () => get<{ items: ClusterSummary[] }>("/api/clusters"),
  tables: (width: number) => get<{ tables: TableSummary[] }>(`/api/tables?width=${width}`, { urgent: true }),
  tableRows: (name: string, query: string) =>
    get<TablePage>(`/api/tables/${encodeURIComponent(name)}${query}`),
  feedbackTarget: () => get<FeedbackTarget>("/api/feedback/target"),
  generateFeedback: (description: string) =>
    fetch("/api/feedback/generate", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ description }),
    }).then((r) => r.json() as Promise<{ title: string; body: string }>),
  listIssues: () => get<{ items: IssueRow[]; pr_states_loading: boolean }>("/api/issues"),
  queryIssues: (opts: {
    q?: string; sort?: string; direction?: string; disposition?: string; state?: string;
    collapse_dups?: boolean; fix_status?: string | string[]; maintainer?: boolean; author_return?: boolean;
    numbers?: number[]; offset?: number; limit?: number;
  } & IssueFilterSpec = {}) =>
    postJson<{ items: IssueRow[]; total: number; offset: number; limit: number; match_ids: number[];
      pr_states_loading: boolean }>("/api/issues/query", opts),
  searchIssues: (query: string) =>
    postJson<{ spec: IssueSearchSpec; note: string }>("/api/issues/search", { query }),
  issueDuplicates: () => get<{ groups: IssueDupGroup[] }>("/api/issues/duplicates"),
  issuesAlreadyFixed: () =>
    get<{ fixed: IssueFixedItem[]; likely_fixed: IssueLikelyFixedItem[] }>("/api/issues/already-fixed"),
  getIssue: (n: number) => get<IssueDetail>(`/api/issues/${n}`),
  /** Queue an action on the issue's fix attempt; rejects with the server's
   *  reason when it does not fit (409). */
  issueFix: (n: number, body: IssueFixBody) => postJson(`/api/issues/${n}/fix`, body),
  issueFixApprove: (n: number, partial: boolean) =>
    postJson(`/api/issues/${n}/fix/approve`, { partial }),
  cancelIssueFix: (n: number) => postJson(`/api/issues/${n}/fix/cancel`, {}),
  chooseIssuePR: (n: number, pr: number, reason: string, dryRun: boolean) =>
    postJson(`/api/issues/${n}/fix/choose?dry_run=${dryRun}`, { pr, reason: reason || null }),
  unchooseIssuePR: (n: number) => postJson(`/api/issues/${n}/fix/unchoose`, {}),
  verdicts: (kind: "pr" | "issue", n: number) =>
    get<{ verdicts: ReviewVerdict[] }>(`/api/verdicts?subject_kind=${kind}&subject=${n}`),
  /** Label a recorded reviewer run; rejects with the server's reason (409). */
  labelVerdict: (id: number,
    body: { expected: string; note?: string; findings?: Record<string, string>; source?: string }) =>
    postJson<{ ok: boolean; label: VerdictLabel }>(`/api/verdicts/${id}/label`, body),
  listAlerts: () => get<{ items: AlertRow[]; pr_states_loading: boolean }>("/api/alerts"),
  queryAlerts: (opts: {
    q?: string; sort?: string; direction?: string; source?: string; state?: string;
    severity?: string[]; verdict?: string; group_packages?: boolean;
    offset?: number; limit?: number;
  } = {}) =>
    fetch("/api/alerts/query", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(opts),
    }).then((r) => r.json() as Promise<AlertQueryResult>),
  alertCaps: () => get<AlertCaps>("/api/alerts/caps"),
  getAlert: (source: AlertSource, n: number) => get<AlertDetail>(`/api/alerts/${source}/${n}`),
  queryAdvisories: (opts: {
    q?: string; sort?: string; direction?: string; state?: string | string[];
    severity?: string[]; verdict?: string;
    collapse_dups?: boolean; offset?: number; limit?: number;
  } = {}) =>
    fetch("/api/advisories/query", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(opts),
    }).then((r) => r.json() as Promise<AdvisoryQueryResult>),
  getAdvisory: (ghsa: string) => get<AdvisoryDetail>(`/api/advisories/${ghsa}`),
  dismissAlert: async (source: AlertSource, n: number, reason: string, comment: string, dryRun: boolean) => {
    const r = await fetch(`/api/execute/alert/${source}/${n}/dismiss?dry_run=${dryRun}`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ reason, comment: comment || null }),
    });
    return r.json() as Promise<AlertDismissResult>;
  },
  closeIssueDup: async (n: number, canonical: number | undefined, dryRun: boolean, comment?: string) => {
    const r = await fetch(`/api/execute/issue/${n}/close-dup?dry_run=${dryRun}`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ canonical, comment }),
    });
    return r.json() as Promise<IssueExecResult>;
  },
  closeIssueFixed: async (n: number, fixedBy: number, dryRun: boolean, comment?: string) => {
    const r = await fetch(`/api/execute/issue/${n}/close-fixed?dry_run=${dryRun}`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ fixed_by: fixedBy, comment }),
    });
    return r.json() as Promise<IssueExecResult>;
  },
  closeIssue: async (
    n: number,
    body: { disposition: IssueDisposition; comment: string; fixed_by?: number; canonical?: number },
    dryRun: boolean,
  ) => {
    const r = await fetch(`/api/execute/issue/${n}/close?dry_run=${dryRun}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    return r.json() as Promise<IssueExecResult>;
  },
  // Results stream in the order the closes finish. Every item gets exactly one:
  // an issue the server never answered for reads as an error.
  closeIssues: async (items: IssueCloseItem[], dryRun: boolean, onResult: (r: IssueExecResult) => void) => {
    const pending = new Set(items.map((i) => i.issue));
    let detail = "no result from the server";
    try {
      await postSse("/api/execute/issues/close", { items, dry_run: dryRun }, (ev, data) => {
        if (ev === "error") detail = data;
        if (ev !== "result") return;
        const r = JSON.parse(data) as IssueExecResult;
        pending.delete(r.issue);
        onResult(r);
      });
    } catch (e) {
      detail = String(e);
    }
    for (const issue of pending) onResult({ issue, action: "CLOSE_ISSUE", status: "error", detail });
  },
  commentIssue: async (n: number, comment: string, dryRun: boolean) => {
    const r = await fetch(`/api/execute/issue/${n}/comment?dry_run=${dryRun}`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ comment }),
    });
    return r.json() as Promise<IssueExecResult>;
  },
  featureRequests: () => get<{ items: FeatureRequestItem[]; count: number }>("/api/issues/features"),
  featureMockup: (n: number) => get<{ html: string }>(`/api/issues/${n}/feature-mockup`),
  featureDecision: (n: number, decision: "implement" | "decline" | "reopen", guidance?: string) =>
    postJson(`/api/issues/${n}/feature-decision`, { decision, guidance }),
  reopenIssue: async (n: number, dryRun: boolean) => {
    const r = await fetch(`/api/reopen/issue/${n}?dry_run=${dryRun}`, { method: "POST" });
    return r.json() as Promise<IssueExecResult>;
  },
  cluster: (id: number) => get<ClusterDetail>(`/api/clusters/${id}`),
  pr: (n: number) => get<PRDetail>(`/api/prs/${n}`),
  /** The PR's preserved threat evidence, newest first (metadata only). */
  prEvidence: (n: number) => get<{ items: ThreatEvidence[] }>(`/api/prs/${n}/evidence`),
  /** Where one capture downloads as a zip of inert text files. */
  prEvidenceBundleUrl: (n: number, id: number): string => `/api/prs/${n}/evidence/${id}/bundle.zip`,
  prHistory: (n: number) => get<{ items: PRTimelineItem[] }>(`/api/prs/${n}/history`),
  prReviews: (n: number) => get<{ reviews: ReviewsDetail }>(`/api/prs/${n}/reviews`),
  suggestForAction: (n: number, disposition: string) =>
    get<Suggestion>(`/api/suggest/pr/${n}?disposition=${encodeURIComponent(disposition)}`),
  defaultComment: (action: string, canonical?: number) => {
    const qs = new URLSearchParams({ action });
    if (canonical) qs.set("canonical", String(canonical));
    return get<{ comment: string }>(`/api/default-comment?${qs}`);
  },
  refreshLive: async (prs?: number[]) => {
    const r = await fetch("/api/live/refresh", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(prs ? { prs } : {}),
    });
    return r.json() as Promise<{
      attempted: number;
      checked: number;
      changed: number;
      prs: number[];
      failed: number[];
      complete: boolean;
      fetched_at: string | null;
    }>;
  },
  liveStatus: () => get<{ fetched_at: string | null }>("/api/live/status"),
  scanResponses: async (prs?: number[]) => {
    const r = await fetch("/api/responses/scan", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(prs ? { prs } : {}),
    });
    return r.json() as Promise<{ checked: number; with_response: number; prs: number[]; failed: number[] }>;
  },

  // Mark PR `n`'s current response signal as seen (#537) — for every operator,
  // until a newer response supersedes it.
  ackResponse: async (n: number) => {
    const r = await fetch(`/api/responses/${n}/ack`, { method: "POST" });
    return r.json() as Promise<{ pr: number; ack: PRResponseAck }>;
  },
  freshness: async (prs: number[]): Promise<{ items: FreshnessItem[] }> => {
    const r = await fetch("/api/freshness", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ prs }),
    });
    return r.json();
  },
  queryPrs: async (spec: FilterSpec, opts: { sort?: string; direction?: string; offset?: number; limit?: number } = {}): Promise<QueryResult> => {
    const url = "/api/prs/query";
    let r: Response;
    try {
      r = await fetch(url, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ spec, ...opts }),
      });
    } catch (e) {
      markReachable(false); // never reached the server (connection refused / DNS)
      throw e;
    }
    if (isProxyDown(r.status)) { markReachable(false); throw new Error(`${url} → ${r.status}`); }
    markReachable(true); // server answered, even if with an app-level error below
    if (!r.ok) throw new Error(`${url} → ${r.status}`);
    return r.json();
  },

  // Match totals for a batch of filter specs, one total per spec in order —
  // backs the Home screen's cards, so a card's count always agrees with the
  // Explorer result set its link opens. While the backend snapshot is still
  // cold-loading, counts is null and loading is true; the caller polls.
  prCounts: async (specs: FilterSpec[]): Promise<{ counts: number[] | null; loading?: boolean }> => {
    const url = "/api/prs/counts";
    const r = await fetch(url, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ specs }),
    });
    if (!r.ok) throw new Error(`${url} → ${r.status}`);
    return r.json();
  },

  searchPrs: (query: string) =>
    fetch("/api/prs/search", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ query }),
    }).then((r) => r.json() as Promise<{ spec: FilterSpec; note: string }>),

  // Agentic Deep Search: judge `numbers` against `query`, streaming progress;
  // resolves with the final matched set.
  deepSearch: async (
    kind: DeepKind, query: string, numbers: number[], onProgress: (p: DeepProgress) => void,
  ): Promise<DeepResult> => {
    let result: DeepResult = { matches: [], total: 0, capped: false, judged: 0, from_cache: 0 };
    await postSse(`/api/${kind}/deep-search`, { query, [kind]: numbers }, (ev, data) => {
      if (ev === "progress") onProgress(JSON.parse(data) as DeepProgress);
      else if (ev === "result") result = JSON.parse(data) as DeepResult;
    });
    return result;
  },

  executeBulk: (
    body: { prs: number[]; action: string; comment?: string;
            comments?: Record<number, string>; canonical?: number;
            method?: string; reason?: string; tags?: string[]; reviewer?: string; dry_run: boolean },
    onResult: (r: BulkResult) => void,
    onDone: (summary: Record<string, number>) => void,
  ) => postSse("/api/execute/bulk", body, (ev, data) => {
    if (ev === "result") onResult(JSON.parse(data) as BulkResult);
    else if (ev === "done") onDone(JSON.parse(data).summary as Record<string, number>);
  }),

  executeCluster: (
    items: Array<{ pr: number; action: string; comment?: string; reason?: string;
                   canonical?: number; method?: string; upstream_pr?: number;
                   upstream_commit?: string; upstream_date?: string; tags?: string[] }>,
    dryRun: boolean,
    onResult: (r: ExecResult) => void,
    onDone: (summary: Record<string, number>, aborted?: string | null) => void,
  ) => postSse("/api/execute/cluster", { items, dry_run: dryRun }, (ev, data) => {
    if (ev === "result") onResult(JSON.parse(data) as ExecResult);
    else if (ev === "done") {
      const d = JSON.parse(data) as { summary: Record<string, number>; aborted?: string | null };
      onDone(d.summary, d.aborted);
    }
  }),
  diff: async (n: number): Promise<DiffResult> => {
    const r = await fetch(`/api/prs/${n}/diff`, { cache: "no-store" });
    if (!r.ok) return { diff: "", error: `HTTP ${r.status}`, note: null, file_count: 0, truncated: false, source: "" };
    return r.json();
  },
  jobSpecs: () => get<{ specs: JobSpec[] }>("/api/jobs/specs", { urgent: true }),
  jobRuntimes: () => get<{ runtimes: Record<string, JobRuntime> }>("/api/jobs/runtimes"),
  jobsList: () => get<{ jobs: JobRec[] }>("/api/jobs", { urgent: true }),
  stopJob: (id: number) => postJson<JobRec>(`/api/jobs/${id}/stop`, {}),
  identities: () => get<IdentitiesResult>("/api/identities"),
  trustLadder: () => get<TrustLadder>("/api/policy/trust-ladder"),
  reviewerPolicy: () => get<ReviewerPolicy>("/api/policy/reviewers"),
  laneResults: (days: number) => get<LaneResults>(`/api/results?days=${days}`),
  // "Retry live mode" — re-probes whether this machine can mint a bot
  // token, since the backend only probes once and caches the result for its
  // whole lifetime otherwise (see /api/identities/refresh).
  refreshIdentities: async (): Promise<IdentitiesResult> => {
    const r = await fetch("/api/identities/refresh", { method: "POST" });
    return r.json();
  },
  executePr: async (n: number, action: CloseActionBody, dryRun: boolean) => {
    const r = await fetch(`/api/execute/pr/${n}?dry_run=${dryRun}`, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(action),
    });
    return r.json() as Promise<ExecResult>;
  },
  reopenPr: async (n: number, dryRun: boolean) => {
    const r = await fetch(`/api/reopen/pr/${n}?dry_run=${dryRun}`, { method: "POST" });
    return r.json() as Promise<ExecResult>;
  },
  runState: async (prs: number[]): Promise<{ states: Record<number, RunState> }> => {
    const r = await fetch("/api/actions/run-state", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ prs }),
    });
    return r.json();
  },
  submitReview: async (n: number, event: string, body: string, dryRun: boolean, reason?: string,
                       tags?: string[], overrideStale?: boolean) => {
    const r = await fetch(`/api/review/pr/${n}?dry_run=${dryRun}`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ event, body, reason, tags, override_stale: overrideStale }),
    });
    return r.json() as Promise<ExecResult>;
  },
  autonomousFeed: (limit = 50) =>
    get<{ items: AutonomousItem[] }>(`/api/activity/autonomous?limit=${limit}`),
  activityProgress: (scope: ActivityScopeParams = {}) =>
    get<ActivityProgress>(`/api/activity/progress?${activitySearch(scope)}`),
  activityIssueProgress: (scope: Pick<ActivityScopeParams, "operator"> = {}) =>
    get<IssueActivityProgress>(`/api/activity/issue-progress?${activitySearch(scope)}`),
  activityFirehose: (days = 30, allTime = false, scope: ActivityScopeParams = {}) => {
    const qs = activitySearch(scope, { days: String(days) });
    if (allTime) qs.set("all_time", "true");
    return get<FirehoseStats>(`/api/activity/firehose?${qs}`);
  },
  machines: () => get<MachinesRoster>("/api/machines"),
  machinesActivity: () => get<ActivityView>("/api/machines/activity"),
  controlOverview: (fresh = false) =>
    get<ControlOverview>(`/api/control/overview${fresh ? "?fresh=true" : ""}`),
  standDown: (host: string, note?: string) =>
    postJson<{ stood_down: boolean }>(`/api/machines/${encodeURIComponent(host)}/stand-down`, { note: note ?? null }),
  pauseLane: (lane: string, host: string) =>
    postJson<unknown>(`/api/worker/lanes/${encodeURIComponent(lane)}/pause`, { host }),
  resumeLane: (lane: string, host: string) =>
    postJson<unknown>(`/api/worker/lanes/${encodeURIComponent(lane)}/resume`, { host }),
  queueTop: (kind: "verify" | "fix" | "issue-fix", n: number) =>
    postJson<{ priority: number }>(kind === "issue-fix" ? `/api/issues/${n}/fix/top` : `/api/${kind}/queue/${n}/top`, {}),
  workerLog: (after: number | null, file: string | null) =>
    get<{ lines: string[]; offset: number; file: string | null; exists: boolean; skipped: boolean }>(
      `/api/worker/log${after == null || file == null ? "" : `?after=${after}&file=${encodeURIComponent(file)}`}`),
  standUp: (host: string) =>
    postJson<{ cleared: boolean }>(`/api/machines/${encodeURIComponent(host)}/stand-up`, {}),
  capacity: () => get<CapacityState>("/api/capacity"),
  /** Save this machine's own AI account's policy; resolves to that account. */
  saveCapacityPolicy: (policy: CapacityPolicy) =>
    putJson<CapacityAccount>("/api/capacity/policy", policy),
  prAuthors: () => get<{ authors: Array<{ login: string; pr_count: number }> }>("/api/activity/pr-authors"),
  activityPeople: () => get<{ people: ActivityPerson[] }>("/api/activity/people"),
  activitySummary: (p: { group_by?: string; since?: string; until?: string; identity?: string; operator?: string; pr_author?: string; include_dry_run?: boolean } = {}) => {
    const qs = new URLSearchParams();
    for (const [k, v] of Object.entries(p)) if (v !== undefined && v !== "") qs.set(k, String(v));
    return get<ActivitySummary>(`/api/activity/summary?${qs}`);
  },
  trainingStats: () => get<{ count: number; with_reason: number; decisions: Record<string, number> }>("/api/training/stats"),
  capabilities: () => get<{
    login: string | null;
    merge_upstream: boolean;
    reviewers: ReviewerCap[];
    store_schema: { code_version: number; store_version: number | null; write_block: string | null } | null;
    write_block: string | null;
  }>("/api/capabilities"),
  instance: () => get<{ branch: string | null; worktree: string | null }>("/api/instance"),
  meta: () => get<RepoMeta>("/api/meta", { urgent: true }),
  mergePr: async (n: number, dryRun: boolean, method = "squash", reason?: string,
                  compileReason?: string) => {
    const q = (reason ? `&reason=${encodeURIComponent(reason)}` : "")
      + (compileReason ? `&compile_reason=${encodeURIComponent(compileReason)}` : "");
    const r = await fetch(`/api/merge/pr/${n}?dry_run=${dryRun}&method=${method}${q}`, { method: "POST" });
    return r.json() as Promise<ExecResult>;
  },
  mergeProgress: (n: number) => get<MergeProgress>(`/api/merge/pr/${n}/progress`),
  commentLine: async (n: number, file: string, line: number, body: string, dryRun: boolean,
                      overrideStale?: boolean) => {
    const r = await fetch(`/api/comment/pr/${n}?dry_run=${dryRun}`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ file, line, body, override_stale: overrideStale }),
    });
    return r.json() as Promise<ExecResult>;
  },
  approveStage: (n: number, stage: string, headSha: string, reason: string) =>
    postJson<{ ok: boolean }>(`/api/prs/${n}/approve`, { stage, head_sha: headSha, reason }),
  clearSecretLeak: (n: number, headSha: string) =>
    postJson<{ ok: boolean }>(`/api/prs/${n}/threat/clear-secret`, { head_sha: headSha }),
  retriggerReview: async (n: number, reviewer: string, dryRun: boolean) => {
    const r = await fetch(`/api/reviews/${encodeURIComponent(reviewer)}/retrigger/pr/${n}?dry_run=${dryRun}`, { method: "POST" });
    return r.json() as Promise<ExecResult>;
  },
  postDesignFindings: async (n: number, dryRun: boolean) => {
    const r = await fetch(`/api/reviews/design/comment/pr/${n}?dry_run=${dryRun}`, { method: "POST" });
    return r.json() as Promise<ExecResult>;
  },
  queueVerify: async (n: number) => {
    const r = await fetch(`/api/prs/${n}/verify/queue`, { method: "POST" });
    const body = (await r.json().catch(() => null)) as { detail?: string; pr?: number; status?: string } | null;
    if (!r.ok) throw new Error(body?.detail ?? `queue verification → ${r.status}`);
    return body as { pr: number; status: string };
  },
  dequeueVerify: async (n: number) => {
    const r = await fetch(`/api/prs/${n}/verify/dequeue`, { method: "POST" });
    const body = (await r.json().catch(() => null)) as { detail?: string; pr?: number; status?: string } | null;
    if (!r.ok) throw new Error(body?.detail ?? `cancel verification → ${r.status}`);
    return body as { pr: number; status: string };
  },
  verifyRunner: () => get<VerifyRunner>("/api/verify/runner"),
  prStatus: (n: number) => get<PRStatus>(`/api/prs/${n}/status`),
  prNextStep: (n: number) => get<NextStep | null>(`/api/prs/${n}/status/next`),
  queueFix: async (n: number, action: FixAction, guidance?: string) => {
    const r = await fetch(`/api/prs/${n}/fix/queue?action=${action}`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(guidance ? { guidance } : {}),
    });
    const body = (await r.json().catch(() => null)) as { detail?: string; pr?: number; status?: string } | null;
    if (!r.ok) throw new Error(body?.detail ?? `queue ${action} → ${r.status}`);
    return body as { pr: number; action: FixAction; status: string };
  },
  dequeueFix: async (n: number) => {
    const r = await fetch(`/api/prs/${n}/fix/dequeue`, { method: "POST" });
    const body = (await r.json().catch(() => null)) as { detail?: string; pr?: number; status?: string } | null;
    if (!r.ok) throw new Error(body?.detail ?? `cancel autofix → ${r.status}`);
    return body as { pr: number; status: string };
  },
  approveFix: async (n: number, dryRun: boolean) => {
    const r = await fetch(`/api/prs/${n}/fix/approve?dry_run=${dryRun}`, { method: "POST" });
    const body = (await r.json().catch(() => null)) as
      { detail?: string; pr?: number; status?: string; action?: string; identity?: string } | null;
    if (!r.ok) throw new Error(body?.detail ?? `approve autofix → ${r.status}`);
    return body as { pr: number; status: string; action?: string; detail?: string; identity?: string };
  },
  fixRunner: () => get<FixRunner>("/api/fix/runner"),
  fixQueue: (days = 7, allTime = false, limit = 100) => {
    const qs = new URLSearchParams({ days: String(days), limit: String(limit) });
    if (allTime) qs.set("all_time", "true");
    return get<FixQueue>(`/api/fix/queue?${qs}`);
  },
  workStatus: () => get<WorkStatus>("/api/status/now"),

  systemHealth: () => get<SystemHealth>("/api/system-health"),
  threats: () => get<ThreatDetail>("/api/threats"),
  /** Reopen a tripped worker lane by the operator's say-so. */
  workerHealthResume: async (host: string, lane: string): Promise<void> => {
    const r = await fetch("/api/worker/health/resume", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ host, lane }),
    });
    if (!r.ok) {
      const problem = await r.json().catch(() => ({ detail: `${r.status}` }));
      throw new Error(problem.detail ?? `${r.status}`);
    }
  },
  autohunt: (days = 7, allTime = false, limit = 100) => {
    const qs = new URLSearchParams({ days: String(days), limit: String(limit) });
    if (allTime) qs.set("all_time", "true");
    return get<Autohunt>(`/api/autohunt?${qs}`);
  },
  verifyQueue: (days = 7, allTime = false, limit = 100) => {
    const qs = new URLSearchParams({ days: String(days), limit: String(limit) });
    if (allTime) qs.set("all_time", "true");
    return get<VerifyQueue>(`/api/verify/queue?${qs}`);
  },
  activity: (limit = 200) => get<{ items: ActivityItem[] }>(`/api/activity?limit=${limit}`),
  actionItems: (params: { status?: string; kind?: string; limit?: number; offset?: number } = {}) => {
    const qs = new URLSearchParams();
    for (const [k, v] of Object.entries(params)) if (v) qs.set(k, String(v));
    return get<{ items: ActionItem[]; counts: Record<string, number>; total: number }>(`/api/action-items?${qs}`);
  },
  setActionItemStatus: async (id: string, status: string) => {
    const r = await fetch(`/api/action-items/${encodeURIComponent(id)}/status`, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ status }),
    });
    return r.json() as Promise<ActionItem>;
  },
  pipelineStatus: () => get<PipelineStatus>("/api/pipeline/status"),
  suggestedActions: (view: SuggestedActionView) =>
    get<{ items: SuggestedAction[] }>(`/api/actions/suggested?view=${view}`),
};

export type SuggestedActionView = "prs" | "issues" | "alerts" | "all";

/** One Control-tab job worth running now, surfaced on the view whose data it
 * feeds; `count` is the default batch size for jobs that take one. */
export interface SuggestedAction {
  kind: string;
  title: string;
  reason: string;
  last_run: string | null;
  count: number | null;
  estimate_seconds: number | null;
}

interface PipelinePhase {
  phase: string;
  label: string;
  last_run: string | null;
}

/** One per-PR fact's freshness split: stamped against the PR's present head
 * (current), stamped before a later push (stale), or never stamped. */
interface SectionCoverage {
  current: number;
  stale: number;
  never: number;
}

/** A phase whose job reaches some pending PRs only after an earlier phase
 * runs; `blocked` counts those. */
interface GatedCoverage extends SectionCoverage {
  blocked: number;
}

/** Threat-scan coverage: the freshness split plus how many open PRs, scanned
 * or not, have no current-head diff in this machine's cache — the diffs a scan
 * run here fetches first. A fetch-workload hint, not a coverage boundary. */
interface ThreatCoverage extends SectionCoverage {
  diff_uncached_here: number;
}

/** Phase coverage over the open PRs — the population every phase acts on.
 * `total` is that open count; `tracked` is the whole store, closed and merged
 * included. Clustering, analysis and security review leave out the `exempt`
 * dependency bumps. */
interface PipelineCoverage {
  tracked: number;
  total: number;
  exempt: number;
  cluster: GatedCoverage;
  analysis: GatedCoverage;
  security: SectionCoverage;
  threat: ThreatCoverage;
}

interface IssueCoverage {
  total: number;
  open: number;
  analyzed: number;
  pending_analysis: number;
}

/** Rough durations (seconds) from recent history: the Ingest job's typical
 *  run, a whole threat scan (projected onto this machine's open PRs and the
 *  diffs it fetches), per unit for the rest; null where the history holds
 *  nothing to project from. */
interface PipelineEstimates {
  ingest_seconds: number | null;
  threat_scan_seconds: number | null;
  analyze_clusters_seconds_per_cluster: number | null;
  issue_analyze_seconds_per_issue: number | null;
}

export interface PipelineStatus {
  phases: PipelinePhase[];
  coverage: PipelineCoverage;
  issue_coverage: IssueCoverage;
  estimates: PipelineEstimates;
}

export interface ActivityItem {
  at: string; kind: string; pr?: number; issue?: number; action?: string; status?: string;
  detail?: string; dry_run?: boolean; identity?: string; operator?: string;
  operator_email?: string; machine?: string; cluster?: number;
  cluster_id?: string | null; approved_count?: number; by?: string; reason?: string;
}

/** One "Done on its own" feed row: a landed upstream action no person
 *  approved, with the undo the app can offer (null = none). */
export interface AutonomousItem {
  at: string | null;
  kind: string;
  action?: string | null;
  verb: string;  // the human verb phrase ("rebased", "re-triggered Greptile")
  pr?: number | null;
  issue?: number | null;
  identity?: string | null;
  detail?: string | null;
  undo: "reopen-pr" | "reopen-issue" | null;
}

export interface ActivityProgress {
  open_total: number; universe: number; actioned: number; remaining: number;
  merged: number; closed: number; by_reason: Record<string, number>; pct: number;
}

export interface IssueActivityProgress {
  open_total: number; universe: number; actioned: number; remaining: number;
  closed: number; by_reason: Record<string, number>; pct: number;
}

export interface ActivityBucket { key: string; total: number; [k: string]: number | string }
export interface ActivitySummary {
  range: { since: string | null; until: string | null };
  group_by: string;
  totals: Record<string, number>;
  buckets: ActivityBucket[];
}

export interface FirehoseStats {
  days: string[];
  pr_incoming: number[];
  pr_closed: number[];
  pr_merged: number[];
  pr_reopened: number[];
  iss_incoming: number[];
  iss_closed: number[];
  // Open items at the end of each day.
  pr_open: number[];
  iss_open: number[];
  totals: {
    pr_incoming_7d: number;
    pr_closed_7d: number;
    pr_merged_7d: number;
    pr_reopened_7d: number;
    iss_incoming_7d: number;
    iss_closed_7d: number;
    pr_incoming_nd: number;
    pr_closed_nd: number;
    pr_merged_nd: number;
    pr_reopened_nd: number;
    iss_incoming_nd: number;
    iss_closed_nd: number;
  };
  author_returns: AuthorReturn[];
  iss_action_counts: Record<string, number>;
  // When each corpus was last refreshed from upstream — days after these
  // stamps carry no ingested data and render hatched, not as zero.
  ingest_as_of: string | null;
  issue_ingest_as_of: string | null;
}

export interface ActivityPerson {
  display: string;
  login: string;
  is_operator: boolean;
  pr_count: number;
}

export interface ActionItem {
  id: string; kind: string; pr: number; summary: string; evidence: string;
  detail: string; status: string; created: string;
  // rotate-secret only: the evidence reads as a test fixture, not a live leak
  fixture?: boolean;
  pr_title?: string | null; pr_url?: string | null; pr_author?: string | null;
  pr_summary?: string | null;
}

export interface Identity { id: string; label: string; available: boolean; note: string | null }
/** The contributor-push user — the second write identity, pushing to PR head
 *  branches over its SSH key — with whether this deployment holds it. */
export interface PushIdentityInfo { login: string | null; available: boolean }
export interface IdentitiesResult {
  identities: Identity[]; live_possible: boolean; live_error: string | null;
  push: PushIdentityInfo;
}

/** `hits` of `n` judged events; `rate` reads 0 with no evidence. */
export interface TrustRate { hits: number; n: number; rate: number }
/** One action type's earned rung and the live rates that earned it. */
export interface TrustType {
  id: string; rung: string; agreement: TrustRate; reversal: TrustRate;
}
/** What a type's window must show to sit at (or above) one rung. */
export interface TrustBar { min_decisions: number; min_agreement: number; max_reversal: number }
/** The trust ladder: every autonomous action type's rung and live rates,
 *  with the bars they are held to — derived on read, never stored. */
export interface TrustLadder {
  rungs: string[]; window: number;
  bars: Record<string, TrustBar>;
  types: TrustType[];
}
// `status: "stale"` is a refusal the operator can confirm past: the write quotes
// facts the author has moved beyond, and `stale` names the drift.
/** A live merge this app process is running and the step it has reached. */
export interface MergeProgress {
  running: boolean; pr?: number; head_sha?: string | null;
  started_at?: string; step?: string; step_at?: string;
}

export interface ExecResult {
  pr: number; action: string; status: string; detail: string; forced?: boolean; stale?: StaleBlock;
  /** A merge the compile preflight blocked without a verdict on the PR: a reason clears it. */
  compile_waivable?: boolean;
}

/** One stored diff of a threat-evidence capture. */
export interface ThreatEvidenceArtifact {
  bytes: number; sha256: string; source?: string | null;
  complete?: boolean; truncated?: boolean; before_sha?: string | null;
  /** For the prior diff: how its head was found. */
  found_by?: "force-push" | "diff-cache";
}
export interface ThreatEvidenceForcePush {
  at: string | null; actor: string | null; before: string | null; after: string | null;
}
/** One threat-evidence capture of a head the threat scan flagged malicious
 *  (`threat_evidence.summary`): no diff bytes, no payload text. */
export interface ThreatEvidence {
  id: number; pr: number; head_sha: string; author: string | null;
  captured_at: string; complete: boolean; captured_by: string | null; machine: string | null;
  artifacts: { diff: ThreatEvidenceArtifact | null; prior: ThreatEvidenceArtifact | null };
  force_pushes: ThreatEvidenceForcePush[];
  signatures: string[]; errors: string[];
}

/** The Prospector activity-log event behind a timeline entry. */
export interface PRHistoryVia {
  verb: string;                // "re-triggered Greptile", "rebased", …
  operator: string | null;     // the person who initiated it
  initiator: string | null;    // "worker" when the automation acted on its own
  reason: string | null;       // a close's reason
  detail: string | null;
}

/** One event in a PR's timeline — a comment, review (an automated reviewer's
 *  is `bot_review` with its `reviewer` id and, for Greptile, the parsed
 *  `score`), commit, state event, or `prospector_action` (an activity event
 *  GitHub shows no entry for). `via` is set when Prospector made it. */
export interface PRHistoryItem {
  kind: "comment" | "review" | "bot_review" | "commit" | "reopened" | "closed" | "merged"
    | "force_push" | "renamed" | "prospector_action";
  at: string;
  actor: string | null;
  summary: string | null;
  url: string | null;
  state: string | null;
  reviewer: string | null;
  score: number | null;
  sha: string | null;
  via: PRHistoryVia | null;
}

/** What the pipeline concluded about one commit (pr_history.CommitSummary). */
export interface PRCommitSummary {
  kind: "prospector";
  sha: string;
  head: boolean;
  facts: { label: string; tone: "pass" | "warn" | "fail" | "na" }[];
  unrecorded: string[];  // stages with no per-commit record of this older commit
}

export type PRTimelineItem = PRHistoryItem | PRCommitSummary;

/** The latest landed live action on a PR, from the activity log (#10). */
export interface RunState {
  kind: string; status: string; at: string;
  action?: string | null; reason?: string | null;
  done: boolean; undoable: boolean;
}

export interface JobSpec {
  kind: string;
  label: string;
  /** One sentence on what the job does. */
  detail: string;
  /** Whether the job runs headless agents (costs tokens); false = deterministic. */
  agentic: boolean;
  needs_cluster: boolean;
  needs_pr?: boolean;
  needs_count?: boolean;
  /** For a count job: the count offered first, and what it counts. */
  count_default: number | null;
  count_noun: string | null;
}
/** A job kind's history, from /api/jobs/runtimes — absent for a kind with none. */
export interface JobRuntime {
  /** When the job's ledger phases last ran; null for jobs with no ledger row. */
  last_run: string | null;
  /** Typical whole-run duration — this machine's recent successful runs of the
   *  job, else its ledger phases' history — or null. */
  typical_seconds: number | null;
  /** For a count job timed from its own runs: the count its typical run was given. */
  typical_count: number | null;
  /** This machine's newest run of the job and when it ended, when it failed since `last_run`. */
  failed_job?: number;
  failed_at?: string;
}
export type JobStatus = "queued" | "running" | "done" | "failed";
export interface JobRec { id: number; kind: string; cluster: number | null; pr?: number | null; count?: number | null; status: JobStatus; label: string; started: string; finished: string | null; returncode: number | null }
