import { useEffect, useMemo, useState } from "react";
import { api } from "../api";
import LlmPanel, { GRAIN_SHORT } from "./LlmPanel";
import SharedPanel from "./SharedPanel";
import type { DimLink, FactSetting, FactType, GrainChoice, HeaderLine, TableKind, TableSuggestion, WizardState } from "../types";

function columnList(t: TableSuggestion, state: WizardState): string[] {
  const tbl = state.schema.tables.find((x) =>
    `${x.source}.${x.schema_name}.${x.name}`.toLowerCase() === t.key);
  return (tbl?.columns ?? []).map((c) => c.name);
}

const KINDS: TableKind[] = ["fact", "dimension", "lookup", "bridge", "unknown", "exclude"];
const DATE_TYPE = /^(date|datetime|datetime2|smalldatetime|timestamp|datetimeoffset)/i;
const AUDIT = /^(last_?edited|valid_?(from|to)|created|modified|updated|inserted|sys_?(start|end)|period_?(start|end)|etl_|load_?d)/i;

const GRAIN_HELP: Record<GrainChoice, string> = {
  line: "One fact row per line. The header's dimensions, dates and numbers are copied onto each line; header-only amounts are left off.",
  allocate: "One fact row per line, like the line choice, plus each header amount (freight, discount) shared out across its lines in proportion to the line amount, or equally. Rows are refreshed if lines arrive later.",
  header: "One fact row per header. Line amounts are summed per header (prices and rates are not summed); no line fact.",
  both: "Two facts: one row per line (with the header's dimensions copied on) and one row per header with its own amounts.",
  separate: "Two facts that are not joined: the line fact keeps only its own columns and the header number.",
};

const FACT_TYPES: { id: FactType; label: string; help: string }[] = [
  { id: "transaction", label: "Transaction", help: "One row per event. If the source corrects a row, the fact follows." },
  { id: "accumulating_snapshot", label: "Accumulating snapshot", help: "One row per process (an order, a shipment) updated as its milestone dates fill in, with days between milestones." },
  { id: "current_state", label: "Current state", help: "One row per key kept up to date (stock on hand right now)." },
  { id: "periodic_snapshot", label: "Periodic snapshot", help: "One row per key per period (month-end balances). Without a period column it captures the table once per load date." },
  { id: "factless", label: "Factless", help: "Records that something happened or applies (attendance, coverage), with no amounts; count rows." },
];

/** How a fact table loads: the rules' guess, or the user's choice. */
function FactTypePicker({ t, state, update }: { t: TableSuggestion; state: WizardState; update: (p: Partial<WizardState>) => void }) {
  const fs = state.facts[t.key];
  const rules = t.fact_type ?? "transaction";
  const current = fs?.fact_type ?? rules;
  const info = FACT_TYPES.find((f) => f.id === current);
  const set = (patch: Partial<FactSetting>) =>
    update({ facts: { ...state.facts, [t.key]: { ...(fs ?? { asof_column: null }), ...patch } } });
  return (
    <div className="small fact-type">
      <label className="row gap"><b>Fact type:</b>
        <select aria-label={`Fact type of ${t.table}`} value={current}
          onChange={(e) => set({ fact_type: e.target.value === rules ? null : e.target.value as FactType })}>
          {FACT_TYPES.map((f) => <option key={f.id} value={f.id}>{f.label}{f.id === rules ? " (suggested)" : ""}</option>)}
        </select>
      </label>
      {info && <span className="muted"> {info.help}</span>}
      {current === "current_state" && (
        <label className="row gap"><input type="checkbox" checked={!!fs?.snapshot_each_load}
          onChange={(e) => set({ snapshot_each_load: e.target.checked })} />
          Snapshot each load (keep one row per day for history)</label>
      )}
      <label className="check"><input type="checkbox" checked={!!fs?.append_only}
        onChange={(e) => set({ append_only: e.target.checked })} />
        <span>Append only (an event log: loaded rows never change)</span></label>
      {current !== "accumulating_snapshot" && current !== "current_state" && (
        <label className="row gap">Only compare the last
          <input type="number" min={1} step={1} style={{ width: "6em" }} value={fs?.compare_days ?? ""}
            aria-label={`Compare days of ${t.table}`}
            onChange={(e) => set({ compare_days: Math.floor(Number(e.target.value)) || null })} />
          days
          <span className="muted">Empty: compare all. With a number, a fix to an older row waits for a full compare, unless one of its dates is recent.</span>
        </label>
      )}
      {state.extracts?.[t.source] === "full" && !fs?.append_only && !(current === "current_state" && fs?.snapshot_each_load) && (
        <label className="row gap">When a row is gone from the source:
          <select aria-label={`Missing rows of ${t.table}`} value={fs?.on_missing ?? (current === "current_state" ? "zero" : "keep")}
            onChange={(e) => set({ on_missing: e.target.value as "keep" | "zero" })}>
            <option value="keep">keep it as it was</option>
            <option value="zero">keep the row, set its amounts to 0</option>
          </select>
        </label>
      )}
    </div>
  );
}

