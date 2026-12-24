import { useEffect, useState } from "react";
import { api } from "../api";
import type { ContractSettings, ContractTable, ContractsInfo, SourcePromise, TablePromise, WizardState } from "../types";

const NO_SOURCE: SourcePromise = { owner: "", contact: "", on_break: "stop", max_age_days: null };
const NO_TABLE: TablePromise = { never_empty: null, unique: true, min_rows: 1, allowed: {} };
const whole = (v: string) => { const n = parseInt(v, 10); return Number.isFinite(n) && n > 0 ? n : null; };

/** One text box that saves when you leave it, so typing a comma does not fight you. */
function ValuesInput({ label, values, onSave }: { label: string; values: string[]; onSave: (v: string[]) => void }) {
  const [text, setText] = useState(values.join(", "));
  return (
    <input aria-label={label} value={text} placeholder="open, closed, on hold" onChange={(e) => setText(e.target.value)}
      onBlur={() => onSave(text.split(",").map((x) => x.trim()).filter(Boolean))} />
  );
}

function TableRow({ table, promise, set }: { table: ContractTable; promise: TablePromise; set: (p: TablePromise) => void }) {
  const [column, setColumn] = useState("");
  const broken = table.promises.filter((p) => p.broken);
  const tried = table.promises.some((p) => p.broken !== null);
  const rules = Object.entries(promise.allowed);
  return (
    <details className="contract-table">
      <summary>
        <strong>{table.name}</strong> <span className="muted small">{table.promises.length} promise(s)</span>{" "}
        {broken.length > 0 ? <span className="status fail">{broken.length} broken in your sample</span>
          : tried ? <span className="status pass">Kept in your sample</span> : null}
      </summary>
      <ul className="promises">
        {table.promises.map((p) => (
          <li key={p.text} className={p.broken ? "error" : ""}>
            {p.text}{p.broken ? ` (${p.broken.toLocaleString()} broken)` : ""}
          </li>
        ))}
      </ul>
      <div className="small">Never empty:</div>
      <div className="chips" role="group" aria-label={`Never empty in ${table.name}`}>
        {table.columns.map((c) => {
          const on = table.never_empty.includes(c);
          return (
            <button key={c} type="button" className={`chip ${on ? "on" : ""}`} aria-pressed={on}
              onClick={() => set({ ...promise, never_empty: on ? table.never_empty.filter((x) => x !== c) : [...table.never_empty, c] })}>
              {c}
            </button>
          );
        })}
      </div>
      <div className="row">
        <label className="small">At least{" "}
          <input className="narrow" type="number" min={0} aria-label={`Rows in ${table.name}`} value={promise.min_rows ?? ""}
            onChange={(e) => set({ ...promise, min_rows: whole(e.target.value) })} /> row(s)
        </label>
        {table.full && table.key_columns.length > 0 && (
          <label className="check small">
            <input type="checkbox" checked={promise.unique} onChange={(e) => set({ ...promise, unique: e.target.checked })} />
            <span>{table.key_columns.join(" + ")} appears once</span>
          </label>
        )}
      </div>
      {table.notes.map((n) => <p key={n} className="note small">{n}</p>)}
      {rules.map(([c, values]) => (
        <div key={c} className="row pick">
          <span className="small">{c} may only be</span>
          <ValuesInput label={`Allowed values of ${c}`} values={values}
            onSave={(v) => set({ ...promise, allowed: { ...promise.allowed, [c]: v } })} />
          <button type="button" className="link small" aria-label={`Remove the list for ${c}`} onClick={() => {
            const { [c]: _gone, ...rest } = promise.allowed; void _gone;
            set({ ...promise, allowed: rest });
          }}>remove</button>
        </div>
      ))}
      <label className="small">Only allow certain values in{" "}
        <select value={column} aria-label={`Column with a fixed list in ${table.name}`} onChange={(e) => {
          setColumn("");
          if (e.target.value) set({ ...promise, allowed: { ...promise.allowed, [e.target.value]: [] } });
        }}>
          <option value="">Pick a column</option>
          {table.columns.filter((c) => !(c in promise.allowed)).map((c) => <option key={c}>{c}</option>)}
        </select>
      </label>
    </details>
  );
}

