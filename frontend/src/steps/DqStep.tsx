import { useEffect, useMemo, useState } from "react";
import { api, mergeChecks } from "../api";
import type { AppConfig, Area, Check, CheckKind, CheckResult, Design, DqOverview, WizardState } from "../types";
import { newId } from "./KeysStep";

const CONDITION_OPS = ["=", "<>", ">", ">=", "<", "<=", "in", "not_in", "not_null", "contains", "starts_with"];

export default function DqStep({ state, update, config, goTo }: {
  state: WizardState; update: (p: Partial<WizardState>) => void; config: AppConfig | null; goTo: (n: number) => void;
}) {
  const [design, setDesign] = useState<Design | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const [over, setOver] = useState<DqOverview | null>(null);
  const [only, setOnly] = useState<Area | null>(null);

  // The defaults follow the design. Your switches, severities and own checks stay.
  useEffect(() => {
    api.design(state).then(setDesign).catch((e) => setError((e as Error).message));
    api.dqOverview(state).then(setOver).catch((e) => setError((e as Error).message));
    regenerate();
  }, []); // eslint-disable-line

  const regenerate = async (patch: Partial<WizardState> = {}) => {
    setBusy("generating checks"); setError(null);
    try {
      update({ ...patch, checks: mergeChecks(await api.suggestChecks({ ...state, ...patch }), state.checks) });
    } catch (e) { setError((e as Error).message); } finally { setBusy(null); }
  };

  const runOnSample = async () => {
    setBusy("running checks on the sample"); setError(null);
    try { update({ report: await api.test(state, true) }); }
    catch (e) { setError((e as Error).message); } finally { setBusy(null); }
  };

  const areaOf = (c: Check): Area => c.area ?? over?.area_of[c.kind] ?? "clean";
  const setAge = (source: string, value: string) => {
    const old = state.contracts.sources[source] ?? { owner: "", contact: "", on_break: "stop" as const, max_age_days: null };
    regenerate({ contracts: { ...state.contracts, sources: { ...state.contracts.sources,
      [source]: { ...old, max_age_days: Number(value) || null, any_age: value === "any" } } } });
  };
  const results = useMemo(() => new Map((state.report?.checks ?? []).map((r) => [r.id, r])), [state.report]);
  const byTable = useMemo(() => {
    const m = new Map<string, Check[]>();
    state.checks.filter((c) => !only || areaOf(c) === only).forEach((c) => m.set(c.table, [...(m.get(c.table) ?? []), c]));
    return [...m.entries()].sort(([a], [b]) => (a.startsWith("gold") ? 0 : 1) - (b.startsWith("gold") ? 0 : 1) || a.localeCompare(b));
  }, [state.checks, only, over]); // eslint-disable-line

  const setCheck = (c: Check) => update({ checks: state.checks.map((x) => (x.id === c.id ? c : x)) });
  const hasSamples = Object.keys(state.samples).length > 0;
  const on = state.checks.filter((c) => c.enabled).length;
  const failing = [...results.values()].filter((r) => !r.passed).length;

  return (
    <section>
      <h1>6. Data quality</h1>
      <p className="muted">Good data passes the five C's. The wizard made these checks from your design, and they run after every load. Turn any off, change severity, or add your own.</p>

      {over && <FiveCs over={over} checks={state.checks} areaOf={areaOf} results={results} only={only} setOnly={setOnly} goTo={goTo} state={state} />}
      {over && <Ages over={over} state={state} busy={!!busy} setAge={setAge} />}

      <div className="card">
        <div className="row between">
          <h2>{on} of {state.checks.length} checks on{only && over ? `, showing ${over.areas.find((a) => a.id === only)?.name}` : ""}</h2>
          <div className="row">
            <button className="ghost" disabled={!!busy} onClick={() => regenerate()}>Regenerate defaults</button>
            <button className="primary" disabled={!!busy || !hasSamples} onClick={runOnSample}>Run on sample data</button>
          </div>
        </div>
        {!hasSamples && <p className="muted small">Load sample rows in <button className="link" onClick={() => goTo(7)}>step 5</button> to run the checks.</p>}
        {state.report && results.size > 0 && (
          <p className={failing ? "note" : "muted small"}>Last run: {results.size - failing} passed, {failing} failed.</p>
        )}
        {busy && <p className="muted">Working: {busy}...</p>}
        {error && <p className="error">{error}</p>}
      </div>

      {design && <AddCheck design={design} kinds={config?.check_kinds ?? {}} onAdd={(c) => update({ checks: [...state.checks, c] })} />}

      {byTable.map(([table, checks]) => (
        <details key={table} className="card" open={byTable.length <= 6}>
          <summary className="row between"><b>{table}</b>
            <span className="muted small">{checks.filter((c) => c.enabled).length} on
              {(() => { const n = checks.filter((c) => c.enabled && results.get(c.id) && !results.get(c.id)!.passed).length;
                return n ? <span className="status fail"> {n} failing</span> : null; })()}</span></summary>
          <table className="grid checks">
            <tbody>
              {checks.map((c) => (
                <CheckRow key={c.id} c={c} result={results.get(c.id)} onChange={setCheck}
                  onDelete={() => update({ checks: state.checks.filter((x) => x.id !== c.id) })} />
              ))}
            </tbody>
          </table>
        </details>
      ))}
    </section>
  );
}