/** Which side of a bridge the weights add up to 1 for. */
function BridgeGroupPicker({ t, state, update }: { t: TableSuggestion; state: WizardState; update: (p: Partial<WizardState>) => void }) {
  const fs = state.facts[t.key];
  return (
    <label className="small row gap fact-type"><b>Weights add up to 1 for each:</b>
      <select aria-label={`Weight group of ${t.table}`} value={fs?.bridge_group ?? ""}
        onChange={(e) => update({ facts: { ...state.facts, [t.key]: { ...(fs ?? { asof_column: null }), bridge_group: e.target.value || null } } })}>
        <option value="">Suggested (the side facts link to)</option>
        {t.dimension_links.map((l) => <option key={l.column} value={l.column}>{l.column}</option>)}
      </select>
    </label>
  );
}

/** Header/line pairs where both tables are still facts, with the current choice. */
export function activePairs(state: WizardState): { hl: HeaderLine; choice: GrainChoice }[] {
  const s = state.suggestions;
  if (!s) return [];
  const kind = (k: string) => {
    const t = s.tables.find((x) => x.key === k);
    return t ? effectiveKind(t, state.kindOverrides) : null;
  };
  return (s.header_lines ?? [])
    .filter((hl) => kind(hl.header) === "fact" && kind(hl.line) === "fact")
    .map((hl) => ({ hl, choice: state.grainChoices?.[hl.line] ?? "line" }));
}

/** Facts that will not be built because of a grain choice: key -> why. */
function skippedByGrain(state: WizardState): Record<string, string> {
  const out: Record<string, string> = {};
  const pairs = activePairs(state);
  for (const { hl, choice } of pairs) {
    if (choice === "header") out[hl.line] = `summed into the ${hl.header_table} fact`;
  }
  for (const { hl } of pairs) {
    const mine = pairs.filter((p) => p.hl.header === hl.header);
    if (mine.every((p) => p.choice === "line")) out[hl.header] = `copied onto ${mine.map((p) => p.hl.line_table).join(", ")} lines`;
  }
  return out;
}

function hasBusinessDate(state: WizardState, key: string): boolean {
  const t = state.schema.tables.find((x) => `${x.source}.${x.schema_name}.${x.name}`.toLowerCase() === key);
  return !!t?.columns.some((c) => DATE_TYPE.test(c.data_type) && !AUDIT.test(c.name.replace(/([a-z])([A-Z])/g, "$1_$2")));
}

/** Bus matrix from the current picks (types, links, grain choices). */
export function liveBusMatrix(state: WizardState): Record<string, string[]> {
  const s = state.suggestions;
  if (!s) return {};
  const byKey = Object.fromEntries(s.tables.map((t) => [t.key, t]));
  const skipped = skippedByGrain(state);
  const folded: Record<string, string> = {};
  for (const { hl, choice } of activePairs(state)) {
    if (choice === "line" || choice === "both") folded[hl.line] = hl.header;
  }
  const out: Record<string, string[]> = {};
  for (const t of s.tables) {
    if (effectiveKind(t, state.kindOverrides) !== "fact" || skipped[t.key] || t.history_of) continue;
    const links = [...t.dimension_links, ...(folded[t.key] ? byKey[folded[t.key]]?.dimension_links ?? [] : [])];
    const dims: string[] = [];
    for (const l of links) {
      const target = byKey[l.dimension_key ?? ""];
      if (!target || !["dimension", "lookup"].includes(effectiveKind(target, state.kindOverrides))) continue;
      const label = goldName(target, state) + (l.role ? ` (${l.role})` : "");
      if (!dims.includes(label)) dims.push(label);
    }
    if (hasBusinessDate(state, t.key) || (folded[t.key] && hasBusinessDate(state, folded[t.key]))) dims.push("dim_date");
    out[goldName(t, state)] = dims;
  }
  return out;
}

type ReviewItem = { key: string; table: string; text: string };

