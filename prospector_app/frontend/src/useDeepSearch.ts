import { useMemo, useState } from "react";
import { api, type DeepKind, type DeepProgress, type DeepResult } from "./api";

export type DeepOverlay = { query: string; result: DeepResult };

/** A Deep Search overlay over a table: `ids` is the matched set to filter the
 *  table by (null when no overlay), `run` judges `candidates` and resolves
 *  whether it produced a new overlay. */
export function useDeepSearch(kind: DeepKind) {
  const [deep, setDeep] = useState<DeepOverlay | null>(null);
  const [busy, setBusy] = useState(false);
  const [progress, setProgress] = useState<DeepProgress | null>(null);
  const run = async (query: string, candidates: number[]): Promise<boolean> => {
    if (!query.trim() || busy || !candidates.length) return false;
    setBusy(true);
    setProgress({ done: 0, total: candidates.length });
    try {
      setDeep({ query, result: await api.deepSearch(kind, query, candidates, setProgress) });
      return true;
    } finally {
      setBusy(false);
      setProgress(null);
    }
  };
  const ids = useMemo(() => deep ? deep.result.matches.map((m) => m.number) : null, [deep]);
  const reasons = useMemo(
    () => new Map((deep?.result.matches ?? []).map((m) => [m.number, m.reason])), [deep]);
  return { deep, clear: () => setDeep(null), busy, progress, run, ids, reasons };
}