const BLANK = "not answered yet";

/** One tile per C: how its checks did, or what the wizard still needs from you. */
function FiveCs({ over, checks, areaOf, results, only, setOnly, goTo, state }: {
  over: DqOverview; checks: Check[]; areaOf: (c: Check) => Area; results: Map<string, CheckResult>;
  only: Area | null; setOnly: (a: Area | null) => void; goTo: (n: number) => void; state: WizardState;
}) {
  const open = over.sources.filter((s) => s.dates.length && !answered(state, s.name));
  return (
    <div className="five" data-testid="five-cs">
      {over.areas.map((a) => {
        const mine = checks.filter((c) => c.enabled && areaOf(c) === a.id);
        const ran = mine.map((c) => results.get(c.id)).filter((r): r is CheckResult => !!r);
        const good = ran.filter((r) => r.passed).length;
        const bad = mine.some((c) => c.severity === "error" && results.get(c.id) && !results.get(c.id)!.passed);
        const todo = a.id === "conformed" ? (over.apart.length ? `${over.apart.join(", ")} in more than one source` : "")
          : a.id === "current" && open.length ? `${open.length} question${open.length > 1 ? "s" : ""} below` : "";
        const none = a.id === "conformed" ? (over.sources.length > 1 ? "Nothing shared between your sources" : "You have one source, so nothing to match")
          : a.id === "current" ? "No age to check" : "No checks";
        return (
          <div key={a.id} className={`five-tile ${only === a.id ? "on" : ""}`}>
            <button className="five-main" aria-pressed={only === a.id} disabled={!mine.length}
              onClick={() => setOnly(only === a.id ? null : a.id)} title={mine.length ? "Show only these checks" : undefined}>
              <b>{a.name}</b>
              <span className="muted small">{a.what}</span>
              {ran.length > 0 ? <span className={`status ${good === ran.length ? "pass" : bad ? "fail" : "warn"}`}>{good} of {ran.length} passed</span>
                : mine.length > 0 ? <span className="small">{mine.length} check{mine.length > 1 ? "s" : ""}</span>
                : !todo && <span className="muted small">{none}</span>}
            </button>
            {todo && (a.id === "conformed"
              ? <button className="link small" onClick={() => goTo(2)}>{todo}: decide in step 2</button>
              : <span className="status warn">{todo}</span>)}
          </div>
        );
      })}
    </div>
  );
}

const answered = (state: WizardState, source: string) => {
  const s = state.contracts.sources[source];
  return !!s && (!!s.max_age_days || !!s.any_age);
};

