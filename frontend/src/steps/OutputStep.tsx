import { useEffect, useState } from "react";
import { api, download } from "../api";
import DbForm from "../DbForm";
import type { Comparison, Difference, Options, OutputKind, OutputSettings, WizardState } from "../types";

const FRAMEWORK_LABEL: Record<string, string> = {
  dbt_tests: "dbt tests (schema.yml + singular tests)",
  sql_checks: "Plain SQL checks",
  great_expectations: "Great Expectations (GX Core 1.x suites)",
};

type Extra = "load_columns" | "file_folders" | "failure_alert" | "external_tables" | "missing_rows";

/** Optional parts, offered only where they do something. */
function extras(state: WizardState): [Extra, string, string][] {
  const kinds = Object.values(state.sources).map((s) => s.kind);
  const pipe = state.output.output === "pipeline" && state.target !== "duckdb";
  const db = Object.values(state.sources).some((s) => s.kind === "db" && (s.connection?.kind ?? "sqlserver") === "sqlserver");
  const files = kinds.some((k) => k === "file" || k === "csv" || k === "demo");
  const out: [Extra, string, string][] = [];
  if (state.output.output !== "dbt") out.push(["load_columns", "Record where each bronze row came from", "Adds run ID, source file and load time columns to bronze."]);
  if (pipe && files) out.push(["file_folders", "File folders", "Each file goes from Input to Archived once loaded, or to UnProcessed if it fails."]);
  if (pipe) out.push(["failure_alert", "Tell the team when a run fails", "Posts a card to a Teams workflow webhook. You add the address after import."]);
  if (state.target === "tsql" && db && state.output.output !== "dbt") out.push(["external_tables", "External tables", "Azure SQL sources only: the warehouse reads the source directly, with no pipeline."]);
  if (kinds.includes("db")) out.push(["missing_rows", "Missing row check", "A script that lists source rows that never reached the warehouse."]);
  return out;
}

const DIFF_LABEL: Record<Difference["kind"], string> = {
  new_table: "New table", new_column: "New column", wider: "Make bigger", type: "Different type",
  blocks_load: "Blocks loads", extra_column: "Extra column", extra_table: "Extra table",
};

function Compare({ state }: { state: WizardState }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [got, setGot] = useState<Comparison | null>(null);
  const engines: Record<string, string> = state.target === "tsql" ? { sqlserver: "SQL Server / Azure SQL" }
    : state.target === "duckdb" ? { duckdb: "DuckDB file" } : { fabric: state.target === "spark" ? "Lakehouse SQL endpoint" : "Fabric Warehouse" };
  const run = async (req: Record<string, unknown>) => {
    setBusy(true); setError(null); setGot(null);
    try { setGot(await api.compare(state, req)); } catch (e) { setError((e as Error).message); } finally { setBusy(false); }
  };
  return (
    <details className="card" data-testid="compare">
      <summary><b>Compare with an existing warehouse</b> <span className="muted small">get a script with only the differences</span></summary>
      <p className="muted small">Reads table and column names from the bronze and gold schemas. Changes nothing. The script adds what is
        missing and makes small columns bigger; it never drops or shrinks anything.</p>
      <DbForm key={state.target} busy={busy} onConnect={run} engines={engines} button="Compare" source={false} />
      {busy && <p className="muted">Comparing...</p>}
      {error && <p className="error">{error}</p>}
      {got && (<>
        <p>{got.differences.length === 0 ? "The warehouse matches the design." :
          `${got.same} table${got.same === 1 ? "" : "s"} match. ${got.differences.length} difference${got.differences.length === 1 ? "" : "s"}:`}</p>
        {got.differences.length > 0 && (
          <div className="scroll"><table className="grid">
            <thead><tr><th>What</th><th>Where</th><th>Now</th><th>Design</th><th>Note</th></tr></thead>
            <tbody>{got.differences.map((x) => (
              <tr key={`${x.kind}.${x.table}.${x.column}`}><td>{DIFF_LABEL[x.kind]}</td><td><code>{x.table}{x.column ? `.${x.column}` : ""}</code></td>
                <td>{x.now}</td><td>{x.want}</td><td className="small">{x.note}</td></tr>))}</tbody>
          </table></div>
        )}
        {got.changes && <button className="primary" onClick={() => download(new Blob([got.sql], { type: "text/plain" }), "upgrade_warehouse.sql")}>
          Download upgrade_warehouse.sql</button>}
      </>)}
    </details>
  );
}

