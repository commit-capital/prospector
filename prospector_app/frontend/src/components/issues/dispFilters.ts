import type { IssueTriageDisposition } from "../../api";

type Chip = { cls: string; hint: string; label?: string; filterHint?: string };
const LIKELY_FIXED = "The problem appears resolved on the default branch. Verify before closing.";

export const DISP_CHIP: Record<IssueTriageDisposition, Chip> = {
  "link-pr": { filterHint: "An open PR addresses this issue. Keep it open while the PR is pending.",
    cls: "chip-green", hint: "An open PR already addresses this issue. See its linked PRs" },
  "close-dup": { cls: "chip-purple", hint: "Duplicate of its cluster's canonical issue" },
  "close-fixed": { cls: "chip-blue", hint: "Already fixed by a merged PR, safe to close as fixed" },
  "likely-fixed": { cls: "chip-blue", hint: LIKELY_FIXED, filterHint: LIKELY_FIXED },
  "close-stale": { label: "obsolete", filterHint: "A product change removed what the report is about",
    cls: "chip-blue", hint: "Obsolete: a product change removed what this report is about. Review the evidence, then close it" },
  "request-changes": { cls: "chip-yellow", hint: "Below the report bar. The reporter was asked to fix the report" },
  "request-repro": { cls: "chip-yellow", hint: "Real but under-specified. Needs reporter info (see asks)" },
  "needs-human": { cls: "chip-muted", hint: "Ambiguous, a judgement call, or a feature request" },
  "close-disputed": { label: "author replied", filterHint: "Closed issues whose author replied after Prospector closed them by itself",
    cls: "chip-red", hint: "Prospector closed it by itself and its author has replied since. Reopen it or leave it closed" },
};

export const DISP_FILTERS: { key: string; label: string; hint?: string }[] = [
  { key: "", label: "all" },
  ...Object.entries(DISP_CHIP).map(([key, { label = key, filterHint: hint }]) => ({ key, label, hint })),
  { key: "none", label: "unanalyzed" },
];

/** The filters worth a button: those that match something, plus "all" and the
 *  one in use. Every filter shows until the counts load. */
export function shownDispFilters(counts: Record<string, number> | undefined, active: string): typeof DISP_FILTERS {
  return DISP_FILTERS.filter((f) => !counts || f.key === "" || f.key === active || counts[f.key] > 0);
}