function Ages({ over, state, busy, setAge }: {
  over: DqOverview; state: WizardState; busy: boolean; setAge: (source: string, value: string) => void;
}) {
  const words: Record<number, string> = { 1: "1 day", 2: "2 days", 3: "3 days", 7: "1 week", 14: "2 weeks", 31: "1 month", 92: "3 months" };
  return (
    <div className="card" data-testid="ages">
      <h2>How old may the data be?</h2>
      <p className="muted small">If the newest row is older, you get a warning. Think of a long weekend: daily data is often 3 or 4 days old on a Monday.</p>
      {over.sources.map((s) => {
        const p = state.contracts.sources[s.name];
        const days = p?.max_age_days ?? null;
        const list = [...new Set([1, 2, 3, 4, 7, 14, 31, 92, ...(days ? [days] : [])])].sort((a, b) => a - b);
        return (
          <label key={s.name} className="row gap age"><b>{s.name}</b>
            {s.dates.length === 0 ? <span className="muted small">has no date that says how recent it is, so it cannot be checked</span> : (<>
              <select aria-label={`How old may ${s.name} be`} disabled={busy} value={days ? String(days) : p?.any_age ? "any" : ""}
                onChange={(e) => setAge(s.name, e.target.value)}>
                <option value="">{BLANK}</option>
                {list.map((d) => <option key={d} value={d}>at most {words[d] ?? `${d} days`}</option>)}
                <option value="any">any age is fine</option>
              </select>
              <span className="muted small">by {s.dates.map((d) => d.replace(/^(gold|silver)\./, "")).join(", ")}</span></>)}
          </label>
        );
      })}
    </div>
  );
}

function CheckRow({ c, result, onChange, onDelete }: {
  c: Check; result?: CheckResult; onChange: (c: Check) => void; onDelete: () => void;
}) {
  return (
    <tr className={c.enabled ? "" : "dim-row"} data-testid="check-row">
      <td className="w-check"><input type="checkbox" aria-label={`Enable ${c.id}`} checked={c.enabled} onChange={(e) => onChange({ ...c, enabled: e.target.checked })} /></td>
      <td>
        <div>{c.description || `${c.kind} on ${c.columns.join(", ")}`}</div>
        <div className="muted small"><code>{c.kind}</code> {c.columns.join(", ")}{c.ref_table ? ` to ${c.ref_table}.${c.ref_column}` : ""}{c.origin === "user" ? " · yours" : ""}</div>
      </td>
      <td className="w-sev">
        <select aria-label="Severity" value={c.severity} onChange={(e) => onChange({ ...c, severity: e.target.value as Check["severity"] })}>
          <option value="error">error</option><option value="warn">warn</option>
        </select>
      </td>
      <td className="w-res">
        {result && (result.error ? <span className="status fail" title={result.error}>error</span>
          : result.passed ? <span className="status pass">pass</span>
          : <span className={`status ${c.severity === "warn" ? "warn" : "fail"}`}>{result.failures} failing</span>)}
      </td>
      <td className="w-del">{c.origin === "user" && <button className="link" onClick={onDelete}>remove</button>}</td>
    </tr>
  );
}