export default function OutputStep({ state, update, options, onSaveProject }: {
  state: WizardState; update: (p: Partial<WizardState>) => void; options: Options | null; onSaveProject: () => void;
}) {
  const [files, setFiles] = useState<Record<string, string> | null>(null);
  const [open, setOpen] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const out = state.output;
  const frameworks = options?.dq_frameworks[out.output] ?? [];
  const framework = out.dq_framework && frameworks.includes(out.dq_framework) ? out.dq_framework : frameworks[0];

  const setOutput = (o: OutputKind) => update({ output: { ...out, output: o, dq_framework: null } });

  // Regenerate the preview whenever a choice that changes the files changes.
  useEffect(() => {
    let live = true;
    setBusy("generating"); setError(null);
    api.outputFiles(state).then((r) => {
      if (!live) return;
      setFiles(r.files);
      setOpen((cur) => (cur && r.files[cur] !== undefined ? cur : "docs/design.md"));
    }).catch((e) => live && setError((e as Error).message)).finally(() => live && setBusy(null));
    return () => { live = false; };
  }, [out, state.target]); // eslint-disable-line

  const zip = async () => {
    setBusy("building zip"); setError(null);
    try { download(await api.outputZip(state), `${out.project_name || "dw_wizard"}.zip`); }
    catch (e) { setError((e as Error).message); } finally { setBusy(null); }
  };

  const paths = Object.keys(files ?? {}).sort();
  return (
    <section>
      <h1>7. Output</h1>
      <p className="muted">Pick what to generate. A design doc is always included.</p>

      <div className="card">
        <fieldset className="radios">
          <legend>Output</legend>
          {Object.entries(options?.outputs ?? {}).map(([k, v]) => (
            <label key={k} className="radio">
              <input type="radio" name="output" checked={out.output === k} onChange={() => setOutput(k as OutputKind)} />
              <span>{v}</span>
            </label>
          ))}
        </fieldset>
        <label className="field"><span>Data quality as</span>
          <select value={framework} onChange={(e) => update({ output: { ...out, dq_framework: e.target.value } })}>
            {frameworks.map((f) => <option key={f} value={f}>{FRAMEWORK_LABEL[f] ?? f}</option>)}
          </select></label>
        <fieldset className="radios extras">
          <legend>Extras</legend>
          {extras(state).map(([k, label, what]) => (
            <label key={k} className="check">
              <input type="checkbox" checked={out[k] ?? k === "missing_rows"}
                onChange={(e) => update({ output: { ...out, [k]: e.target.checked } as OutputSettings })} />
              <span>{label}<br /><span className="muted small">{what}</span></span>
            </label>
          ))}
        </fieldset>
        <p className="small">Target: <b>{options?.targets[state.target] ?? state.target}</b> <span className="muted">(change in step 4b)</span></p>
        {out.output === "dbt" && state.keys.strategy === "identity" && (
          <p className="note small">dbt rebuilds tables, so the dbt project uses hash surrogate keys. Snapshots keep the history for Type 0, 2, 3, 4 and 6 dimensions.</p>
        )}
        {out.output === "pipeline" && (
          <p className="note small">{state.target === "duckdb" ? "DuckDB has no pipeline service, so this is a Python runner script." :
            state.target === "tsql" ? "Azure Data Factory JSON (pipeline, datasets, linked services)." : "Fabric pipeline in the folder layout its Git integration uses."} Generated, not deployed: replace the placeholders on import.</p>
        )}
        <div className="row">
          <button className="primary" disabled={!!busy} onClick={zip}>Download zip</button>
          <button className="ghost" onClick={onSaveProject}>Save project file</button>
          {busy && <span className="muted small">{busy}...</span>}
        </div>
        {!state.report && <p className="muted small">Tip: run the sample test (step 5) first and its results go into the design doc.</p>}
        {error && <p className="error">{error}</p>}
      </div>

      {out.output !== "dbt" && <Compare state={state} />}

      {files && (
        <div className="card files">
          <div className="file-list" role="listbox" aria-label="Generated files">
            {paths.map((p) => (
              <button key={p} role="option" aria-selected={open === p} className={`file ${open === p ? "on" : ""}`} onClick={() => setOpen(p)}>
                {p}
              </button>
            ))}
          </div>
          <div className="file-view">
            {open && files[open] !== undefined && (<>
              <div className="row between"><code>{open}</code><span className="muted small">{files[open].split("\n").length} lines</span></div>
              {open.endsWith(".html") ? <iframe className="preview" title={open} srcDoc={files[open]} sandbox="allow-scripts" />
                : <pre>{files[open]}</pre>}
            </>)}
          </div>
        </div>
      )}
    </section>
  );
}