function reviewItems(state: WizardState): ReviewItem[] {
  const s = state.suggestions;
  if (!s) return [];
  const skipped = skippedByGrain(state);
  const out: ReviewItem[] = [];
  for (const t of s.tables) {
    if (t.history_of) continue;
    const kind = effectiveKind(t, state.kindOverrides);
    const yours = !!state.kindOverrides[t.key];
    if (kind === "exclude") continue;
    if (kind === "unknown") out.push({ key: t.key, table: t.table, text: "no type yet: pick one, or exclude it" });
    else if (!yours && t.confidence < 0.6) out.push({ key: t.key, table: t.table, text: `low confidence (${Math.round(t.confidence * 100)}%): check the type` });
    if ((kind === "fact" || kind === "bridge") && !skipped[t.key] && t.grain.length === 0)
      out.push({ key: t.key, table: t.table, text: "no grain: pick the columns that make a row unique (Edit model)" });
  }
  return out;
}

type Filter = "all" | "review" | TableKind;
type Sort = "source" | "name" | "confidence" | "kind";

export function effectiveKind(s: TableSuggestion, overrides: Record<string, TableKind>): TableKind {
  return overrides[s.key] ?? s.kind;
}

/** The shared dimension a table is part of (step 2), once every source has a column to match on. */
export function sharedWith(key: string, state: WizardState) {
  return (state.shared ?? []).find((g) => g.on && g.members.length > 1 && g.members.some((m) => m.table === key)
    && g.members.every((m) => m.match.length > 0 && m.match.every(Boolean)));
}

/** Gold name using the step 3 naming edits when they exist. */
export function goldName(s: TableSuggestion, state: WizardState): string {
  const kind = effectiveKind(s, state.kindOverrides);
  if (kind === "exclude") return "excluded";
  const together = sharedWith(s.key, state);
  if (together && (kind === "dimension" || kind === "lookup")) return `dim_${together.name}`;
  const entry = Object.entries(state.naming?.tables ?? {}).find(([k]) => k.toLowerCase() === s.key);
  if (!entry) return s.proposed_name;
  const prefix = kind === "fact" ? "fact_" : kind === "bridge" ? "bridge_" : kind === "unknown" ? "stg_" : "dim_";
  return prefix + entry[1].standard_name;
}

