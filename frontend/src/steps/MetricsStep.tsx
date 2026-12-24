import { useEffect, useRef, useState } from "react";
import { api } from "../api";
import type {
  Metric, MetricFilter, MetricKind, MetricTable, MetricsInfo, MetricsPreview, Question, WizardState,
} from "../types";
import { newId } from "./KeysStep";

const KINDS: { kind: MetricKind; label: string }[] = [
  { kind: "count", label: "Count of rows" },
  { kind: "sum", label: "Sum of" },
  { kind: "average", label: "Average of" },
  { kind: "count_distinct", label: "Number of different" },
  { kind: "min", label: "Smallest" },
  { kind: "max", label: "Largest" },
  { kind: "ratio", label: "One number divided by another" },
  { kind: "difference", label: "One number minus another" },
];
const OPS: { op: string; label: string }[] = [
  { op: "=", label: "is" }, { op: "<>", label: "is not" }, { op: ">", label: "is more than" },
  { op: ">=", label: "is at least" }, { op: "<", label: "is less than" }, { op: "<=", label: "is at most" },
  { op: "in", label: "is one of" }, { op: "not_in", label: "is not one of" }, { op: "contains", label: "contains" },
  { op: "starts_with", label: "starts with" }, { op: "not_null", label: "is filled in" }, { op: "is_null", label: "is empty" },
];
const combined = (k: MetricKind) => k === "ratio" || k === "difference";
const words = (s: string) => { const t = s.replace(/_/g, " "); return t.charAt(0).toUpperCase() + t.slice(1); };

function cell(v: unknown, format: string): string {
  if (v === null || v === undefined) return "empty";
  if (!format) return String(v);
  const n = Number(v);
  if (Number.isNaN(n)) return String(v);
  if (format === "percent") return `${(n * 100).toLocaleString(undefined, { maximumFractionDigits: 1 })}%`;
  const digits = format === "whole" ? 0 : 2;
  return n.toLocaleString(undefined, { minimumFractionDigits: digits, maximumFractionDigits: digits });
}

