export type ForeignKey = { ref_table: string; ref_column: string; inferred: boolean; role: string | null };
export type Column = {
  name: string; data_type: string; source_type?: string | null; nullable: boolean; is_primary_key: boolean;
  foreign_key: ForeignKey | null; ordinal: number;
};
export type Table = { source: string; schema_name: string; name: string; columns: Column[] };
export type Schema = { tables: Table[]; notes: string[] };

export type TableKind = "fact" | "dimension" | "lookup" | "bridge" | "unknown" | "exclude";
export type GrainChoice = "line" | "allocate" | "header" | "both" | "separate";
export type HeaderLine = {
  header: string; line: string; header_table: string; line_table: string;
  line_column: string; header_column: string; header_measures: string[];
};
export type DimLink = { column: string; dimension: string; dimension_key: string | null; dim_column?: string | null; role: string | null; inferred: boolean };
export type TableSuggestion = {
  key: string; source: string; table: string; kind: TableKind; confidence: number; proposed_name: string; reasons: string[];
  grain: string[]; measures: string[]; dimension_links: DimLink[]; degenerate_dims: string[];
  natural_key: string[]; suggested_scd: number | null; scd_tracked: string[]; scores: Record<string, number>;
  history_of?: string | null;
  fact_type?: FactType | null; measure_additivity?: Record<string, string>;
};
export type FactType = "transaction" | "periodic_snapshot" | "accumulating_snapshot" | "current_state" | "factless";
export type FactSetting = { asof_column: string | null; fact_type?: FactType | null; snapshot_each_load?: boolean;
  append_only?: boolean; on_missing?: "keep" | "zero" | null; bridge_group?: string | null };
/** What each load of a source leaves in bronze. */
export type Extract = "full" | "changes";
export type Suggestions = {
  tables: TableSuggestion[]; header_lines?: HeaderLine[]; add_date_dimension: boolean;
  bus_matrix: Record<string, string[]>; notes: string[];
};
export type LlmReview = {
  enabled: boolean; changes: { table: string; kind: string; reason: string }[];
  grain?: { line: string; choice: GrainChoice; reason: string }[];
  questions: string[]; error?: string | null; model?: string | null; unchanged?: number;
};
export type LlmModel = {
  id: string; provider: string; model: string; family: string | null; params_b: number | null;
  size_gb: number | null; quantization: string | null; context: number | null; loaded: boolean;
  fits: "gpu" | "ram" | "no" | "unknown"; score: number; reasons: string[];
};
export type LlmProvider = { id: string; name: string; base_url: string; reachable: boolean; error: string | null; models: LlmModel[] };
export type LlmDetection = {
  providers: LlmProvider[]; hardware: { ram_gb: number | null; vram_gb: number | null; gpu: string | null };
  recommended: string | null; explanation: string; anthropic_key: boolean;
};
export type LlmTarget = { provider: string; model: string; base_url: string; api_key?: string | null };

export type NamingStandard = "house" | "dbt" | "readable" | "upper";
export type NamingResult = {
  standard?: NamingStandard; abbreviations?: Record<string, string>; shorten?: boolean;
  tables: Record<string, { standard_name: string; columns: Record<string, string> }>;
  collisions: { table: string; columns: string[]; standard_name: string }[];
};

export type ScdType = { type: number; name: string; what: string; use_when: string };
export type Options = {
  scd_types: ScdType[]; outputs: Record<string, string>; targets: Record<string, string>;
  dq_frameworks: Record<string, string[]>; design_doc: string;
};
export type AppConfig = {
  version?: string; config_file?: string | null;
  sample_rows: number; sample_rows_max: number;
  key_strategies: Record<string, Record<string, string>>;
  default_key_strategy: Record<string, string>;
  check_kinds: Record<string, string>;
  time_zones?: string[];
  naming_standards?: Record<NamingStandard, { name: string; example: string; what: string }>;
};

export type ScdChoice = { type: number; tracked: string[]; effective_column?: string | null; mini?: string[] };
export type Target = "tsql" | "fabric" | "spark" | "duckdb";
export type OutputKind = "sql" | "dbt" | "pipeline";

export type SourceInfo = {
  kind: "csv" | "db" | "json" | "demo" | "file";
  files?: Record<string, Record<string, string>> | null;   // file: table -> name, delimiter or sheet
  connection?: Record<string, unknown> | null;   // password never kept
  entity?: string | null;
  payload?: unknown;
};

