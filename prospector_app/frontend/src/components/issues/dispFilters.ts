import type { IssueTriageDisposition } from "../../api";

const LABEL: Partial<Record<IssueTriageDisposition, string>> = {
  "close-stale": "obsolete", "close-disputed": "author replied",
};

export function dispositionLabel(d: IssueTriageDisposition): string {
  return LABEL[d] ?? d;
}

/** The table's disposition filters. "" is every issue, and "none" the
 *  unanalyzed ones (backend/issues.py DISPOSITION_FILTERS). */
export const DISP_FILTERS: { key: string; label: string; hint?: string }[] = [
  { key: "", label: "all" },
  { key: "link-pr", label: "link-pr" },
  { key: "close-dup", label: "close-dup" },
  { key: "close-fixed", label: "close-fixed" },
  { key: "likely-fixed", label: "likely-fixed", hint: "Find-fixed saw a probable fix it could not confirm. These also appear under their own verdict" },
  { key: "close-stale", label: dispositionLabel("close-stale"), hint: "A product change removed what the report is about" },
  { key: "request-changes", label: "request-changes" },
  { key: "request-repro", label: "request-repro" },
  { key: "needs-human", label: "needs-human" },
  { key: "close-disputed", label: dispositionLabel("close-disputed"), hint: "Closed issues whose author replied after Prospector closed them by itself" },
  { key: "none", label: "unanalyzed" },
];

/** The filters worth a button: those that match something, plus "all" and the
 *  one in use. Every filter shows until the counts load. */
export function shownDispFilters(counts: Record<string, number> | undefined, active: string): typeof DISP_FILTERS {
  return DISP_FILTERS.filter((f) => !counts || f.key === "" || f.key === active || counts[f.key] > 0);
}
