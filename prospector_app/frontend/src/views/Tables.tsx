import { useEffect, useState } from "react";
import { Link } from "react-router";
import { api, type TableSummary } from "../api";
import { formatCell, stringify } from "./tableCell";
import { SkeletonRows } from "../components/SkeletonRows";

const PREVIEW_COLS = 4;

export default function Tables() {
  const [tables, setTables] = useState<TableSummary[]>([]);
  const [err, setErr] = useState<string>();
  const [loading, setLoading] = useState(true);
  const [learn, setLearn] = useState<{ count: number; with_reason: number; decisions: Record<string, number> } | null>(null);

  useEffect(() => {
    let live = true;
    const timer = window.setTimeout(() => {
      api.tables(PREVIEW_COLS)
        .then((d) => { if (live) { setTables(d.tables); setErr(undefined); } })
        .catch((e) => { if (live) setErr(String(e)); })
        .finally(() => { if (live) setLoading(false); });
      api.trainingStats().then((d) => { if (live) setLearn(d); }).catch(() => {});
    }, 0);
    return () => { live = false; window.clearTimeout(timer); };
  }, []);

  if (err) return <div className="error">Failed to load tables: {err}</div>;
  if (loading) return (
    <SkeletonRows label="Loading tables…" />
  );

  return (
    <div className="tables-view">
      <div className="detail-head">
        <h1>🗄️ Tables</h1>
        <p className="muted">Every table in the triage store — row counts and a preview. Click a table to browse, sort, and filter its rows.</p>
      </div>
      <div className="tables-grid">
        {tables.map((t) => {
          const cols = t.columns.slice(0, PREVIEW_COLS);
          return (
            <div className="table-card" key={t.name}>
              <div className="table-card-head">
                <Link to={`/pipeline/data/${t.name}`} className="table-card-name">{t.name}</Link>
                <Link to={`/pipeline/data/${t.name}`} className="linkish table-card-count">{t.row_count.toLocaleString()} rows</Link>
              </div>
              {t.description && <p className="muted small table-card-desc">{t.description}</p>}
              {t.preview.length > 0 ? (
                <table className="grid compact table-card-preview">
                  <thead><tr>{cols.map((c) => <th key={c.name} className={c.json ? "col-json" : ""}>{c.name}</th>)}</tr></thead>
                  <tbody>
                    {t.preview.map((row, i) => (
                      <tr key={i}>
                        {cols.map((c) => (
                          <td key={c.name} className="muted small mono" title={stringify(row[c.name])}>{formatCell(row[c.name], 60)}</td>
                        ))}
                      </tr>
                    ))}
                  </tbody>
                </table>
              ) : <p className="muted small">empty</p>}
            </div>
          );
        })}
      </div>
      <div className="learn-box">
        🧠 <b>Decision capture for agent learning</b> — every review action records the PR's features
        (size, checks, safety, drift, author trust) + your decision + an optional private reason,
        to <code>training/decisions.jsonl</code>.
        {learn && <span className="muted small"> · {learn.count} decisions captured ({learn.with_reason} with a private reason)
          {Object.keys(learn.decisions).length > 0 && <> · {Object.entries(learn.decisions).map(([k, v]) => `${v} ${k}`).join(", ")}</>}</span>}
      </div>
    </div>
  );
}
