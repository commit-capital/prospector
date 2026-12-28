import { useState } from "react";
import type { DeepProgress } from "../../api";
import { term } from "../../glossary";
import type { DeepOverlay } from "../../useDeepSearch";
import { InfoTip } from "../InfoTip";

// The agentic search bar shared by the PR Explorer and the Issues table. "Ask"
// hands the text to `ask`, which applies its filters and returns a note to show;
// Deep search has an agent judge every row of the current result.
export function AgentSearchBar({ value, onTextChange, placeholder, unit, ask, onDeepSearch, deepBusy, deepProgress }: {
  value: string;
  onTextChange: (text: string) => void;
  placeholder: string;
  unit: string;
  ask: (query: string) => Promise<string>;
  onDeepSearch: (query: string) => void;
  deepBusy: boolean;
  deepProgress: DeepProgress | null;
}) {
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState("");
  const run = async () => {
    const q = value.trim();
    if (!q) return;
    setBusy(true);
    try { setNote(await ask(q)); } finally { setBusy(false); }
  };
  return (
    <div className="explorer-search">
      <div className="searchbar">
        <span className="mag">🔍</span>
        <input value={value} placeholder={placeholder}
          onChange={(e) => onTextChange(e.target.value)}
          onKeyDown={(e) => { if (e.key === "Enter") run(); }} />
        <button className="btn-primary sm" onClick={run} disabled={busy}
          title="Map your text to exact filters, instant and deterministic.">{busy ? "…" : "Ask ↵"}</button>
        <button className="btn-secondary sm" onClick={() => onDeepSearch(value)}
          disabled={deepBusy || busy || !value.trim()}
          title={`Have the agent read every ${unit} in the current result set and judge it against your text. Slower, costs tokens, and the matches are agent judgments, so they can vary between runs.`}>
          {deepBusy ? `Judging ${deepProgress?.done ?? 0}/${deepProgress?.total ?? "…"}…` : "🪄 Deep search"}
        </button>
      </div>
      {note && <div className="xlate">🪄 {note}</div>}
    </div>
  );
}

export function DeepSearchBanner({ deep, unit, onClear }: { deep: DeepOverlay; unit: string; onClear: () => void }) {
  const { query, result } = deep;
  return (
    <div className="deep-banner">
      <span className="deep-msg">
        🪄 Deep search <b>“{query}”</b> — <b>{result.matches.length}</b> matched of {result.total} judged
        {result.from_cache > 0 && <span className="muted small"> · {result.from_cache} reused</span>}
      </span>
      {result.capped && (
        <span className="chip chip-yellow sm" title={`Hit the ${result.total}-${unit} ceiling. Narrow with filters first to judge more.`}>capped</span>
      )}
      <InfoTip entry={term("deep-search")} cue={false}><span className="chip chip-blue sm">agent-judged</span></InfoTip>
      <button className="link-btn" onClick={onClear}>clear</button>
    </div>
  );
}

export function DeepReasonChip({ reason }: { reason: string | undefined }) {
  if (reason === undefined) return null;
  return (
    <InfoTip cue={false} focusable={false}
      entry={{ title: "Why Deep Search matched this", meaning: reason || "(the agent gave no reason)" }}>
      <span className="chip chip-blue sm">🪄 why</span>
    </InfoTip>
  );
}
