import { useEffect, useState } from "react";
import { api } from "../api";
import type { AppConfig, NamingResult, NamingStandard, WizardState } from "../types";

/** "wh = warehouse" lines to a dictionary; anything else is ignored. */
const parseAbbr = (text: string): Record<string, string> => Object.fromEntries(
  text.split("\n").map((l) => l.split("=").map((x) => x.trim().toLowerCase()))
    .filter((p) => p.length === 2 && /^[a-z0-9]+$/.test(p[0]) && /^[a-z0-9]+$/.test(p[1])));

export default function NamingStep({ state, update, config }: {
  state: WizardState; update: (p: Partial<WizardState>) => void; config: AppConfig | null;
}) {
  const [error, setError] = useState<string | null>(null);
  const [issues, setIssues] = useState<Record<string, Record<string, string>>>({});
  const [onlyIssues, setOnlyIssues] = useState(false);
  const [abbrText, setAbbrText] = useState(() =>
    Object.entries(state.naming?.abbreviations ?? {}).map(([k, v]) => `${k} = ${v}`).join("\n"));
  const [imported, setImported] = useState<string | null>(null);
  const n = state.naming;

  useEffect(() => {
    if (!n) api.naming(state.schema, "house", {}).then((x) => update({ naming: x }))
      .catch((e) => setError((e as Error).message));
  }, []); // eslint-disable-line

  useEffect(() => {
    if (!n) return;
    const t = setTimeout(() => {
      api.checkNames(state.schema, n).then(setIssues).catch(() => setIssues({}));
    }, 300);
    return () => clearTimeout(t);
  }, [n, state.schema]);

  if (error) return <p className="error">{error}</p>;
  if (!n) return <p className="muted">Building names...</p>;
  const standard: NamingStandard = n.standard ?? "readable";
  const info = config?.naming_standards;

  /** New proposal, keeping every name you typed yourself. */
  const rebuild = async (next: NamingStandard, abbr: Record<string, string>, shorten = n.shorten ?? false) => {
    try {
      const [was, now] = await Promise.all([
        api.naming(state.schema, standard, n.abbreviations ?? {}, n.shorten ?? false), api.naming(state.schema, next, abbr, shorten)]);
      const tables: NamingResult["tables"] = {};
      for (const [t, spec] of Object.entries(now.tables)) {
        const mine = n.tables[t], old = was.tables[t];
        const keep = (a?: string, b?: string) => a !== undefined && a !== b;
        tables[t] = {
          standard_name: keep(mine?.standard_name, old?.standard_name) ? mine.standard_name : spec.standard_name,
          columns: Object.fromEntries(Object.entries(spec.columns).map(([c, v]) =>
            [c, keep(mine?.columns[c], old?.columns[c]) ? mine.columns[c] : v])),
        };
      }
      update({ naming: { ...now, tables } });
    } catch (e) { setError((e as Error).message); }
  };

  const importList = async (f: File) => {
    try {
      const got = await api.importAbbreviations(f);
      const all = { ...(n.abbreviations ?? {}), ...got.abbreviations };
      setAbbrText(Object.entries(all).map(([k, v]) => `${k} = ${v}`).join("\n"));
      const skip = got.skipped.length;
      setImported(`Added ${Object.keys(got.abbreviations).length} from ${f.name}.`
        + (skip ? ` ${skip} line${skip === 1 ? "" : "s"} not used (only one word to one short form works): ${got.skipped.slice(0, 5).join("; ")}` : ""));
      await rebuild(standard, all);
    } catch (e) { setImported((e as Error).message); }
  };

  const setCol = (table: string, col: string, value: string) =>
    update({ naming: { ...n, tables: { ...n.tables, [table]: { ...n.tables[table],
      columns: { ...n.tables[table].columns, [col]: value } } } } });
  const setTable = (table: string, value: string) =>
    update({ naming: { ...n, tables: { ...n.tables, [table]: { ...n.tables[table], standard_name: value } } } });

  // Live duplicate check on the edited names
  const dupes = new Set<string>();
  Object.entries(n.tables).forEach(([t, spec]) => {
    const seen = new Set<string>();
    Object.values(spec.columns).forEach((v) => { if (seen.has(v)) dupes.add(`${t}.${v}`); seen.add(v); });
  });
  const count = Object.values(issues).reduce((a, x) => a + Object.keys(x).length, 0);
  const shown = Object.entries(n.tables).filter(([t]) => !onlyIssues || issues[t]);

  return (
    <section>
      <h1>3. Standardize names</h1>
      <p className="muted">Pick one naming standard for silver and gold. Every column follows it, and you can still edit any name.</p>
      <div className="card">
        <label className="field"><span>Naming standard</span>
          <select aria-label="Naming standard" value={standard}
            onChange={(e) => rebuild(e.target.value as NamingStandard, n.abbreviations ?? {})}>
            {Object.entries(info ?? {}).map(([k, v]) => <option key={k} value={k}>{v.name}</option>)}
          </select>
        </label>
        {info && <p className="small muted">{info[standard].what}<br />Example: <code>{info[standard].example}</code></p>}
        <details>
          <summary className="small">Your abbreviations ({Object.keys(n.abbreviations ?? {}).length})</summary>
          <p className="small muted">One per line, short = full word. Common ones (cust, qty, addr...) are already known.</p>
          <textarea aria-label="Your abbreviations" rows={4} placeholder="wh = warehouse" value={abbrText}
            onChange={(e) => setAbbrText(e.target.value)} />
          <div className="row">
            <button className="ghost" onClick={() => rebuild(standard, parseAbbr(abbrText))}>Apply abbreviations</button>
            <label className="small">Import a list (CSV: Word, Abbreviation){" "}
              <input type="file" accept=".csv,.txt" aria-label="Abbreviation list" onChange={(e) => {
                const f = e.target.files?.[0]; e.target.value = "";
                if (f) importList(f);
              }} /></label>
          </div>
          {imported && <p className="note small">{imported}</p>}
          <label className="check small"><input type="checkbox" checked={n.shorten ?? false}
            onChange={(e) => { update({ naming: { ...n, shorten: e.target.checked } }); rebuild(standard, n.abbreviations ?? {}, e.target.checked); }} />
            Shorten names with this list too (customer becomes cust)</label>
        </details>
        <p className="small" data-testid="naming-status">{count === 0 ? "Every column follows the standard."
          : `${count} column name${count === 1 ? "" : "s"} outside the standard.`}{" "}
          {(count > 0 || onlyIssues) && <label className="check"><input type="checkbox" checked={onlyIssues}
            onChange={(e) => setOnlyIssues(e.target.checked)} /> Show only those tables</label>}</p>
      </div>
      {dupes.size > 0 && (
        <p className="error">Duplicate names in a table: {[...dupes].join(", ")}</p>
      )}
      {shown.map(([table, spec]) => (
        <details key={table} className="card" open={Object.keys(n.tables).length <= 3}>
          <summary className="row between">
            <span><b>{table}</b> to <code>{spec.standard_name}</code></span>
            <span className="muted small">{Object.keys(spec.columns).length} columns{issues[table] ? `, ${Object.keys(issues[table]).length} to check` : ""}</span>
          </summary>
          <label className="field"><span>Table name</span>
            <input value={spec.standard_name} onChange={(e) => setTable(table, e.target.value)} /></label>
          <table className="grid">
            <thead><tr><th>Source column</th><th>Standard name</th></tr></thead>
            <tbody>
              {Object.entries(spec.columns).map(([col, std]) => (
                <tr key={col} className={dupes.has(`${table}.${std}`) ? "bad" : ""}>
                  <td><code>{col}</code></td>
                  <td><input aria-label={`Name for ${col}`} value={std} onChange={(e) => setCol(table, col, e.target.value)} />
                    {issues[table]?.[col] && <div className="small note">{issues[table][col]}</div>}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </details>
      ))}
    </section>
  );
}
