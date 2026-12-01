import { useMemo, useRef, useState } from "react";
import { api, type DeepKind, type DeepProgress, type DeepResult } from "./api";

export type DeepOverlay = { query: string; result: DeepResult };

/** A Deep Search overlay over a table: `ids` is the matched set to filter the
 *  table by (null when no overlay), `run` judges `candidates` and resolves
 *  whether it produced a new overlay. A `clear` while a run is out drops that
 *  run's result, since it judged a result set the table no longer shows. */
export function useDeepSearch(kind: DeepKind) {
  const [deep, setDeep] = useState<DeepOverlay | null>(null);
  const [busy, setBusy] = useState(false);
  const [progress, setProgress] = useState<DeepProgress | null>(null);
  const generation = useRef(0);
  const run = async (query: string, candidates: number[]): Promise<boolean> => {
    if (!query.trim() || busy || !candidates.length) return false;
    const started = generation.current;
    setBusy(true);
    setProgress({ done: 0, total: candidates.length });
    try {
      const result = await api.deepSearch(kind, query, candidates, setProgress);
      if (generation.current !== started) return false;
      setDeep({ query, result });
      return true;
    } finally {
      setBusy(false);
      setProgress(null);
    }
  };
  const ids = useMemo(() => deep ? deep.result.matches.map((m) => m.number) : null, [deep]);
  const reasons = useMemo(
    () => new Map((deep?.result.matches ?? []).map((m) => [m.number, m.reason])), [deep]);
  const clear = () => { generation.current += 1; setDeep(null); };
  return { deep, clear, busy, progress, run, ids, reasons };
}