export default function ContractsStep({ state, update }: { state: WizardState; update: (p: Partial<WizardState>) => void }) {
  const [info, setInfo] = useState<ContractsInfo | null>(null);
  const [error, setError] = useState<string | null>(null);
  const c = state.contracts;
  const set = (patch: Partial<ContractSettings>) => update({ contracts: { ...c, ...patch } });
  const key = JSON.stringify([c, state.schema, state.suggestions, state.kindOverrides, state.grainChoices, state.naming, state.scd,
    state.keys, state.facts, state.extracts, state.latestColumns, state.rules, state.target, state.metrics, state.security, state.sources]);

  useEffect(() => {
    if (!c.on) return;
    let live = true;
    const wait = setTimeout(() => {
      api.contracts(state).then((x) => { if (live) { setInfo(x); setError(null); } })
        .catch((e) => { if (live) setError((e as Error).message); });
    }, 250);
    return () => { live = false; clearTimeout(wait); };
  }, [key, state.samples]); // eslint-disable-line

  const v = info?.version;
  const changed = !!v && (v.published === null || v.breaking.length + v.safe.length > 0);
  const tables = c.tables ?? info?.tables ?? [];

  return (
    <section>
      <h1>6c. Data contracts</h1>
      <p className="muted">Stop bad data before it reaches your reports, and never break a report by surprise. Optional.</p>
      {error && <p className="error" role="alert">{error}</p>}
      <div className="card">
        <label className="check">
          <input type="checkbox" role="switch" checked={c.on} onChange={(e) => set({ on: e.target.checked })} />
          <span><strong>Use data contracts</strong><br /><span className="muted small">
            The wizard fills in the promises from what it knows. You check them.
          </span></span>
        </label>
      </div>
      {c.on && !info && !error && <p className="muted">Working out the promises...</p>}
      {c.on && info && (
        <>
          <div className="card">
            <h2>What your sources promise you</h2>
            <p className="muted small">Checked on every load, before your reporting tables are touched.</p>
            {info.sources.map((s) => {
              const p = { ...NO_SOURCE, ...c.sources[s.name] };
              const save = (patch: Partial<SourcePromise>) => set({ sources: { ...c.sources, [s.name]: { ...p, ...patch } } });
              const dated = s.tables.some((t) => t.newest);
              return (
                <div key={s.name} className="contract-source">
                  <h3>{s.name}</h3>
                  <fieldset className="radios">
                    <legend>If {s.name} breaks a promise</legend>
                    {([["stop", "Stop the load"], ["warn", "Load anyway and tell me"]] as const).map(([value, text]) => (
                      <label key={value} className="radio">
                        <input type="radio" name={`break-${s.name}`} checked={p.on_break === value} onChange={() => save({ on_break: value })} />
                        <span>{text}</span>
                      </label>
                    ))}
                  </fieldset>
                  <div className="row pick">
                    <input aria-label={`Who owns ${s.name}`} placeholder="Who owns it (optional)" value={p.owner}
                      onChange={(e) => save({ owner: e.target.value })} />
                    <input aria-label={`Contact for ${s.name}`} placeholder="Their email (optional)" value={p.contact}
                      onChange={(e) => save({ contact: e.target.value })} />
                    {dated && (
                      <label className="small">New rows at least every{" "}
                        <input className="narrow" type="number" min={1} aria-label={`Days between new rows in ${s.name}`}
                          value={p.max_age_days ?? ""} placeholder="any" onChange={(e) => save({ max_age_days: whole(e.target.value), any_age: false })} /> day(s)
                      </label>
                    )}
                  </div>
                  {s.tables.map((t) => (
                    <TableRow key={t.key} table={t} promise={{ ...NO_TABLE, ...c.promises[t.key] }}
                      set={(x) => set({ promises: { ...c.promises, [t.key]: x } })} />
                  ))}
                </div>
              );
            })}
          </div>

          <div className="card">
            <h2>What you promise others</h2>
            <p className="muted small">The people who build reports on your tables get this. Deploying a change that would break it stops and
              tells you first.</p>
            <div className="row pick">
              <input aria-label="Who owns the warehouse" placeholder="Your team" value={c.owner} onChange={(e) => set({ owner: e.target.value })} />
              <input aria-label="Contact for the warehouse" placeholder="Email for questions" value={c.contact}
                onChange={(e) => set({ contact: e.target.value })} />
              <label className="small">Fresh at least every{" "}
                <input className="narrow" type="number" min={1} aria-label="Hours between good loads" value={c.refresh_hours ?? ""}
                  placeholder="any" onChange={(e) => set({ refresh_hours: whole(e.target.value) })} /> hour(s)
              </label>
            </div>
            <div className="small">Tables people may build on:</div>
            <div className="chips" role="group" aria-label="Promised tables">
              {info.tables.map((t) => {
                const on = tables.includes(t);
                return (
                  <button key={t} type="button" className={`chip ${on ? "on" : ""}`} aria-pressed={on} onClick={() => {
                    const next = on ? tables.filter((x) => x !== t) : info.tables.filter((x) => x === t || tables.includes(x));
                    set({ tables: next.length === info.tables.length ? null : next });
                  }}>{t.replace("gold.", "")}</button>
                );
              })}
            </div>
          </div>

          {v && (
            <div className="card">
              <div className="row between">
                <h2>Version {v.version}</h2>
                {v.breaking.length > 0 ? <span className="status fail">Breaks what you promised</span>
                  : changed ? <span className="status warn">Not published yet</span> : <span className="status pass">Published</span>}
              </div>
              {v.published === null && <p className="muted small">Publish it when you give people the warehouse. After that, every change is compared
                with it.</p>}
              {v.breaking.length > 0 && <>
                <p className="small">Since version {v.published}, people would lose:</p>
                <ul className="promises">{v.breaking.map((x) => <li key={x} className="error">{x}</li>)}</ul>
              </>}
              {v.safe.length > 0 && <>
                <p className="small">New since version {v.published}:</p>
                <ul className="promises">{v.safe.map((x) => <li key={x}>{x}</li>)}</ul>
              </>}
              {changed && <button className="primary" onClick={() => set({
                published: { version: v.version, published_on: new Date().toISOString().slice(0, 10), items: info.items },
              })}>Publish version {v.version}</button>}
              {!changed && <p className="muted small">Published{c.published?.published_on ? ` on ${c.published.published_on}` : ""}. Nothing changed since.</p>}
            </div>
          )}
        </>
      )}
    </section>
  );
}