function AddCheck({ design, kinds, onAdd }: { design: Design; kinds: Record<string, string>; onAdd: (c: Check) => void }) {
  const tables = useMemo(() => [
    ...design.gold.map((g) => ({ name: `gold.${g.name}`, columns: g.columns.map((c) => c.name) })),
    ...design.silver.map((s) => ({ name: `silver.${s.name}`, columns: s.columns.map((c) => c.name) })),
  ], [design]);
  const [open, setOpen] = useState(false);
  const [table, setTable] = useState(tables[0]?.name ?? "");
  const [kind, setKind] = useState<CheckKind>("not_null");
  const [cols, setCols] = useState<string[]>([]);
  const [p, setP] = useState({ ref_table: "", ref_column: "", values: "", min: "", max: "", days: "1", op: "=", value: "", severity: "error" });
  const t = tables.find((x) => x.name === table) ?? tables[0];
  const ref = tables.find((x) => x.name === p.ref_table);
  const multi = kind === "not_null" || kind === "unique";
  const needsCol = kind !== "row_count";

  const add = () => {
    if (!t || (needsCol && cols.length === 0)) return;
    onAdd({
      id: `user_${newId()}`, table: t.name, kind, columns: needsCol ? cols : [], origin: "user", enabled: true,
      severity: p.severity as Check["severity"], description: "",
      ref_table: kind === "relationship" ? p.ref_table : null, ref_column: kind === "relationship" ? p.ref_column : null,
      values: (kind === "accepted_values" || (kind === "condition" && ["in", "not_in"].includes(p.op)))
        ? p.values.split(",").map((v) => v.trim()).filter(Boolean) : [],
      min: kind === "range" || kind === "row_count" ? p.min || null : null,
      max: kind === "range" || kind === "row_count" ? p.max || null : null,
      max_age_days: kind === "freshness" ? Number(p.days) || 1 : null,
      op: kind === "condition" ? p.op : null, value: kind === "condition" ? p.value : null,
    });
    setCols([]); setOpen(false);
  };

  if (!open) return <button className="ghost add-check" onClick={() => setOpen(true)}>+ Add a check</button>;
  return (
    <div className="card form">
      <h2>New check</h2>
      <label className="field"><span>Table</span>
        <select aria-label="Check table" value={t?.name} onChange={(e) => { setTable(e.target.value); setCols([]); }}>
          {tables.map((x) => <option key={x.name} value={x.name}>{x.name}</option>)}
        </select></label>
      <label className="field"><span>Check</span>
        <select aria-label="Check type" value={kind} onChange={(e) => { setKind(e.target.value as CheckKind); setCols([]); }}>
          {Object.entries(kinds).map(([k, v]) => <option key={k} value={k}>{v}</option>)}
        </select></label>
      {needsCol && (
        <div className="field"><span>{multi ? "Columns" : "Column"}</span>
          <div className="chips">
            {(t?.columns ?? []).map((c) => (
              <label key={c} className={`chip ${cols.includes(c) ? "on" : ""}`}>
                <input type="checkbox" checked={cols.includes(c)}
                  onChange={(e) => setCols(e.target.checked ? (multi ? [...cols, c] : [c]) : cols.filter((x) => x !== c))} />{c}
              </label>
            ))}
          </div>
        </div>
      )}
      {kind === "relationship" && (<>
        <label className="field"><span>Must exist in</span>
          <select value={p.ref_table} onChange={(e) => setP({ ...p, ref_table: e.target.value, ref_column: "" })}>
            <option value="">choose a table</option>
            {tables.map((x) => <option key={x.name} value={x.name}>{x.name}</option>)}
          </select></label>
        {ref && <label className="field"><span>Column</span>
          <select value={p.ref_column} onChange={(e) => setP({ ...p, ref_column: e.target.value })}>
            <option value="">choose a column</option>
            {ref.columns.map((c) => <option key={c} value={c}>{c}</option>)}
          </select></label>}
      </>)}
      {(kind === "accepted_values") && <label className="field"><span>Allowed values</span>
        <input value={p.values} placeholder="A, B, C" onChange={(e) => setP({ ...p, values: e.target.value })} /></label>}
      {(kind === "range" || kind === "row_count") && (<>
        <label className="field"><span>Minimum</span><input value={p.min} onChange={(e) => setP({ ...p, min: e.target.value })} /></label>
        <label className="field"><span>Maximum</span><input value={p.max} onChange={(e) => setP({ ...p, max: e.target.value })} /></label>
      </>)}
      {kind === "freshness" && <label className="field"><span>Max age (days)</span>
        <input type="number" min={1} value={p.days} onChange={(e) => setP({ ...p, days: e.target.value })} /></label>}
      {kind === "condition" && (<>
        <label className="field"><span>Every row must have it</span>
          <select value={p.op} onChange={(e) => setP({ ...p, op: e.target.value })}>
            {CONDITION_OPS.map((o) => <option key={o} value={o}>{o.replace("_", " ")}</option>)}
          </select></label>
        {["in", "not_in"].includes(p.op) ? <label className="field"><span>Values</span>
          <input value={p.values} placeholder="A, B" onChange={(e) => setP({ ...p, values: e.target.value })} /></label>
          : p.op !== "not_null" && <label className="field"><span>Value</span>
          <input value={p.value} onChange={(e) => setP({ ...p, value: e.target.value })} /></label>}
      </>)}
      <label className="field"><span>Severity</span>
        <select value={p.severity} onChange={(e) => setP({ ...p, severity: e.target.value })}>
          <option value="error">error (stops the run)</option><option value="warn">warn (report only)</option>
        </select></label>
      <div className="row">
        <button className="primary" disabled={(needsCol && cols.length === 0) || (kind === "relationship" && !p.ref_column)} onClick={add}>Add check</button>
        <button className="ghost" onClick={() => setOpen(false)}>Cancel</button>
      </div>
    </div>
  );
}
