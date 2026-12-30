import assert from "node:assert/strict";
import { test } from "node:test";
import { DISP_FILTERS, shownDispFilters } from "./dispFilters.ts";

const keys = (counts: Record<string, number> | undefined, active: string): string[] =>
  shownDispFilters(counts, active).map((f) => f.key);

test("a filter that matches nothing is hidden unless it is the one in use", () => {
  const counts = { "": 2, "link-pr": 2, "close-dup": 0 };
  assert.deepEqual(keys(counts, ""), ["", "link-pr"]);
  assert.deepEqual(keys(counts, "close-dup"), ["", "link-pr", "close-dup"]);
});

test("every filter shows until the counts load", () => {
  assert.equal(keys(undefined, "").length, DISP_FILTERS.length);
});

test("disposition filters preserve their labels and order", () => {
  assert.deepEqual(DISP_FILTERS.map((f) => f.label), [
    "all", "link-pr", "close-dup", "close-fixed", "likely-fixed", "obsolete",
    "request-changes", "request-repro", "needs-human", "author replied", "unanalyzed",
  ]);
});
