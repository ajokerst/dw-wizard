import type {
  AppConfig, Check, Comparison, Design, LlmDetection, LlmReview, LlmTarget, NamingResult, NamingStandard, Options, SampleTable, Schema, Suggestions,
  TestReport, TypeReport, WizardState,
} from "./types";

async function call<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(path, init);
  const body = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(body.detail ? (typeof body.detail === "string" ? body.detail : JSON.stringify(body.detail)) : `HTTP ${res.status}`);
  return body as T;
}

const json = (data: unknown): RequestInit => ({
  method: "POST",
  headers: { "Content-Type": "application/json" },
  body: JSON.stringify(data),
});

/** The project document the back end understands (no row data, no passwords, no sample payloads). */
export function toProject(s: WizardState) {
  // Pasted JSON payloads can contain real data: keep them in the browser only.
  const sources = Object.fromEntries(
    Object.entries(s.sources ?? {}).map(([k, v]) => [k, { ...v, payload: undefined }]));
  return {
    format: "dw-wizard-project", version: 1, name: s.name,
    schema: s.schema, sources, suggestions: s.suggestions,
    kind_overrides: s.kindOverrides, grain_choices: s.grainChoices ?? {}, naming: s.naming, scd: s.scd, target: s.target,
    keys: s.keys, facts: s.facts, extracts: s.extracts ?? {}, latest_columns: s.latestColumns ?? {}, rules: s.rules, checks: s.checks, output: s.output,
  };
}

export const api = {
  options: () => call<Options>("/api/options"),
  config: () => call<AppConfig>("/api/config"),
  sample: () => call<Schema>("/api/samples/logistics"),
  sampleData: () => call<Record<string, SampleTable>>("/api/samples/logistics/data"),
  uploadCsv: (file: File, source: string) => {
    const fd = new FormData();
    fd.append("file", file);
    return call<Schema>(`/api/bronze/csv?source=${encodeURIComponent(source)}`, { method: "POST", body: fd });
  },
  dataFile: (file: File, source: string) => {
    const fd = new FormData();
    fd.append("file", file);
    return call<{ schema: Schema; samples: Record<string, SampleTable>; types: TypeReport;
      files: Record<string, Record<string, string>> }>(
      `/api/bronze/datafile?source=${encodeURIComponent(source)}`, { method: "POST", body: fd });
  },
  columnTypes: (schema: Schema, connection: Record<string, unknown> | null, fullScan: boolean, samples: Record<string, SampleTable>) =>
    call<TypeReport>("/api/types", json({ schema, connection, full_scan: fullScan, samples: connection ? {} : samples })),
  connect: (req: Record<string, unknown>) => call<Schema>("/api/bronze/connect", json(req)),
  jsonSource: (name: string, payload: unknown, source: string) =>
    call<Schema>("/api/bronze/json", json({ name, payload, source })),
  suggest: (schema: Schema, useLlm: boolean) =>
    call<{ suggestions: Suggestions; llm: LlmReview }>(`/api/suggest?use_llm=${useLlm}`, json(schema)),
  llmDetect: (schema: Schema, suggestions: Suggestions | null, customUrl?: string, customKey?: string) =>
    call<LlmDetection>("/api/llm/detect", json({ schema, suggestions, custom_url: customUrl || null, custom_key: customKey || null })),
  llmReview: (schema: Schema, suggestions: Suggestions, target: LlmTarget | null,
    kindOverrides: Record<string, string> = {}, grainChoices: Record<string, string> = {}) =>
    call<LlmReview>("/api/llm/review", json({
      schema, suggestions, target, kind_overrides: kindOverrides, grain_choices: grainChoices })),
  standardize: (schema: Schema) => call<NamingResult>("/api/standardize", json(schema)),
  naming: (schema: Schema, standard: NamingStandard, abbreviations: Record<string, string>, shorten = false) =>
    call<NamingResult>("/api/naming", json({ schema, standard, abbreviations, shorten })),
  importAbbreviations: (file: File) => {
    const fd = new FormData();
    fd.append("file", file);
    return call<{ abbreviations: Record<string, string>; skipped: string[] }>("/api/naming/abbreviations", { method: "POST", body: fd });
  },
  checkNames: (schema: Schema, naming: NamingResult) =>
    call<Record<string, Record<string, string>>>("/api/naming/check", json({ schema, naming })),
  lineage: async (s: WizardState, theme: string): Promise<string> => {
    const res = await fetch("/api/lineage", json({ project: toProject(s), theme }));
    if (!res.ok) throw new Error((await res.json().catch(() => ({}))).detail ?? `HTTP ${res.status}`);
    return res.text();
  },
  compare: (s: WizardState, connection: Record<string, unknown>) =>
    call<Comparison>("/api/compare", json({ project: toProject(s), connection })),
  design: (s: WizardState) => call<Design>("/api/design", json(toProject(s))),
  sampleLive: (connection: Record<string, unknown>, tables: [string, string][], rows: number) =>
    call<Record<string, SampleTable>>("/api/sample/live", json({ connection, tables, rows })),
  sampleCsv: (file: File) => {
    const fd = new FormData();
    fd.append("file", file);
    return call<SampleTable>("/api/sample/csv", { method: "POST", body: fd });
  },
  sampleJson: (entity: string, payload: unknown, source: string) =>
    call<Record<string, SampleTable>>("/api/sample/json", json({ entity, payload, source })),
  test: (s: WizardState, useProjectChecks: boolean) =>
    call<TestReport>("/api/test", json({ project: toProject(s), samples: s.samples,
      samples2: s.samples2 ?? {}, use_project_checks: useProjectChecks })),
  suggestChecks: (s: WizardState) =>
    call<Check[]>("/api/dq/suggest", json({ project: toProject(s), sample_values: s.report?.sample_values ?? {} })),
  outputFiles: (s: WizardState) =>
    call<{ files: Record<string, string> }>("/api/output/files", json({ project: toProject(s), report: s.report })),
  outputZip: async (s: WizardState): Promise<Blob> => {
    const res = await fetch("/api/output/zip", json({ project: toProject(s), report: s.report }));
    if (!res.ok) {
      const body = await res.json().catch(() => ({}));
      throw new Error(body.detail ? String(body.detail) : `HTTP ${res.status}`);
    }
    return res.blob();
  },
};

/** Fresh default checks, keeping your on/off and severity choices and the checks you added. */
export function mergeChecks(fresh: Check[], mine: Check[]): Check[] {
  const old = new Map(mine.map((c) => [c.id, c]));
  return [...fresh.map((c) => {
    const prev = old.get(c.id);
    return prev ? { ...c, enabled: prev.enabled, severity: prev.severity } : c;
  }), ...mine.filter((c) => c.origin === "user")];
}

export function download(blob: Blob, name: string) {
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = name;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}
