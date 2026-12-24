import { useEffect } from "react";
import type { Options, ScdChoice, WizardState } from "../types";
import { effectiveKind, goldName, sharedWith } from "./ModelStep";

const NEEDS_COLUMNS = new Set([2, 3, 4, 6, 7]);

export default function ScdStep({ state, update, options }: {
  state: WizardState; update: (p: Partial<WizardState>) => void; options: Options | null;
}) {
  // One dimension from several sources is set up once, on the source that wins.
  const dims = (state.suggestions?.tables ?? []).filter((t) =>
    ["dimension", "lookup"].includes(effectiveKind(t, state.kindOverrides)) &&
    (sharedWith(t.key, state)?.members[0].table ?? t.key) === t.key);

  // Seed defaults from the rules engine once
  useEffect(() => {
    const seeded: Record<string, ScdChoice> = { ...state.scd };
    let changed = false;
    dims.forEach((d) => {
      if (!seeded[d.key]) {
        seeded[d.key] = { type: d.suggested_scd ?? 1, tracked: d.scd_tracked };
        changed = true;
      }
    });
    if (changed) update({ scd: seeded });
  }, []); // eslint-disable-line

  if (!options) return <p className="error">Could not load SCD options from the server.</p>;

  const set = (key: string, choice: ScdChoice) => update({ scd: { ...state.scd, [key]: choice } });

  return (
    <section>
      <h1>4. Slowly changing dimensions</h1>
      <p className="muted">Pick how each dimension keeps history. Defaults come from the rules engine.</p>
      {dims.length === 0 && <p className="muted">No dimensions selected in step 2.</p>}
      {dims.map((d) => {
        const choice = state.scd[d.key] ?? { type: d.suggested_scd ?? 1, tracked: d.scd_tracked };
        const info = options.scd_types.find((s) => s.type === choice.type);
        const tbl = state.schema.tables.find((t) =>
          `${t.source}.${t.schema_name}.${t.name}`.toLowerCase() === d.key);
        const cols = tbl?.columns.filter((c) => !c.is_primary_key).map((c) => c.name) ?? [];
        const dateCols = tbl?.columns
          .filter((c) => /^(date|datetime|smalldatetime|timestamp)/.test(c.data_type.toLowerCase()))
          .map((c) => c.name) ?? [];
        return (
          <div key={d.key} className="card">
            <div className="row between">
              <div><div className="tname">{d.table}</div><div className="muted small">{d.source} · {goldName(d, state)}</div></div>
              <select value={choice.type} onChange={(e) => set(d.key, { ...choice, type: Number(e.target.value) })}>
                {options.scd_types.map((s) => <option key={s.type} value={s.type}>Type {s.type}: {s.name}</option>)}
              </select>
            </div>
            {info && <p className="small"><b>{info.what}</b> Use when: {info.use_when}</p>}
            {NEEDS_COLUMNS.has(choice.type) && (
              <div>
                <p className="small muted">Columns that trigger history:</p>
                <div className="chips tracked">
                  {cols.map((c) => (
                    <label key={c} className={`chip ${choice.tracked.includes(c) ? "on" : ""}`}>
                      <input type="checkbox" checked={choice.tracked.includes(c)} onChange={(e) =>
                        set(d.key, { ...choice, tracked: e.target.checked
                          ? [...choice.tracked, c] : choice.tracked.filter((x) => x !== c) })} />
                      {c}
                    </label>
                  ))}
                </div>
              </div>
            )}
            <details className="mini-dim" open={choice.type === 5 || (choice.mini ?? []).length > 0}>
              <summary className="small">Mini-dimension {choice.type === 5 ? "(required for Type 5)" : "(optional)"}{(choice.mini ?? []).length > 0 ? `: ${(choice.mini ?? []).join(", ")}` : ""}</summary>
              <p className="small muted">Fast-changing bands or scores moved to their own small dimension of the combinations seen, so facts record the profile at the time{choice.type === 5 ? " and the dimension keeps the current one" : ""}.</p>
              <div className="chips mini">
                {cols.filter((c) => !choice.tracked.includes(c)).map((c) => {
                  const on = (choice.mini ?? []).includes(c);
                  return (
                    <label key={c} className={`chip ${on ? "on" : ""}`}>
                      <input type="checkbox" checked={on} aria-label={`Mini-dimension column ${c}`} onChange={(e) =>
                        set(d.key, { ...choice, mini: e.target.checked
                          ? [...(choice.mini ?? []), c] : (choice.mini ?? []).filter((x) => x !== c) })} />
                      {c}
                    </label>
                  );
                })}
              </div>
              {choice.type === 5 && (choice.mini ?? []).length === 0 && <p className="small error">Type 5 needs at least one mini-dimension column; without one it is built as Type 1.</p>}
            </details>
            {[2, 4, 6, 7].includes(choice.type) && dateCols.length > 0 && (
              <label className="field"><span>Effective date from source (optional)</span>
                <select value={choice.effective_column ?? ""} onChange={(e) =>
                  set(d.key, { ...choice, effective_column: e.target.value || null })}>
                  <option value="">Load time (UTC, default)</option>
                  {dateCols.map((c) => <option key={c} value={c}>{c}</option>)}
                </select>
              </label>
            )}
          </div>
        );
      })}
    </section>
  );
}