export type RuleKind = "filter" | "default" | "clean_text" | "map_values" | "derive" | "combine";
export type RuleValue = { column?: string | null; value?: string | null };
export type Rule = {
  id: string; table: string; kind: RuleKind; column?: string | null; op?: string | null;
  value?: string | null; values: string[]; actions: ("trim" | "upper" | "lower")[];
  mappings: { from: string; to: string }[]; else_value?: string | null; output?: string | null;
  left?: RuleValue | null; right?: RuleValue | null; columns: string[]; separator: string; enabled: boolean;
};

export type CheckKind = "not_null" | "unique" | "relationship" | "accepted_values" | "range" |
  "freshness" | "row_count" | "condition" | "sums_to_one" | "converts";
export type Check = {
  id: string; table: string; kind: CheckKind; columns: string[];
  ref_table?: string | null; ref_column?: string | null; values: string[];
  min?: string | null; max?: string | null; max_age_days?: number | null;
  op?: string | null; value?: string | null;
  severity: "error" | "warn"; origin: "auto" | "user"; enabled: boolean; description: string;
};

export type KeySettings = {
  strategy: "identity" | "hash"; unknown_member: boolean; dedupe_silver: boolean; fold_lookups?: boolean;
  junk_dims?: boolean; readable_dims?: boolean; audit_dim?: boolean; time_zone?: string;
};
export type OutputSettings = {
  output: OutputKind; dq_framework: string | null; project_name: string;
  load_columns?: boolean; file_folders?: boolean; failure_alert?: boolean; external_tables?: boolean; missing_rows?: boolean;
};
export type TypeSuggestion = {
  table: string; column: string; current: string; suggested: string; why: string; rows: number; complete: boolean; convert: boolean;
};
export type TypeReport = { suggestions: TypeSuggestion[]; notes: string[] };
export type Difference = {
  table: string; column: string | null; now: string; want: string; note: string;
  kind: "new_table" | "new_column" | "wider" | "type" | "extra_column" | "extra_table" | "blocks_load";
};
export type Comparison = { differences: Difference[]; same: number; found: number; sql: string; changes: boolean };

export type SampleTable = { columns: string[]; rows: unknown[][]; origin: string };

export type StepResult = { label: string; ok: boolean; seconds: number; error: string | null };
export type TableReport = {
  layer: string; name: string; rows: number; notes: string[];
  preview_columns: string[]; preview: unknown[][];
};
export type CheckResult = {
  id: string; table: string; kind: string; severity: string; description: string;
  failures: number | null; passed: boolean; error: string | null;
};
export type TestReport = {
  ok: boolean; summary: string[]; steps: StepResult[]; tables: TableReport[]; checks: CheckResult[];
  issues: string[]; rerun_changes: Record<string, number>; sample_values: Record<string, string[]>;
  date_min?: string | null; date_max?: string | null; batch2_changes?: Record<string, number>;
};

// Resolved design returned by /api/design
export type DCol = { name: string; ctype: string; role: string; nullable: boolean; silver?: string | null; bronze?: string | null };
export type DLink = { silver_col: string; key_col: string; dim: string; role: string | null; dim_history: boolean };
export type DSilver = { key: string; name: string; source: string; table: string; bronze_name: string; columns: DCol[]; natural_key: string[]; dedupe?: boolean; order_by?: string | null };
export type DGold = {
  key: string; kind: string; name: string; silver: string; columns: DCol[]; sk: string | null;
  natural_key: string[]; scd_type: number; tracked: string[]; links: DLink[]; grain: string[];
  date_keys: [string, string][]; asof: string | null; history: string | null;
};
export type Design = {
  target: Target; key_strategy: string; date_dim: boolean; silver: DSilver[]; gold: DGold[];
  warnings: string[]; notes?: string[]; rules: { id: string; text: string }[];
};

export type WizardState = {
  name: string;
  schema: Schema;
  sources: Record<string, SourceInfo>;
  suggestions: Suggestions | null;
  llm: LlmReview | null;
  kindOverrides: Record<string, TableKind>;
  extracts?: Record<string, Extract>;          // source -> how it loads; missing = "changes"
  latestColumns?: Record<string, string>;      // table key -> last-changed column
  grainChoices: Record<string, GrainChoice>;   // line table key -> choice; missing = "line"
  naming: NamingResult | null;
  scd: Record<string, ScdChoice>;
  target: Target;
  keys: KeySettings;
  facts: Record<string, FactSetting>;
  rules: Rule[];
  checks: Check[];
  output: OutputSettings;
  samples: Record<string, SampleTable>;   // kept in the browser, never in the project file
  samples2: Record<string, SampleTable>;  // changed rows for the second load
  report: TestReport | null;
};
