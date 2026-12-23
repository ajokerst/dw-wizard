import { useState } from "react";
import { api } from "../api";
import type { AppConfig, SampleTable, SourceInfo, TestReport, WizardState } from "../types";

/** Tables that get built: excluded ones (step 2) are not loaded, so need no samples. */
function builtTables(state: WizardState) {
  const kinds = Object.fromEntries((state.suggestions?.tables ?? []).map((t) => [t.key,
    state.kindOverrides[t.key] ?? t.kind]));
  return state.schema.tables.filter((t) => kinds[keyOf(t)] !== "exclude");
}

const keyOf = (t: { source: string; schema_name: string; name: string }) =>
  `${t.source}.${t.schema_name}.${t.name}`.toLowerCase();

export default function SampleStep({ state, update, config }: {
  state: WizardState; update: (p: Partial<WizardState>) => void; config: AppConfig | null;
}) {
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const sources = [...new Set(builtTables(state).map((t) => t.source))];
  const addSamples = (got: Record<string, SampleTable>) =>
    update({ samples: { ...state.samples, ...got }, report: null });
  const addSamples2 = (got: Record<string, SampleTable>) =>
    update({ samples2: { ...(state.samples2 ?? {}), ...got }, report: null });

  const run = async (label: string, fn: () => Promise<void>) => {
    setBusy(label); setError(null);
    try { await fn(); } catch (e) { setError((e as Error).message); } finally { setBusy(null); }
  };

  const loaded = builtTables(state).filter((t) => state.samples[keyOf(t)]).length;

  return (
    <section>
      <h1>5. Sample test</h1>
      <p className="muted">Load sample rows, then build bronze, silver and gold in a scratch DuckDB to see what the design does with real data. Sources are only read.</p>

      {sources.map((src) => (
        <SourceCard key={src} name={src} info={state.sources[src]} state={state} config={config} busy={busy}
          run={run} addSamples={addSamples} />
      ))}

      <div className="card">
        <div className="row between">
          <h2>Coverage: {loaded} of {builtTables(state).length} tables have sample rows</h2>
          <button className="ghost" disabled={loaded === 0} onClick={() => update({ samples: {}, report: null })}>Clear samples</button>
        </div>
        <div className="scroll">
          <table className="grid">
            <thead><tr><th>Table</th><th>Rows</th><th>From</th></tr></thead>
            <tbody>
              {builtTables(state).map((t) => {
                const s = state.samples[keyOf(t)];
                return (
                  <tr key={keyOf(t)} className={s ? "" : "dim-row"}>
                    <td>{t.source}.{t.name}</td><td>{s ? s.rows.length : "none"}</td><td>{s?.origin ?? ""}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
        <div className="row">
          <button className="primary" disabled={!!busy} onClick={() => run("test", async () => {
            update({ report: await api.test(state, state.checks.length > 0) });
          })}>Run test</button>
          {loaded < builtTables(state).length && <span className="muted small">Tables without rows still get built; they stay empty.</span>}
        </div>
      </div>

      <div className="card">
        <div className="row between">
          <h2>Second batch: {Object.keys(state.samples2 ?? {}).length} table(s) changed</h2>
          {Object.keys(state.samples2 ?? {}).length > 0 && (
            <button className="ghost" onClick={() => update({ samples2: {}, report: null })}>Clear second batch</button>
          )}
        </div>
        <p className="muted small">Optional. Upload a fresh full extract of any table whose rows changed
          since the first sample. Run test loads the first sample, replaces those tables and loads again,
          so SCD history (closed versions, previous values) shows in the report. Tables not uploaded keep
          their first sample rows.</p>
        <details>
          <summary className="small muted">Upload changed sample CSV per table</summary>
          <div className="uploads">
            {builtTables(state).map((t) => {
              const s2 = state.samples2?.[keyOf(t)];
              return (
                <label key={keyOf(t)} className="field">
                  <span>{t.name}{s2 ? ` (${s2.rows.length} rows)` : ""}</span>
                  <input type="file" accept=".csv" aria-label={`Changed sample CSV for ${t.name}`} disabled={!!busy}
                    onChange={(e) => { const f = e.target.files?.[0]; if (f) run(`reading changed ${f.name}`, async () => {
                      addSamples2({ [keyOf(t)]: await api.sampleCsv(f) });
                    }); e.target.value = ""; }} />
                </label>
              );
            })}
          </div>
        </details>
      </div>

      {busy && <p className="muted">Working: {busy}...</p>}
      {error && <p className="error">{error}</p>}
      {state.report && <Report report={state.report} />}
    </section>
  );
}

function SourceCard({ name, info, state, config, busy, run, addSamples }: {
  name: string; info: SourceInfo | undefined; state: WizardState; config: AppConfig | null; busy: string | null;
  run: (label: string, fn: () => Promise<void>) => void; addSamples: (g: Record<string, SampleTable>) => void;
}) {
  const tables = builtTables(state).filter((t) => t.source === name);
  const kind = info?.kind ?? "csv";
  const [password, setPassword] = useState("");
  const [rows, setRows] = useState<number>(config?.sample_rows ?? 100);
  const conn = info?.connection ?? {};
  const needsPassword = kind === "db" && ["sql", "entra_service_principal"].includes(String(conn.auth ?? "sql"))
    && conn.kind !== "duckdb";

  return (
    <div className="card">
      <div className="row between">
        <h2>{name}</h2>
        <span className="badge">{kind === "db" ? `live ${String(conn.kind ?? "")}` : kind === "json" ? "API / JSON" : kind === "demo" ? "demo" : kind === "file" ? "data file" : "CSV schema"}</span>
      </div>
      {kind === "db" && (
        <div className="form">
          <p className="muted small">Pulls the first N rows of each table with SELECT only (read-only session where the engine supports it). The password is used once and not stored.</p>
          <p className="small">{String(conn.server ?? conn.path ?? "")} {conn.database ? `/ ${String(conn.database)}` : ""} {conn.username ? `as ${String(conn.username)}` : ""}</p>
          {needsPassword && <label className="field"><span>Password</span>
            <input type="password" value={password} onChange={(e) => setPassword(e.target.value)} /></label>}
          <label className="field"><span>Rows per table</span>
            <input type="number" min={1} max={config?.sample_rows_max ?? 10000} value={rows}
              onChange={(e) => setRows(Number(e.target.value))} /></label>
          <button className="primary" disabled={!!busy} onClick={() => run(`pulling ${name}`, async () => {
            addSamples(await api.sampleLive({ ...conn, password: password || null },
              tables.map((t) => [t.schema_name, t.name] as [string, string]), rows));
          })}>Pull sample rows</button>
          <p className="muted small">Default {config?.sample_rows ?? 100} comes from config.toml (sample.rows).</p>
        </div>
      )}
      {kind === "json" && (
        <div className="row">
          <button className="primary" disabled={!!busy || info?.payload === undefined} onClick={() => run(`reading ${name} payload`, async () => {
            addSamples(await api.sampleJson(info?.entity ?? "data", info?.payload, name));
          })}>Use the pasted sample</button>
          {info?.payload === undefined
            ? <span className="muted small">Sample payloads are not stored in project files. Paste the JSON again in step 1 if you need sample rows.</span>
            : <span className="muted small">Rows come from the JSON you pasted in step 1.</span>}
        </div>
      )}
      {kind === "demo" && (
        <div className="row">
          <button className="primary" disabled={!!busy} onClick={() => run("loading demo data", async () => addSamples(await api.sampleData()))}>
            Load demo sample data</button>
          <span className="muted small">Includes a duplicate key, orphan codes, a negative amount and a bad date.</span>
        </div>
      )}
      {kind === "file" && <p className="muted small">{tables.every((t) => state.samples[keyOf(t)])
        ? "Rows from your data file are loaded." : "Rows are not kept in project files. Load the data file again in step 1, or upload a CSV per table here."}</p>}
      {(kind === "csv" || kind === "demo" || kind === "file") && (
        <details open={kind === "csv"}>
          <summary className="small muted">Upload one sample CSV per table (header row = column names)</summary>
          <div className="uploads">
            {tables.map((t) => (
              <label key={keyOf(t)} className="field">
                <span>{t.name}</span>
                <input type="file" accept=".csv" aria-label={`Sample CSV for ${t.name}`} disabled={!!busy}
                  onChange={(e) => { const f = e.target.files?.[0]; if (f) run(`reading ${f.name}`, async () => {
                    addSamples({ [keyOf(t)]: await api.sampleCsv(f) });
                  }); e.target.value = ""; }} />
              </label>
            ))}
          </div>
        </details>
      )}
    </div>
  );
}

export function Report({ report }: { report: TestReport }) {
  const failed = report.steps.filter((s) => !s.ok);
  const layers = ["bronze", "silver", "gold"];
  return (
    <div className="card report">
      <div className="row between">
        <h2>Test result</h2>
        <span className={`status ${report.ok ? "pass" : "fail"}`}>{report.ok ? "Passed" : "Needs attention"}</span>
      </div>
      <ul className="summary">{report.summary.map((s) => <li key={s}>{s}</li>)}</ul>
      {report.batch2_changes && Object.keys(report.batch2_changes).length > 0 && (
        <p className="note small">Second batch changed gold rows:{" "}
          {Object.entries(report.batch2_changes).map(([k, v]) => `${k} ${v > 0 ? "+" : ""}${v}`).join(", ")}
        </p>
      )}
      {failed.length > 0 && (<>
        <h3>Failed SQL steps</h3>
        {failed.map((s) => <p key={s.label} className="error small"><b>{s.label}</b>: {s.error}</p>)}
      </>)}
      {report.issues.length > 0 && (<>
        <h3>Findings</h3>
        {report.issues.map((i) => <p key={i} className="note">{i}</p>)}
      </>)}
      <h3>Rows by layer</h3>
      <div className="layers">
        {layers.map((l) => (
          <div key={l}>
            <div className="layer-h">{l}</div>
            {report.tables.filter((t) => t.layer === l).map((t) => (
              <div key={t.name} className="layer-row">
                <div className="row between"><code>{t.name.split(".")[1]}</code><b>{t.rows}</b></div>
                {t.notes.map((n) => <div key={n} className="muted small">{n}</div>)}
              </div>
            ))}
          </div>
        ))}
      </div>
      <h3>Gold previews</h3>
      {report.tables.filter((t) => t.layer === "gold" && t.preview.length > 0).map((t) => (
        <details key={t.name}>
          <summary className="small">{t.name} ({t.rows} rows)</summary>
          <div className="scroll">
            <table className="grid tiny">
              <thead><tr>{t.preview_columns.map((c) => <th key={c}>{c}</th>)}</tr></thead>
              <tbody>{t.preview.map((r, i) => <tr key={i}>{r.map((v, j) => <td key={j}>{v === null ? <span className="muted">null</span> : String(v)}</td>)}</tr>)}</tbody>
            </table>
          </div>
        </details>
      ))}
    </div>
  );
}