export default function ModelStep({ state, update }: {
  state: WizardState; update: (p: Partial<WizardState>) => void;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [filter, setFilter] = useState<Filter>("all");
  const [search, setSearch] = useState("");
  const [sort, setSort] = useState<Sort>("source");
  const [flash, setFlash] = useState<string | null>(null);

  const applyLlm = (ids: string[]) => {
    if (!state.llm || !state.suggestions) return;
    const overrides = { ...state.kindOverrides };
    const grains = { ...(state.grainChoices ?? {}) };
    for (const c of state.llm.changes.filter((x) => ids.includes(`kind:${x.table}`))) {
      const t = state.suggestions.tables.find((x) => x.table === c.table || x.key === c.table);
      if (t && KINDS.includes(c.kind as TableKind)) overrides[t.key] = c.kind as TableKind;
    }
    for (const g of (state.llm.grain ?? []).filter((x) => ids.includes(`grain:${x.line}`))) {
      const hl = state.suggestions.header_lines?.find((x) => x.line_table.toLowerCase() === g.line.toLowerCase());
      if (hl) grains[hl.line] = g.choice;
    }
    update({ kindOverrides: overrides, grainChoices: grains });
  };

  const jump = (key: string) => {
    setFilter("all"); setSearch(""); setFlash(key);
    setTimeout(() => document.getElementById(`card-${key}`)?.scrollIntoView({ behavior: "smooth", block: "center" }), 50);
    setTimeout(() => setFlash(null), 2500);
  };

  const run = async () => {
    setBusy(true); setError(null);
    try {
      const r = await api.suggest(state.schema, false);
      update({ suggestions: r.suggestions, llm: r.llm });
    } catch (e) { setError((e as Error).message); }
    finally { setBusy(false); }
  };

  useEffect(() => { if (!state.suggestions) run(); }, []); // eslint-disable-line

  const s = state.suggestions;
  const pairs = activePairs(state);
  const skipped = skippedByGrain(state);
  const review = reviewItems(state);
  const reviewKeys = new Set(review.map((r) => r.key));
  const bus = useMemo(() => liveBusMatrix(state),
    [state.suggestions, state.kindOverrides, state.grainChoices, state.naming, state.schema, state.shared]); // eslint-disable-line
  const visible = (s?.tables ?? []).filter((t) => !t.history_of || filter === "all");
  const counts: Record<string, number> = { all: visible.length, review: reviewKeys.size };
  for (const t of visible) {
    const k = effectiveKind(t, state.kindOverrides);
    counts[k] = (counts[k] ?? 0) + 1;
  }
  const order: TableKind[] = ["fact", "bridge", "dimension", "lookup", "unknown", "exclude"];
  const q = search.trim().toLowerCase();
  const shown = visible
    .filter((t) => filter === "all" ? true : filter === "review" ? reviewKeys.has(t.key)
      : effectiveKind(t, state.kindOverrides) === filter)
    .filter((t) => !q || t.table.toLowerCase().includes(q) || t.key.includes(q))
    .slice()
    .sort((a, b) => sort === "name" ? a.table.localeCompare(b.table)
      : sort === "confidence" ? a.confidence - b.confidence
      : sort === "kind" ? order.indexOf(effectiveKind(a, state.kindOverrides)) - order.indexOf(effectiveKind(b, state.kindOverrides))
      : 0);
  return (
    <section>
      <h1>2. Facts &amp; dimensions</h1>
      <p className="muted">Rules-based suggestions. Change any table's type with the dropdown, or refine its grain, measures, keys and links with <b>Edit model</b>. The optional LLM review reads your current choices and only proposes changes; nothing changes until you apply them.</p>
      {busy && <p className="muted">Analyzing...</p>}
      {error && <p className="error">{error}</p>}

      <LlmPanel state={state} update={update} onApply={applyLlm} />

      {s && (
        <>
          <SharedPanel state={state} update={update} />
          <GrainPanel state={state} update={update} />
          <ReviewList items={review} onJump={jump} />

          <div className="toolbar" role="toolbar" aria-label="Filter tables">
            <div className="seg">
              {(["all", "review", "fact", "dimension", "lookup", "bridge", "unknown", "exclude"] as Filter[]).map((f) => (
                <button key={f} className={filter === f ? "on" : ""} aria-pressed={filter === f}
                  onClick={() => setFilter(f)}>{f === "review" ? "needs review" : f}
                  <span className="count">{counts[f] ?? 0}</span></button>
              ))}
            </div>
            <input aria-label="Search tables" placeholder="Search tables" value={search} onChange={(e) => setSearch(e.target.value)} />
            <select aria-label="Sort tables" value={sort} onChange={(e) => setSort(e.target.value as Sort)}>
              <option value="source">Source order</option>
              <option value="name">Name</option>
              <option value="confidence">Lowest confidence first</option>
              <option value="kind">Type</option>
            </select>
          </div>
          {shown.length === 0 && <p className="muted">No tables match.</p>}

          <div className="cards">
            {shown.map((t) => {
              const kind = effectiveKind(t, state.kindOverrides);
              const skip = skipped[t.key];
              const lineOf = pairs.find((p) => p.hl.line === t.key);
              return (
                <div key={t.key} id={`card-${t.key}`} className={`card table-card k-${kind}${flash === t.key ? " flash" : ""}`}>
                  <div className="row between">
                    <div>
                      <div className="tname">{t.table}</div>
                      <div className="muted small">{t.source} · {skip ? "no separate fact" : goldName(t, state)}</div>
                    </div>
                    <select aria-label={`Type of ${t.table}`} value={kind} onChange={(e) =>
                      update({ kindOverrides: { ...state.kindOverrides, [t.key]: e.target.value as TableKind } })}>
                      {KINDS.map((k) => <option key={k} value={k}>{k}</option>)}
                    </select>
                  </div>
                  <div className="conf"><div style={{ width: `${Math.round(t.confidence * 100)}%` }} /></div>
                  <div className="muted small">
                    confidence {Math.round(t.confidence * 100)}%
                    {state.kindOverrides[t.key] && <span className="badge">changed by you</span>}
                    {skip && <span className="badge info">{skip}</span>}
                    {lineOf && <span className="badge info">lines of {lineOf.hl.header_table}</span>}
                  </div>
                  {kind === "exclude" ? (
                    <p className="small muted">Left out of the warehouse: not loaded to bronze, silver or gold.</p>
                  ) : (
                    <>
                      <ul className="reasons">{t.reasons.map((r) => <li key={r}>{r}</li>)}</ul>
                      {t.grain.length > 0 && <p className="small"><b>Grain:</b> {t.grain.join(", ")}</p>}
                      {t.measures.length > 0 && <p className="small"><b>Measures:</b> {t.measures.join(", ")}</p>}
                      {kind === "fact" && <FactTypePicker t={t} state={state} update={update} />}
                      {kind === "bridge" && t.dimension_links.length > 1 && <BridgeGroupPicker t={t} state={state} update={update} />}
                      {t.dimension_links.length > 0 && (
                        <p className="small"><b>Links:</b> {t.dimension_links.map((l) =>
                          `${l.column} to ${l.dimension}${l.role ? ` (${l.role})` : ""}${l.inferred ? " *" : ""}`).join("; ")}</p>
                      )}
                      {t.degenerate_dims.length > 0 && <p className="small"><b>Degenerate dims:</b> {t.degenerate_dims.join(", ")}</p>}
                      <TableEditor t={t} kind={kind} state={state} update={update} />
                    </>
                  )}
                </div>
              );
            })}
          </div>
          <p className="muted small">* link inferred from column names, not a declared foreign key</p>

          <div className="card">
            <h2>Bus matrix</h2>
            <p className="muted small">Facts down the side, dimensions across. Follows your current choices.</p>
            <BusMatrix matrix={bus} />
          </div>
          {s.notes.length > 0 && (
            <div className="card">
              <h2>Notes</h2>
              {s.notes.map((n) => <p key={n} className="note">{n}</p>)}
            </div>
          )}
        </>
      )}
    </section>
  );
}

function ChipPicker({ label, columns, selected, onChange, min = 0 }: {
  label: string; columns: string[]; selected: string[]; onChange: (v: string[]) => void; min?: number;
}) {
  const toggle = (c: string) => {
    if (selected.includes(c)) {
      if (selected.length > min) onChange(selected.filter((x) => x !== c));
    } else onChange([...selected, c]);
  };
  return (
    <div className="field"><span>{label}</span>
      <div className="chips">
        {columns.map((c) => (
          <label key={c} className={`chip ${selected.includes(c) ? "on" : ""}`}>
            <input type="checkbox" checked={selected.includes(c)} onChange={() => toggle(c)} />{c}
          </label>
        ))}
        {columns.length === 0 && <span className="muted small">No columns in the schema.</span>}
      </div>
    </div>
  );
}

function TableEditor({ t, kind, state, update }: {
  t: TableSuggestion; kind: TableKind; state: WizardState; update: (p: Partial<WizardState>) => void;
}) {
  const [linkCol, setLinkCol] = useState("");
  const [linkDim, setLinkDim] = useState("");
  const [linkRole, setLinkRole] = useState("");
  const cols = columnList(t, state);
  const isDim = kind === "dimension" || kind === "lookup";
  const dims = (state.suggestions?.tables ?? []).filter((x) =>
    ["dimension", "lookup"].includes(effectiveKind(x, state.kindOverrides)));
  const setSug = (patch: Partial<TableSuggestion>) => {
    if (!state.suggestions) return;
    update({
      suggestions: {
        ...state.suggestions,
        tables: state.suggestions.tables.map((x) => x.key === t.key ? { ...x, ...patch } : x),
      },
    });
  };
  const addLink = () => {
    if (!linkCol || !linkDim) return;
    const target = dims.find((d) => d.key === linkDim);
    if (!target) return;
    const nk = target.natural_key ?? [];
    const link: DimLink = {
      column: linkCol, dimension: target.table, dimension_key: target.key,
      dim_column: nk.length === 1 ? nk[0] : null, role: linkRole.trim() || null, inferred: false,
    };
    setSug({ dimension_links: [...t.dimension_links, link] });
    setLinkRole("");
  };
  const removeLink = (i: number) =>
    setSug({ dimension_links: t.dimension_links.filter((_, j) => j !== i) });
  return (
    <details className="editor">
      <summary className="small muted">Edit model</summary>
      <div className="stack">
        {isDim && (
          <ChipPicker label="Natural key" columns={cols} selected={t.natural_key} min={1}
            onChange={(v) => setSug({ natural_key: v })} />
        )}
        {!isDim && kind !== "unknown" && kind !== "exclude" && (
          <>
            <ChipPicker label="Grain" columns={cols} selected={t.grain}
              onChange={(v) => setSug({ grain: v })} />
            <ChipPicker label="Measures" columns={cols} selected={t.measures}
              onChange={(v) => setSug({ measures: v })} />
            <ChipPicker label="Degenerate dims" columns={cols} selected={t.degenerate_dims}
              onChange={(v) => setSug({ degenerate_dims: v })} />
            <div className="field"><span>Dimension links</span>
              <div className="stack">
                {t.dimension_links.length === 0 && (
                  <span className="muted small">No links. Source columns are kept as attributes.</span>
                )}
                {t.dimension_links.map((l, i) => (
                  <div key={`${l.column}-${l.dimension_key ?? l.dimension}-${i}`} className="row between">
                    <span className="small"><code>{l.column}</code> to <b>{l.dimension}</b>
                      {l.role ? ` (${l.role})` : ""}{l.inferred ? " (inferred)" : ""}</span>
                    <button className="link" onClick={() => removeLink(i)}>remove</button>
                  </div>
                ))}
                <div className="row">
                  <select aria-label="Link column" value={linkCol} onChange={(e) => setLinkCol(e.target.value)}>
                    <option value="">column</option>
                    {cols.map((c) => <option key={c} value={c}>{c}</option>)}
                  </select>
                  <select aria-label="Link dimension" value={linkDim} onChange={(e) => setLinkDim(e.target.value)}>
                    <option value="">dimension</option>
                    {dims.filter((d) => d.key !== t.key).map((d) => (
                      <option key={d.key} value={d.key}>{d.table}</option>
                    ))}
                  </select>
                  <input aria-label="Link role" className="narrow" placeholder="role (optional)"
                    value={linkRole} onChange={(e) => setLinkRole(e.target.value)} />
                  <button className="ghost" disabled={!linkCol || !linkDim} onClick={addLink}>Add link</button>
                </div>
              </div>
            </div>
          </>
        )}
        {kind === "unknown" && (
          <p className="muted small">Choose fact, dimension, lookup or bridge to edit its settings, or exclude the table.</p>
        )}
      </div>
    </details>
  );
}

function BusMatrix({ matrix }: { matrix: Record<string, string[]> }) {
  const facts = Object.keys(matrix);
  const dims = [...new Set(facts.flatMap((f) => matrix[f]))].sort();
  if (facts.length === 0) return <p className="muted">No facts yet.</p>;
  return (
    <div className="scroll">
      <table className="grid matrix">
        <thead><tr><th></th>{dims.map((d) => <th key={d}>{d}</th>)}</tr></thead>
        <tbody>
          {facts.map((f) => (
            <tr key={f}><th>{f}</th>{dims.map((d) => <td key={d}>{matrix[f].includes(d) ? "●" : ""}</td>)}</tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function GrainPanel({ state, update }: { state: WizardState; update: (p: Partial<WizardState>) => void }) {
  const pairs = activePairs(state);
  if (pairs.length === 0) return null;
  const set = (line: string, choice: GrainChoice) =>
    update({ grainChoices: { ...(state.grainChoices ?? {}), [line]: choice } });
  return (
    <div className="card grain-panel" data-testid="grain-panel">
      <h2>Grain: header and line tables</h2>
      <p className="muted small">These tables come in pairs: a header (one row per invoice or order) and its lines. Pick what one fact row should mean.</p>
      {pairs.map(({ hl, choice }) => (
        <div key={hl.line} className="grain-row">
          <div className="grain-pair"><b>{hl.header_table}</b> + <b>{hl.line_table}</b>
            <span className="muted small"> joined on {hl.line_column}</span></div>
          <select aria-label={`Grain for ${hl.header_table} and ${hl.line_table}`} value={choice}
            onChange={(e) => set(hl.line, e.target.value as GrainChoice)}>
            {(["line", "allocate", "header", "both", "separate"] as GrainChoice[]).map((g) => (
              <option key={g} value={g}>{GRAIN_SHORT[g]}{g === "line" ? " (recommended)" : ""}</option>
            ))}
          </select>
          <p className="small grain-help">{GRAIN_HELP[choice]}
            {choice === "line" && hl.header_measures.length > 0 && (
              <> Left off: <b>{hl.header_measures.join(", ")}</b> (choose "header amounts shared out" or "both facts" to keep them).</>
            )}</p>
        </div>
      ))}
    </div>
  );
}

function ReviewList({ items, onJump }: { items: ReviewItem[]; onJump: (key: string) => void }) {
  if (items.length === 0) return null;
  return (
    <div className="card review-list" data-testid="review-list">
      <h2>Needs your review ({items.length})</h2>
      <ul>
        {items.map((r, i) => (
          <li key={`${r.key}-${i}`}>
            <button className="link" onClick={() => onJump(r.key)}>{r.table}</button>
            <span className="muted"> {r.text}</span>
          </li>
        ))}
      </ul>
    </div>
  );
}
