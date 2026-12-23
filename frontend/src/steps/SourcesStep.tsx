import { useRef, useState } from "react";
import { api } from "../api";
import DbForm from "../DbForm";
import type { SampleTable, Schema, SourceInfo, TypeReport, TypeSuggestion } from "../types";

type Tab = "csv" | "file" | "db" | "json";
const TAB_LABEL: Record<Tab, string> = {
  csv: "CSV schema file", file: "Data file", db: "Database", json: "API / JSON sample",
};
const tableKey = (t: { source: string; schema_name: string; name: string }) =>
  `${t.source}.${t.schema_name}.${t.name}`.toLowerCase();

function merge(a: Schema, b: Schema): Schema {
  const key = (t: { source: string; schema_name: string; name: string }) =>
    `${t.source}.${t.schema_name}.${t.name}`.toLowerCase();
  const incoming = new Set(b.tables.map(key));
  return {
    tables: [...a.tables.filter((t) => !incoming.has(key(t))), ...b.tables],
    notes: [...a.notes, ...b.notes],
  };
}

export default function SourcesStep({ schema, sources, samples, onSchema, onTypes }: {
  schema: Schema; sources: Record<string, SourceInfo>; samples: Record<string, SampleTable>;
  onSchema: (s: Schema, sources: Record<string, SourceInfo>, samples?: Record<string, SampleTable>) => void;
  onTypes: (s: Schema) => void;
}) {
  // Connections read in this visit, password included: memory only, gone when you leave.
  const conns = useRef<Record<string, Record<string, unknown>>>({});
  const [report, setReport] = useState<TypeReport | null>(null);
  const [tab, setTab] = useState<Tab>("csv");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [source, setSource] = useState("source1");

  // Remember how each source was loaded, so step 5 knows where sample rows come from.
  const run = async (fn: () => Promise<Schema>, info: SourceInfo) => {
    setBusy(true); setError(null);
    try {
      const got = await fn();
      const names = new Set(got.tables.map((t) => t.source));
      const next = { ...sources };
      names.forEach((n) => { next[n] = info; });
      onSchema(merge(schema, got), next);
    }
    catch (e) { setError((e as Error).message); }
    finally { setBusy(false); }
  };

  const readFile = async (f: File) => {
    setBusy(true); setError(null);
    try {
      const got = await api.dataFile(f, source);
      const had = sources[source]?.kind === "file" ? sources[source].files ?? {} : {};
      onSchema(merge(schema, got.schema), { ...sources, [source]: { kind: "file", files: { ...had, ...got.files } } }, got.samples);
      setReport(got.types);
    }
    catch (e) { setError((e as Error).message); }
    finally { setBusy(false); }
  };

  const checkTypes = async (name: string | null, full: boolean) => {
    setBusy(true); setError(null);
    try { setReport(await api.columnTypes(schema, name ? conns.current[name] : null, full, samples)); }
    catch (e) { setError((e as Error).message); }
    finally { setBusy(false); }
  };

  const setTypes = (picks: { table: string; column: string; type: string | null }[]) => {
    const want = new Map(picks.map((p) => [`${p.table}\u0001${p.column}`, p.type]));
    onTypes({ ...schema, tables: schema.tables.map((t) => ({ ...t, columns: t.columns.map((c) => {
      const type = want.get(`${t.source}.${t.schema_name}.${t.name}\u0001${c.name}`);
      if (type === undefined) return c;
      if (type === null) return { ...c, data_type: c.source_type ?? c.data_type, source_type: null };
      return { ...c, data_type: type, source_type: c.source_type ?? c.data_type };
    }) })) });
  };

  return (
    <section>
      <h1>1. Bronze sources</h1>
      <p className="muted">Bring in table schemas, or start from a data file. Add as many sources as you need. Sources are only read.</p>

      <div className="card">
        <div className="tabs" role="tablist">
          {(["csv", "file", "db", "json"] as Tab[]).map((t) => (
            <button key={t} role="tab" aria-selected={tab === t} className={tab === t ? "tab active" : "tab"} onClick={() => setTab(t)}>
              {TAB_LABEL[t]}
            </button>
          ))}
        </div>

        <label className="field">
          <span>Source name</span>
          <input value={source} onChange={(e) => setSource(e.target.value)} />
        </label>

        {tab === "csv" && (
          <div className="row">
            <input type="file" accept=".csv" disabled={busy} aria-label="Schema CSV file"
              onChange={(e) => { const f = e.target.files?.[0]; if (f) run(() => api.uploadCsv(f, source), { kind: "csv" }); }} />
            <button className="ghost" disabled={busy} onClick={() => run(api.sample, { kind: "demo" })}>Load sample schema</button>
          </div>
        )}
        {tab === "file" && (
          <div>
            <input type="file" accept=".csv,.tsv,.txt,.xlsx,.xlsm" disabled={busy} aria-label="Data file"
              onChange={(e) => { const f = e.target.files?.[0]; if (f) readFile(f); e.target.value = ""; }} />
            <p className="muted small">CSV, tab or semicolon text, or Excel (one table per sheet). The first row holds the
              column names. Rows land in bronze as text; the types below are worked out from the values.</p>
          </div>
        )}
        {tab === "db" && <DbForm busy={busy} onConnect={(req) => {
          const { password: _pw, ...kept } = req;     // never keep the password
          void _pw;
          conns.current[source] = { ...req, source_name: source };
          run(() => api.connect({ ...req, source_name: source }), { kind: "db", connection: { ...kept, source_name: source } });
        }} />}
        {tab === "json" && <JsonForm busy={busy} onSubmit={(n, p) =>
          run(() => api.jsonSource(n, p, source), { kind: "json", entity: n, payload: p })} />}

        {busy && <p className="muted">Loading...</p>}
        {error && <p className="error">{error}</p>}
      </div>

      {schema.tables.length > 0 && (
        <div className="card">
          <div className="row between">
            <h2>Loaded tables ({schema.tables.length})</h2>
            <button className="ghost" onClick={() => onSchema({ tables: [], notes: [] }, {})}>Clear all</button>
          </div>
          <div className="scroll">
            <table className="grid">
              <thead><tr><th>Source</th><th>Schema</th><th>Table</th><th>Columns</th><th>PK</th><th>Declared FKs</th></tr></thead>
              <tbody>
                {schema.tables.map((t) => (
                  <tr key={`${t.source}.${t.schema_name}.${t.name}`}>
                    <td>{t.source} <span className="muted small">({sources[t.source]?.kind ?? "?"})</span></td>
                    <td>{t.schema_name}</td><td><b>{t.name}</b></td>
                    <td>{t.columns.length}</td>
                    <td>{t.columns.filter((c) => c.is_primary_key).map((c) => c.name).join(", ") || "none"}</td>
                    <td>{t.columns.filter((c) => c.foreign_key).length}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <TypesPanel schema={schema} busy={busy} report={report} onReport={setReport} onTypes={setTypes}
            live={Object.keys(conns.current).filter((n) => schema.tables.some((t) => t.source === n))}
            hasSamples={schema.tables.some((t) => samples[tableKey(t)])} onCheck={checkTypes} />
          {schema.notes.map((n) => <p key={n} className="note">{n}</p>)}
        </div>
      )}
    </section>
  );
}

/** Better types for text columns: suggestions to tick, and what was changed. */
function TypesPanel({ schema, busy, report, live, hasSamples, onReport, onTypes, onCheck }: {
  schema: Schema; busy: boolean; report: TypeReport | null; live: string[]; hasSamples: boolean;
  onReport: (r: TypeReport | null) => void; onCheck: (source: string | null, full: boolean) => void;
  onTypes: (picks: { table: string; column: string; type: string | null }[]) => void;
}) {
  const [off, setOff] = useState<Record<string, boolean>>({});
  const id = (s: TypeSuggestion) => `${s.table}.${s.column}`;
  // A guess from a sample starts unticked: rows not seen may not fit.
  const on = (s: TypeSuggestion) => !(off[id(s)] ?? !s.complete);
  const list = report?.suggestions ?? [];
  const picked = list.filter(on);
  const changed = schema.tables.flatMap((t) => t.columns.filter((c) => c.source_type).map((c) => ({ t, c })));
  if (!live.length && !hasSamples && !report && !changed.length) return null;
  return (
    <div className="types" data-testid="types">
      <h3>Column types</h3>
      {!report && (<>
        <p className="muted small">Text columns that really hold dates or numbers can get a proper type. Bronze keeps the
          source's type; silver converts.</p>
        <div className="row">
          {live.map((n) => (
            <span key={n} className="row">
              <button className="ghost" disabled={busy} onClick={() => onCheck(n, false)}>Check {n} on 1,000 rows</button>
              <button className="ghost" disabled={busy} onClick={() => onCheck(n, true)}>Check {n} on every row</button>
            </span>
          ))}
          {hasSamples && <button className="ghost" disabled={busy} onClick={() => onCheck(null, false)}>Check the loaded rows</button>}
        </div>
        {live.length > 0 && <p className="muted small">Every row is surer but reads each table in full, so it can be slow on big
          ones. Both only read, and only counts come back.</p>}
      </>)}
      {report && list.length === 0 && <p className="small">No better types found.</p>}
      {report && list.length > 0 && (<>
        <div className="scroll">
          <table className="grid">
            <thead><tr>
              <th><input type="checkbox" aria-label="Select every suggested type" checked={picked.length === list.length}
                onChange={(e) => setOff(Object.fromEntries(list.map((s) => [id(s), !e.target.checked])))} /></th>
              <th>Column</th><th>Now</th><th>Suggested</th><th>Why</th></tr></thead>
            <tbody>
              {list.map((s) => (
                <tr key={id(s)}>
                  <td><input type="checkbox" aria-label={`Use ${s.suggested} for ${s.column}`} checked={on(s)}
                    onChange={(e) => setOff({ ...off, [id(s)]: !e.target.checked })} /></td>
                  <td>{s.table.split(".").pop()}.<b>{s.column}</b></td><td><code>{s.current}</code></td>
                  <td><code>{s.suggested}</code></td>
                  <td className="small">{s.why} <span className="muted">({s.complete ? "all " : "sample of "}{s.rows.toLocaleString()} rows)</span></td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        {list.some((s) => !s.complete) && <p className="muted small">Based on a sample. A value that does not fit later becomes
          empty in silver and fails a data quality check, so it will not go unnoticed.</p>}
      </>)}
      {report?.notes.map((n) => <p key={n} className="note">{n}</p>)}
      {report && (
        <div className="row">
          {list.length > 0 && <button className="primary" disabled={!picked.length} onClick={() => {
            onTypes(picked.map((s) => ({ table: s.table, column: s.column, type: s.suggested }))); onReport(null); setOff({});
          }}>Use {picked.length} type{picked.length === 1 ? "" : "s"}</button>}
          <button className="ghost" onClick={() => { onReport(null); setOff({}); }}>{list.length ? "Skip" : "Close"}</button>
        </div>
      )}
      {changed.length > 0 && (
        <details>
          <summary className="small">Changed types ({changed.length})</summary>
          {changed.map(({ t, c }) => (
            <p key={`${tableKey(t)}.${c.name}`} className="small">{t.name}.<b>{c.name}</b>: <code>{c.source_type}</code> to <code>{c.data_type}</code>{" "}
              <button className="link" onClick={() => onTypes([{ table: `${t.source}.${t.schema_name}.${t.name}`, column: c.name, type: null }])}>undo</button></p>
          ))}
        </details>
      )}
    </div>
  );
}

function JsonForm({ busy, onSubmit }: { busy: boolean; onSubmit: (name: string, payload: unknown) => void }) {
  const [name, setName] = useState("orders");
  const [text, setText] = useState("");
  const [err, setErr] = useState<string | null>(null);
  const submit = () => {
    try { setErr(null); onSubmit(name, JSON.parse(text)); }
    catch { setErr("That is not valid JSON"); }
  };
  return (
    <div className="form">
      <label className="field"><span>Entity name</span><input value={name} onChange={(e) => setName(e.target.value)} /></label>
      <label className="field col"><span>Sample response</span>
        <textarea rows={8} value={text} onChange={(e) => setText(e.target.value)}
          placeholder='{"data": [{"id": 1, "total": 10, "lines": [{"sku": "A"}]}]}' /></label>
      <button className="primary" disabled={busy || !text} onClick={submit}>Infer tables</button>
      {err && <p className="error">{err}</p>}
    </div>
  );
}
