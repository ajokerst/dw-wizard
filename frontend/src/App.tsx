import { useEffect, useRef, useState } from "react";
import { api, download, mergeChecks, toProject } from "./api";
import type { AppConfig, Options, SampleTable, Schema, SourceInfo, WizardState } from "./types";
import SourcesStep from "./steps/SourcesStep";
import ModelStep from "./steps/ModelStep";
import NamingStep from "./steps/NamingStep";
import ScdStep from "./steps/ScdStep";
import KeysStep from "./steps/KeysStep";
import AccessStep from "./steps/AccessStep";
import MetricsStep from "./steps/MetricsStep";
import SampleStep from "./steps/SampleStep";
import DqStep from "./steps/DqStep";
import ContractsStep from "./steps/ContractsStep";
import OutputStep from "./steps/OutputStep";
import Lineage from "./Lineage";
import Welcome, { LayersMark } from "./Welcome";

type Theme = "auto" | "light" | "dark";
const THEME_KEY = "dw-wizard-theme";
const THEME_NEXT: Record<Theme, Theme> = { auto: "light", light: "dark", dark: "auto" };
const THEME_LABEL: Record<Theme, string> = { auto: "Theme: auto", light: "Theme: light", dark: "Theme: dark" };

function ThemeIcon({ theme }: { theme: Theme }) {
  const p = { width: 16, height: 16, viewBox: "0 0 24 24", fill: "none", stroke: "currentColor",
    strokeWidth: 2, strokeLinecap: "round" as const, "aria-hidden": true };
  if (theme === "light") return (
    <svg {...p}><circle cx="12" cy="12" r="4" />
      <path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4" /></svg>);
  if (theme === "dark") return <svg {...p}><path d="M20 14.5A8 8 0 0 1 9.5 4 8 8 0 1 0 20 14.5z" /></svg>;
  return <svg {...p}><circle cx="12" cy="12" r="9" /><path d="M12 3a9 9 0 0 1 0 18z" fill="currentColor" /></svg>;
}

function loadTheme(): Theme {
  try {
    const t = localStorage.getItem(THEME_KEY);
    if (t === "light" || t === "dark" || t === "auto") return t;
  } catch { /* storage blocked */ }
  return "auto";
}

const STEPS: { id: number; num: string; label: string; optional?: boolean }[] = [
  { id: 1, num: "1", label: "Bronze sources" },
  { id: 2, num: "2", label: "Facts & dims" },
  { id: 3, num: "3", label: "Naming", optional: true },
  { id: 4, num: "4", label: "SCD", optional: true },
  { id: 5, num: "4b", label: "Keys & rules", optional: true },
  { id: 6, num: "4c", label: "Privacy & access", optional: true },
  { id: 7, num: "5", label: "Sample test", optional: true },
  { id: 8, num: "6", label: "Data quality", optional: true },
  { id: 9, num: "6b", label: "Metrics", optional: true },
  { id: 10, num: "6c", label: "Contracts", optional: true },
  { id: 11, num: "7", label: "Output" },
];

export const EMPTY: WizardState = {
  name: "my_warehouse",
  schema: { tables: [], notes: [] }, sources: {}, suggestions: null, llm: null,
  kindOverrides: {}, grainChoices: {}, naming: null, scd: {}, target: "tsql",
  keys: { strategy: "identity", unknown_member: true, dedupe_silver: true, fold_lookups: true, junk_dims: true, readable_dims: true, audit_dim: false },
  facts: {}, shared: [], extracts: {}, latestColumns: {}, rules: [], checks: [],
  security: { limit_tables: false, limit_rows: false, roles: [], columns: [] }, metrics: [], questions: [],
  contracts: { on: false, owner: "", contact: "", purpose: "", refresh_hours: null, tables: null, sources: {}, promises: {}, published: null },
  output: { output: "sql", dq_framework: null, project_name: "my_warehouse" },
  samples: {}, samples2: {}, report: null,
};

const keyOf = (t: { source: string; schema_name: string; name: string }) =>
  `${t.source}.${t.schema_name}.${t.name}`.toLowerCase();

const STORE = "dw-wizard-state-v1";

const DESIGN_KEYS: (keyof WizardState)[] = ["schema", "suggestions", "kindOverrides", "grainChoices", "naming",
  "scd", "target", "keys", "facts", "shared", "extracts", "latestColumns", "rules", "security"];

function loadSaved(): WizardState {
  try {
    const raw = localStorage.getItem(STORE);
    if (raw) return { ...EMPTY, ...JSON.parse(raw) };
  } catch { /* storage blocked or bad JSON: start fresh */ }
  return EMPTY;
}

/** Project file (JSON) -> wizard state. */
function fromProject(p: Record<string, unknown>): WizardState {
  if (p.format !== "dw-wizard-project") throw new Error("Not a DW Wizard project file");
  const version = Number(p.version ?? 1);
  if (version > 1) throw new Error(`Project file version ${version} is newer than this app supports (1)`);
  return {
    ...EMPTY,
    name: (p.name as string) ?? EMPTY.name,
    schema: (p.schema as Schema) ?? EMPTY.schema,
    sources: (p.sources as Record<string, SourceInfo>) ?? {},
    suggestions: (p.suggestions as WizardState["suggestions"]) ?? null,
    kindOverrides: (p.kind_overrides as WizardState["kindOverrides"]) ?? {},
    grainChoices: (p.grain_choices as WizardState["grainChoices"]) ?? {},
    naming: (p.naming as WizardState["naming"]) ?? null,
    scd: (p.scd as WizardState["scd"]) ?? {},
    target: (p.target as WizardState["target"]) ?? "tsql",
    keys: { ...EMPTY.keys, ...(p.keys as object) },
    facts: (p.facts as WizardState["facts"]) ?? {},
    shared: (p.shared as WizardState["shared"]) ?? [],
    extracts: (p.extracts as WizardState["extracts"]) ?? {},
    latestColumns: (p.latest_columns as WizardState["latestColumns"]) ?? {},
    rules: (p.rules as WizardState["rules"]) ?? [],
    checks: (p.checks as WizardState["checks"]) ?? [],
    security: { ...EMPTY.security, ...(p.security as object) },
    metrics: (p.metrics as WizardState["metrics"]) ?? [],
    questions: (p.questions as WizardState["questions"]) ?? [],
    contracts: { ...EMPTY.contracts, ...(p.contracts as object) },
    output: { ...EMPTY.output, ...(p.output as object) },
  };
}

export default function App() {
  const [step, setStep] = useState(1);
  const [state, setState] = useState<WizardState>(loadSaved);
  const [options, setOptions] = useState<Options | null>(null);
  const [config, setConfig] = useState<AppConfig | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [autosaveNote, setAutosaveNote] = useState<string | null>(null);
  const fileRef = useRef<HTMLInputElement>(null);
  const [started, setStarted] = useState(false);
  const [theme, setTheme] = useState<Theme>(loadTheme);
  const [lineage, setLineage] = useState(false);

  useEffect(() => {
    document.documentElement.dataset.theme = theme;
    try { localStorage.setItem(THEME_KEY, theme); } catch { /* storage blocked */ }
  }, [theme]);

  useEffect(() => {
    const s = STEPS.find((x) => x.id === step);
    document.title = s ? `${s.num}. ${s.label} - DW Wizard` : "DW Wizard";
  }, [step]);

  useEffect(() => {
    api.options().then(setOptions).catch(() => setOptions(null));
    api.config().then(setConfig).catch(() => setConfig(null));
  }, []);

  // Step 3 is optional, so its default names are there without opening it. A project file saved
  // without them keeps the names its warehouse already has.
  const unnamed = useRef(false);
  useEffect(() => {
    if (state.naming || !state.suggestions || !state.schema.tables.length || unnamed.current) return;
    let live = true;
    api.naming(state.schema, "house", {}).then((naming) => {
      if (live) setState((s) => (s.naming || s.schema !== state.schema ? s : { ...s, naming }));
    }).catch(() => { /* step 3 shows the error */ });
    return () => { live = false; };
  }, [state.schema, state.suggestions, state.naming]);

  // Autosave so a refresh does not lose work. Large sample tables can exceed the
  // browser storage quota; fall back to saving the design only and say so.
  useEffect(() => {
    const save = () => {
      try {
        localStorage.setItem(STORE, JSON.stringify(state));
        setAutosaveNote(null);
      } catch {
        try {
          localStorage.setItem(STORE, JSON.stringify({ ...state, samples: {}, samples2: {}, report: null }));
          setAutosaveNote("Sample rows are too large for browser autosave. " +
            "The rest of your work is saved; use Save to keep the project file.");
        } catch {
          setAutosaveNote("Browser autosave failed (storage blocked or full). Use Save to keep your project.");
        }
      }
    };
    // Also save when the page closes, so a change made just before a reload is kept. Only while
    // a change is waiting: an idle tab must not overwrite newer work from another tab.
    let waiting = true;
    const flush = () => { if (waiting) { waiting = false; save(); } };
    const t = setTimeout(flush, 400);
    window.addEventListener("pagehide", flush);
    return () => { clearTimeout(t); window.removeEventListener("pagehide", flush); };
  }, [state]);

  // A changed design choice makes the test report stale. It, or new sample rows, also makes a
  // made-up second load stale (uploaded second load files are kept).
  const update = (patch: Partial<WizardState>) => setState((s) => {
    const changed = (k: keyof WizardState) => k in patch && JSON.stringify(patch[k]) !== JSON.stringify(s[k]);
    const redesigned = DESIGN_KEYS.some(changed);
    const next = { ...s, ...patch };
    if (redesigned && !("report" in patch)) next.report = null;
    if ((redesigned || changed("samples")) && s.secondChanges?.length) {
      next.secondChanges = [];
      next.samples2 = Object.fromEntries(Object.entries(next.samples2 ?? {}).filter(([, t]) => t.origin !== "made up"));
    }
    return next;
  });

  // A new bronze schema invalidates everything downstream (keeps name, target, output).
  // Rows already loaded stay for the tables that stay.
  const setSchema = (schema: Schema, sources: Record<string, SourceInfo>, samples: Record<string, SampleTable> = {}) =>
    setState((s) => {
      const keys = new Set(schema.tables.map(keyOf));
      const kept = Object.fromEntries(Object.entries({ ...s.samples, ...samples }).filter(([k]) => keys.has(k)));
      return { ...EMPTY, name: s.name, target: s.target, keys: s.keys, output: s.output,
        contracts: s.contracts, schema, sources, samples: kept };
    });

  // Better column types change what looks like a measure or a date, so the tables they touch get
  // fresh suggestions. Everything you chose stays.
  const setTypes = async (schema: Schema) => {
    const before = new Map(state.schema.tables.map((t) => [keyOf(t), JSON.stringify(t.columns)]));
    const touched = new Set(schema.tables.filter((t) => before.get(keyOf(t)) !== JSON.stringify(t.columns)).map(keyOf));
    if (!state.suggestions) { update({ schema, report: null }); return; }
    try {
      const { suggestions } = await api.suggest(schema, false);
      const old = new Map(state.suggestions.tables.map((t) => [t.key, t]));
      const patch: Partial<WizardState> = { schema, report: null, suggestions: { ...suggestions,
        tables: suggestions.tables.map((t) => touched.has(t.key) ? t : old.get(t.key) ?? t) } };
      if (state.checks.length) patch.checks = mergeChecks(await api.suggestChecks({ ...state, ...patch }), state.checks);
      update(patch);
      setNotice("Types changed. Steps 2 and 3 use them; step 3 flags any name that no longer fits its type.");
    } catch (e) { setNotice((e as Error).message); }
  };

  const canGo = (id: number) => {
    if (id === 1) return true;
    if (state.schema.tables.length === 0) return false;
    if (id >= 3 && !state.suggestions) return false;
    return true;
  };

  const saveProject = () => {
    const blob = new Blob([JSON.stringify(toProject(state), null, 2)], { type: "application/json" });
    download(blob, `${state.name || "project"}.dwwizard.json`);
  };
  const openProject = async (f: File) => {
    try {
      const opened = fromProject(JSON.parse(await f.text()));
      unnamed.current = !opened.naming && !!opened.suggestions;
      setState(opened);
      setStep(1);
      setStarted(true);
      setNotice(`Opened ${f.name}. Sample rows are not stored in project files; reload them in step 5.`);
    } catch (e) { setNotice(`Could not open ${f.name}: ${(e as Error).message}`); }
  };
  const newProject = () => {
    if (confirm("Start a new project? Unsaved changes are lost.")) { unnamed.current = false; setState(EMPTY); setStep(1); setStarted(false); }
  };

  const showWelcome = step === 1 && !started && state.schema.tables.length === 0;

  return (
    <div className="app">
      <header className="top">
        <div className="brand"><LayersMark /> DW Wizard{config?.version && <span className="version">v{config.version}</span>}</div>
        <ol className="stepper" aria-label="Wizard steps">
          {STEPS.map((s) => (
            <li key={s.id}>
              <button
                className={`step ${step === s.id ? "active" : ""} ${s.id < step ? "done" : ""} ${s.optional ? "optional" : ""}`}
                disabled={!canGo(s.id)}
                onClick={() => setStep(s.id)}
                aria-label={`Step ${s.num}: ${s.label}`}
                title={s.optional ? "Optional. It works without changes." : "Needed"}
              >
                <span className="num">{s.num}</span>
                <span className="lbl">{s.label}</span>
              </button>
            </li>
          ))}
        </ol>
        <div className="project row">
          <input aria-label="Project name" className="pname" value={state.name}
            onChange={(e) => update({ name: e.target.value, output: { ...state.output, project_name: e.target.value } })} />
          <button className="ghost" disabled={!state.suggestions} onClick={() => setLineage(true)}
            title={state.suggestions ? "See where every column comes from" : "Available once step 2 has suggestions"}>Lineage</button>
          <button className="ghost" onClick={saveProject}>Save</button>
          <button className="ghost" onClick={() => fileRef.current?.click()}>Open</button>
          <button className="ghost" onClick={newProject}>New</button>
          <button className="ghost icon" onClick={() => setTheme(THEME_NEXT[theme])} title={THEME_LABEL[theme]}
            aria-label={THEME_LABEL[theme]}><ThemeIcon theme={theme} /></button>
          <input ref={fileRef} type="file" accept=".json" hidden
            onChange={(e) => { const f = e.target.files?.[0]; if (f) openProject(f); e.target.value = ""; }} />
        </div>
      </header>

      <main className="content">
        {notice && <p className="note row between">{notice}<button className="link" onClick={() => setNotice(null)}>dismiss</button></p>}
        {autosaveNote && <p className="note row between">{autosaveNote}<button className="link" onClick={() => setAutosaveNote(null)}>dismiss</button></p>}
        {showWelcome && (
          <Welcome version={config?.version ?? null} onStart={() => setStarted(true)}
            onOpen={() => fileRef.current?.click()}
            onDemo={(schema, sources) => { setSchema(schema, sources); setStarted(true); setStep(2); }} />
        )}
        {step === 1 && !showWelcome && <SourcesStep schema={state.schema} sources={state.sources} samples={state.samples}
          onSchema={setSchema} onTypes={setTypes} />}
        {step === 2 && <ModelStep state={state} update={update} />}
        {step === 3 && <NamingStep state={state} update={update} config={config} />}
        {step === 4 && <ScdStep state={state} update={update} options={options} />}
        {step === 5 && <KeysStep state={state} update={update} config={config} options={options} />}
        {step === 6 && <AccessStep state={state} update={update} />}
        {step === 7 && <SampleStep state={state} update={update} config={config} />}
        {step === 8 && <DqStep state={state} update={update} config={config} goTo={setStep} />}
        {step === 9 && <MetricsStep state={state} update={update} />}
        {step === 10 && <ContractsStep state={state} update={update} />}
        {step === 11 && <OutputStep state={state} update={update} options={options} onSaveProject={saveProject} />}
      </main>

      {lineage && <Lineage state={state} theme={theme} onClose={() => setLineage(false)} />}
      {!showWelcome && <footer className="nav">
        <button className="ghost" disabled={step === 1} onClick={() => setStep(step - 1)}>Back</button>
        {STEPS[step - 1].optional
          ? <span className="muted small">Optional step. <button className="link" onClick={() => setStep(STEPS.length)}>Skip to Output</button></span>
          : <span className="muted">{state.schema.tables.length} bronze tables</span>}
        <button className="primary" disabled={step === STEPS.length || !canGo(step + 1)} onClick={() => setStep(step + 1)}>
          Next
        </button>
      </footer>}
    </div>
  );
}
