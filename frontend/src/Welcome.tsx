import { useState } from "react";
import { api } from "./api";
import type { Schema, SourceInfo } from "./types";

const STEPS = [
  ["Sources", "databases, CSV and Excel files, REST APIs, or a list of tables"],
  ["Model", "facts, dimensions, lookups and bridges, with an optional local LLM review"],
  ["Shape", "standard names, SCD types 0 to 6, keys and point-and-click rules"],
  ["Test", "build the whole warehouse on sample rows, with data checks, metrics and contracts"],
  ["Generate", "SQL scripts, a dbt project or pipelines, with one tool that builds and loads it"],
];

/** First screen of a new project: start from sources, open a file, or try the demo. */
export default function Welcome({ version, onStart, onOpen, onDemo }: {
  version: string | null;
  onStart: () => void;
  onOpen: () => void;
  onDemo: (schema: Schema, sources: Record<string, SourceInfo>) => void;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const demo = async () => {
    setBusy(true); setError(null);
    try { onDemo(await api.sample(), { tms: { kind: "demo" } }); }
    catch (e) { setError((e as Error).message); setBusy(false); }
  };

  return (
    <section className="welcome" aria-labelledby="welcome-title">
      <div className="hero">
        <LayersMark size={56} />
        <div>
          <h1 id="welcome-title">Design a data warehouse from your source schemas</h1>
          <p className="muted">Point the wizard at your sources. It proposes a Kimball star schema, tests it on sample rows, and writes the code for SQL Server, Fabric, Spark or DuckDB.</p>
        </div>
      </div>

      <div className="start-grid">
        <button className="start-card primary-card" onClick={onStart}>
          <span className="start-title">Start a new project</span>
          <span className="start-text">Load table schemas from files, a database or an API sample.</span>
        </button>
        <button className="start-card" onClick={demo} disabled={busy}>
          <span className="start-title">{busy ? "Loading the demo..." : "Try the demo"}</span>
          <span className="start-text">A small logistics schema with sample rows and a few planted data problems.</span>
        </button>
        <button className="start-card" onClick={onOpen}>
          <span className="start-title">Open a project file</span>
          <span className="start-text">Continue from a .dwwizard.json you saved earlier.</span>
        </button>
      </div>
      {error && <p className="error">{error}</p>}

      <ol className="how">
        {STEPS.map(([title, text], i) => (
          <li key={title}><span className="how-num">{i + 1}</span><b>{title}</b><span className="muted">{text}</span></li>
        ))}
      </ol>
      <p className="muted small center">The wizard runs on this computer and only reads your sources. The optional LLM review sends table and column names, types and keys (never data rows) to the model you pick.{version ? ` Version ${version}.` : ""}</p>
    </section>
  );
}

/** Bronze, silver and gold layers as three stacked bars. */
export function LayersMark({ size = 22 }: { size?: number }) {
  return (
    <svg className="mark" width={size} height={size} viewBox="0 0 32 32" aria-hidden="true">
      <rect x="4" y="21" width="24" height="6" rx="2" fill="#b0773f" />
      <rect x="7" y="13" width="18" height="6" rx="2" fill="#9aa3a8" />
      <rect x="10" y="5" width="12" height="6" rx="2" fill="#d4a72c" />
    </svg>
  );
}