function ResultTable({ result }: { result: MetricsPreview }) {
  return (
    <div aria-live="polite">
      {result.columns.length > 0 && result.rows.length > 0 && (
        <div className="scroll">
          <table className="grid tiny">
            <thead><tr>{result.columns.map((c, i) => <th key={c} className={result.formats[i] ? "num-col" : ""}>{result.formats[i] ? c : words(c)}</th>)}</tr></thead>
            <tbody>
              {result.rows.map((r, i) => (
                <tr key={i}>{r.map((v, j) => <td key={j} className={result.formats[j] ? "num-col" : ""}>{cell(v, result.formats[j])}</td>)}</tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {result.message && <p className="note small">{result.message}</p>}
      {result.notes.map((n) => <p key={n} className="muted small">{n}</p>)}
    </div>
  );
}

export default function MetricsStep({ state, update }: { state: WizardState; update: (p: Partial<WizardState>) => void }) {
  const [info, setInfo] = useState<MetricsInfo | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const [editing, setEditing] = useState<Metric | null>(null);
  const [results, setResults] = useState<Record<string, MetricsPreview>>({});
  const latest = useRef(state);
  latest.current = state;

  useEffect(() => {
    let live = true;
    const t = setTimeout(() => {
      api.metrics(state).then((x) => { if (live) { setInfo(x); setError(null); } })
        .catch((e) => { if (live) setError((e as Error).message); });
    }, 200);
    return () => { live = false; clearTimeout(t); };
  }, [state.schema, state.suggestions, state.kindOverrides, state.grainChoices, state.naming, state.scd, // eslint-disable-line
    state.keys, state.facts, state.rules, state.target, state.metrics, state.questions]);

  // Results on screen go stale when a definition changes.
  useEffect(() => { setResults({}); }, [state.metrics, state.questions]);

  const byId = new Map(state.metrics.map((m) => [m.id, m]));

  const addQuestion = async () => {
    const q = text.trim();
    if (!q || busy) return;
    setBusy(true);
    let found: { metrics: string[]; by: string[]; add: Metric[] } = { metrics: [], by: [], add: [] };
    try { found = await api.matchQuestion(state, q); setError(null); }
    catch (e) { setError((e as Error).message); }
    const now = latest.current;
    const have = new Set(now.metrics.map((m) => m.id));
    update({
      metrics: [...now.metrics, ...found.add.filter((m) => !have.has(m.id))],
      questions: [...now.questions, { id: `q_${newId()}`, text: q, metrics: found.metrics, by: found.by }],
    });
    setText(""); setBusy(false);
  };

  const setQuestion = (q: Question) => update({ questions: state.questions.map((x) => (x.id === q.id ? q : x)) });

  const run = async (key: string, metricIds: string[], questionId?: string) => {
    try {
      const got = await api.previewMetrics(state, metricIds, questionId);
      setResults((r) => ({ ...r, [key]: got }));
    } catch (e) {
      setResults((r) => ({ ...r, [key]: { columns: [], formats: [], rows: [], notes: [], message: (e as Error).message } }));
    }
  };

  const save = (m: Metric) => {
    update({ metrics: byId.has(m.id) ? state.metrics.map((x) => (x.id === m.id ? m : x)) : [...state.metrics, m] });
    setEditing(null);
  };

  const remove = (m: Metric) => {
    const users = state.metrics.filter((x) => x.top === m.id || x.bottom === m.id);
    if (users.length && !window.confirm(`${users.map((x) => x.name).join(", ")} uses "${m.name}" and will stop working. Delete it?`)) return;
    if (editing?.id === m.id) setEditing(null);
    update({
      metrics: state.metrics.filter((x) => x.id !== m.id),
      questions: state.questions.map((q) => ({ ...q, metrics: q.metrics.filter((i) => i !== m.id) })),
    });
  };

  const ideas = info?.suggestions ?? [];
  const blank = (): Metric => ({
    id: `m_${newId()}`, name: "", kind: "sum", table: info?.tables[0]?.name ?? "", column: null, filters: [],
    top: null, bottom: null, format: "number", description: "", enabled: true,
  });
  const editor = editing && info && (
    <Editor key={editing.id} start={editing} tables={info.tables} metrics={state.metrics} onSave={save} onCancel={() => setEditing(null)} />
  );

  return (
    <section>
      <h1>6b. Metrics</h1>
      <p className="muted">Write what people ask. The wizard says whether your design can answer it. No SQL.</p>
      {error && <p className="error" role="alert">{error}</p>}

      <div className="card">
        <h2>What do people need to know?</h2>
        <form className="ask" onSubmit={(e) => { e.preventDefault(); addQuestion(); }}>
          <input aria-label="New question" value={text} placeholder="Which customers are losing us money?"
            onChange={(e) => setText(e.target.value)} />
          <button className="primary" type="submit" disabled={!text.trim() || busy}>Add question</button>
        </form>
        {state.questions.map((q) => {
          const status = info?.questions[q.id];
          // Every column has a label here, also one the picked numbers cannot reach.
          const labels = new Map([...(info?.tables ?? []).flatMap((t) => t.dimensions), ...(status?.by_options ?? [])]
            .map((o) => [o.path, o.label]));
          return (
            <div key={q.id} className="rule" data-testid="question">
              <div className="row between">
                <b className="wrap">{q.text}</b>
                <button className="link" aria-label={`Delete question ${q.text}`}
                  onClick={() => update({ questions: state.questions.filter((x) => x.id !== q.id) })}>delete</button>
              </div>
              <p className="answer" aria-live="polite">
                {!status ? <span className="muted small">Checking...</span>
                  : status.status === "ready" ? <span className="status pass">Ready</span>
                  : <span className="status warn wrap">Needs: {status.needs.join("; ")}</span>}
              </p>
              <div className="row pick">
                <span className="muted small">Numbers</span>
                {q.metrics.map((id) => (
                  <button key={id} className="chip on" aria-label={`Remove ${byId.get(id)?.name ?? "metric"}`}
                    onClick={() => setQuestion({ ...q, metrics: q.metrics.filter((x) => x !== id) })}>{byId.get(id)?.name ?? "deleted"} x</button>
                ))}
                <select aria-label="Add a number to this question" value=""
                  onChange={(e) => e.target.value && setQuestion({ ...q, metrics: [...q.metrics, e.target.value] })}>
                  <option value="">+ add</option>
                  {state.metrics.filter((m) => !q.metrics.includes(m.id)).map((m) => <option key={m.id} value={m.id}>{m.name}</option>)}
                </select>
              </div>
              <div className="row pick">
                <span className="muted small">By</span>
                {q.by.map((path) => (
                  <button key={path} className="chip on" aria-label={`Remove ${labels.get(path) ?? path}`}
                    onClick={() => setQuestion({ ...q, by: q.by.filter((x) => x !== path) })}>{labels.get(path) ?? path} x</button>
                ))}
                <select aria-label="Split the answer by" value=""
                  onChange={(e) => e.target.value && setQuestion({ ...q, by: [...q.by, e.target.value] })}>
                  <option value="">+ add</option>
                  {(status?.by_options ?? []).filter((o) => !q.by.includes(o.path)).map((o) => <option key={o.path} value={o.path}>{o.label}</option>)}
                </select>
              </div>
              <button className="ghost" disabled={status?.status !== "ready"} onClick={() => run(q.id, [], q.id)}>Try it on sample rows</button>
              {results[q.id] && <ResultTable result={results[q.id]} />}
            </div>
          );
        })}
      </div>

      <div className="card">
        <div className="row between">
          <h2>Numbers the business uses</h2>
          <div className="row">
            {ideas.length > 0 && <button className={state.metrics.length ? "ghost" : "primary"}
              onClick={() => update({ metrics: [...state.metrics, ...ideas] })}>Add suggestions ({ideas.length})</button>}
            <button className="ghost" disabled={!info?.tables.length} onClick={() => setEditing(blank())}>New number</button>
          </div>
        </div>
        {info && info.tables.length === 0 && <p className="note">The design has no fact tables yet. Mark one in step 2.</p>}
        {state.metrics.length === 0 && ideas.length > 0 && <p className="muted">Start with the suggestions, then change what you like.</p>}
        {editing && !byId.has(editing.id) && editor}
        {state.metrics.map((m) => {
          const probs = info?.problems[m.id] ?? [];
          return (
            <div key={m.id} className={`rule ${m.enabled ? "" : "off"}`} data-testid="metric">
              <div className="row between">
                <label className="check">
                  <input type="checkbox" checked={m.enabled} aria-label={`Use ${m.name}`}
                    onChange={(e) => update({ metrics: state.metrics.map((x) => (x.id === m.id ? { ...m, enabled: e.target.checked } : x)) })} />
                  <b className="wrap">{m.name}</b>
                </label>
                <span className="row">
                  <button className="link" aria-label={`Try ${m.name}`} disabled={probs.length > 0} onClick={() => run(m.id, [m.id])}>try</button>
                  <button className="link" aria-label={`Edit ${m.name}`} onClick={() => setEditing(m)}>edit</button>
                  <button className="link" aria-label={`Duplicate ${m.name}`}
                    onClick={() => update({ metrics: [...state.metrics, { ...m, id: `m_${newId()}`, name: `${m.name} copy` }] })}>duplicate</button>
                  <button className="link" aria-label={`Delete ${m.name}`} onClick={() => remove(m)}>delete</button>
                </span>
              </div>
              <div className="muted small wrap">{info?.sentences[m.id] ?? ""}</div>
              {probs.map((p) => <p key={p} className="note small">{p}</p>)}
              {results[m.id] && <ResultTable result={results[m.id]} />}
              {editing?.id === m.id && editor}
            </div>
          );
        })}
      </div>
    </section>
  );
}

function Editor({ start, tables, metrics, onSave, onCancel }: {
  start: Metric; tables: MetricTable[]; metrics: Metric[]; onSave: (m: Metric) => void; onCancel: () => void;
}) {
  const [m, setM] = useState<Metric>(start);
  const set = (p: Partial<Metric>) => setM((x) => ({ ...x, ...p }));
  const table = tables.find((t) => t.name.toLowerCase() === m.table.toLowerCase());
  const usable = (t: MetricTable | undefined, kind: MetricKind) => (t?.columns ?? []).filter((c) =>
    kind === "sum" ? c.can_sum : kind === "average" ? c.can_average
      : kind === "count_distinct" ? c.role !== "measure" : c.type === "number" && c.can_average || c.type === "date");
  const columns = usable(table, m.kind);
  const others = metrics.filter((x) => x.id !== m.id);
  const where = [
    ...(table?.columns ?? []).map((c) => ({ path: c.name, label: c.label, type: c.type })),
    ...(table?.dimensions ?? []),
  ];
  const setFilter = (i: number, p: Partial<MetricFilter>) => set({ filters: m.filters.map((f, j) => (j === i ? { ...f, ...p } : f)) });

  const changeKind = (kind: MetricKind) => {
    const keep = usable(table, kind).some((c) => c.name === m.column);
    set({
      kind, column: kind === "count" || combined(kind) || !keep ? null : m.column,
      table: combined(kind) ? "" : m.table || tables[0]?.name || "",
      filters: combined(kind) ? [] : m.filters,
      format: kind === "ratio" ? "percent" : kind === "count" || kind === "count_distinct" ? "whole" : m.format === "percent" ? "number" : m.format,
    });
  };

  const complete = m.name.trim() !== "" && (combined(m.kind) ? !!m.top && !!m.bottom
    : !!m.table && (m.kind === "count" || !!m.column));

  const pickMetric = (side: "top" | "bottom", name: string) => (
    <select aria-label={name} value={m[side] ?? ""} onChange={(e) => set({ [side]: e.target.value || null })}>
      <option value="">choose a number</option>
      {others.map((x) => <option key={x.id} value={x.id}>{x.name}</option>)}
    </select>
  );

  return (
    <form className="form editor" data-testid="metric-editor"
      onSubmit={(e) => { e.preventDefault(); if (complete) onSave({ ...m, name: m.name.trim(),
        filters: m.filters.map((f) => ({ ...f, values: f.values.map((v) => v.trim()).filter(Boolean) })) }); }}>
      <label className="field"><span>Name</span>
        <input aria-label="Name" autoFocus value={m.name} placeholder="On-time %" onChange={(e) => set({ name: e.target.value })} /></label>
      <div className="row sentence">
        <select aria-label="Calculation" value={m.kind} onChange={(e) => changeKind(e.target.value as MetricKind)}>
          {KINDS.map((k) => <option key={k.kind} value={k.kind}>{k.label}</option>)}
        </select>
        {!combined(m.kind) && (<>
          {m.kind !== "count" && (
            <select aria-label="Column" value={m.column ?? ""} onChange={(e) => set({ column: e.target.value || null })}>
              <option value="">choose a column</option>
              {columns.map((c) => <option key={c.name} value={c.name}>{c.label}</option>)}
            </select>
          )}
          <span>in</span>
          <select aria-label="Table" value={table?.name ?? ""} onChange={(e) => set({ table: e.target.value, column: null, filters: [] })}>
            {!table && <option value="">choose a table</option>}
            {tables.map((t) => <option key={t.name} value={t.name}>{t.label}</option>)}
          </select>
        </>)}
        {m.kind === "ratio" && <>{pickMetric("top", "Top number")}<span>divided by</span>{pickMetric("bottom", "Bottom number")}</>}
        {m.kind === "difference" && <>{pickMetric("top", "First number")}<span>minus</span>{pickMetric("bottom", "Number to subtract")}</>}
      </div>
      {!combined(m.kind) && (<>
        {m.filters.map((f, i) => {
          const list = f.op === "in" || f.op === "not_in";
          const none = f.op === "is_null" || f.op === "not_null";
          return (
            <div key={i} className="row sentence">
              <span>{i === 0 ? "where" : "and"}</span>
              <select aria-label="Filter column" value={f.column} onChange={(e) => setFilter(i, { column: e.target.value })}>
                {!where.some((c) => c.path === f.column) && <option value={f.column}>{f.column}</option>}
                {where.map((c) => <option key={c.path} value={c.path}>{c.label}</option>)}
              </select>
              <select aria-label="Filter test" value={f.op} onChange={(e) => setFilter(i, { op: e.target.value })}>
                {OPS.map((o) => <option key={o.op} value={o.op}>{o.label}</option>)}
              </select>
              {!none && (list
                ? <input aria-label="Filter values" placeholder="A, B" value={f.values.join(",")}
                    onChange={(e) => setFilter(i, { values: e.target.value.split(",") })} />
                : <input aria-label="Filter value" value={f.value ?? ""} onChange={(e) => setFilter(i, { value: e.target.value })} />)}
              <button type="button" className="link" aria-label="Remove condition"
                onClick={() => set({ filters: m.filters.filter((_, j) => j !== i) })}>remove</button>
            </div>
          );
        })}
        <button type="button" className="link" disabled={!where.length}
          onClick={() => set({ filters: [...m.filters, {
            column: (where.find((c) => c.type === "text") ?? where[0]).path, op: "=", value: "", values: [] }] })}>+ only count rows where...</button>
      </>)}
      <label className="field"><span>Show as</span>
        <select aria-label="Show as" value={m.format} onChange={(e) => set({ format: e.target.value as Metric["format"] })}>
          <option value="whole">Whole number</option><option value="number">Number with decimals</option>
          <option value="currency">Money</option><option value="percent">Percent</option>
        </select></label>
      <div className="row">
        <button type="submit" className="primary" disabled={!complete}>Save</button>
        <button type="button" className="ghost" onClick={onCancel}>Cancel</button>
      </div>
    </form>
  );
}
