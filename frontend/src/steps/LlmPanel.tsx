import { useEffect, useMemo, useState } from "react";
import { api } from "../api";
import type { GrainChoice, LlmDetection, LlmModel, LlmTarget, WizardState } from "../types";

export const GRAIN_SHORT: Record<GrainChoice, string> = {
  line: "one row per line", allocate: "per line, header amounts shared out", header: "one row per header", both: "both facts", separate: "separate facts",
};

const ANTHROPIC = "anthropic";

/** Step 2: find local LLMs, recommend one, run the metadata-only review. */
export default function LlmPanel({ state, update, onApply }: {
  state: WizardState; update: (p: Partial<WizardState>) => void; onApply: (ids: string[]) => void;
}) {
  const [det, setDet] = useState<LlmDetection | null>(null);
  const [pick, setPick] = useState<string>("");
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [customUrl, setCustomUrl] = useState("");
  const [customKey, setCustomKey] = useState("");
  const [showCustom, setShowCustom] = useState(false);
  const [ticked, setTicked] = useState<string[]>([]);
  const [applied, setApplied] = useState<string[]>([]);

  const find = async (url?: string, key?: string) => {
    setBusy("Looking for local models"); setError(null);
    try {
      const d = await api.llmDetect(state.schema, state.suggestions, url, key);
      setDet(d);
      setPick((cur) => (cur && allModels(d).some((m) => m.id === cur) ? cur
        : d.recommended ?? (d.anthropic_key ? ANTHROPIC : "")));
    } catch (e) { setError((e as Error).message); } finally { setBusy(null); }
  };

  useEffect(() => { if (state.suggestions) find(); }, [!!state.suggestions]); // eslint-disable-line

  const models = useMemo(() => (det ? allModels(det) : []), [det]);
  const chosen = models.find((m) => m.id === pick);

  const review = async () => {
    if (!state.suggestions) return;
    let target: LlmTarget | null = null;
    if (chosen) {
      const prov = det?.providers.find((p) => p.id === chosen.provider);
      target = { provider: chosen.provider, model: chosen.model, base_url: prov?.base_url ?? "",
        api_key: chosen.provider === "custom" ? customKey || null : null };
    }
    setBusy(`Reviewing with ${chosen?.model ?? "Anthropic"} (local models can take a few minutes)`);
    setError(null);
    setTicked([]); setApplied([]);
    try { update({ llm: await api.llmReview(state.schema, state.suggestions, target,
      state.kindOverrides, state.grainChoices) }); }
    catch (e) { setError((e as Error).message); } finally { setBusy(null); }
  };

  const hw = det?.hardware;
  const nothing = det && models.length === 0 && !det.anthropic_key;
  const llm = state.llm;

  const toggle = (id: string, on: boolean) =>
    setTicked(on ? [...ticked, id] : ticked.filter((x) => x !== id));
  const grainItems = (llm?.grain ?? []).flatMap((g) => {
    const hl = state.suggestions?.header_lines?.find((x) => x.line_table.toLowerCase() === g.line.toLowerCase());
    return hl ? [{ ...g, header: hl.header_table, now: state.grainChoices?.[hl.line] ?? "line" }] : [];
  });

  const currentKind = (name: string): string | null => {
    const t = state.suggestions?.tables.find((x) => x.table === name || x.key === name);
    return t ? (state.kindOverrides[t.key] ?? t.kind) : null;
  };

  return (
    <div className="card llm" data-testid="llm-panel">
      <div className="row between">
        <h2>LLM review (optional)</h2>
        <button className="ghost" disabled={!!busy} onClick={() => find(showCustom ? customUrl : undefined, customKey)}>Look again</button>
      </div>
      <p className="muted small">A model double-checks the fact and dimension picks. Table and column names, types and keys are sent to the model you choose, never data rows. A local model keeps them on this computer; the Anthropic API or a server elsewhere receives them.</p>

      {det && (
        <p className="small">
          {det.providers.filter((p) => p.id !== "custom" || showCustom).map((p) => (
            <span key={p.id} className={`badge ${p.reachable ? "on" : ""}`} title={p.base_url}>
              {p.name}: {p.reachable ? `${p.models.length} model${p.models.length === 1 ? "" : "s"}` : p.error ?? "not found"}
            </span>
          ))}
          {hw && (hw.vram_gb || hw.ram_gb) && (
            <span className="muted"> · {hw.gpu ? `${hw.gpu} ${hw.vram_gb} GB` : "no NVIDIA GPU found"}{hw.ram_gb ? `, ${hw.ram_gb} GB RAM` : ""}</span>
          )}
        </p>
      )}

      {nothing && (
        <p className="note">No local LLM found. Start Ollama or LM Studio (with a model downloaded), or point to a server below. The rules-based suggestions are unchanged.</p>
      )}

      {(models.length > 0 || det?.anthropic_key) && (
        <>
          <label className="field"><span>Model</span>
            <select aria-label="LLM model" value={pick} onChange={(e) => setPick(e.target.value)}>
              {det?.providers.filter((p) => p.models.length).map((p) => (
                <optgroup key={p.id} label={p.name}>
                  {p.models.map((m) => (
                    <option key={m.id} value={m.id} disabled={m.fits === "no"}>
                      {m.model}{m.id === det.recommended ? "  (recommended)" : ""}{m.fits === "no" ? "  (too big)" : ""}
                    </option>
                  ))}
                </optgroup>
              ))}
              {det?.anthropic_key && <optgroup label="Anthropic API"><option value={ANTHROPIC}>Claude (server API key)</option></optgroup>}
            </select>
          </label>
          {chosen && (
            <p className="small">
              {chosen.id === det?.recommended ? <b>Recommended. </b> : null}
              {chosen.reasons.join("; ")}.
              {chosen.fits === "ram" && <span className="muted"> Expect a slow answer.</span>}
            </p>
          )}
          {det?.recommended && pick !== det.recommended && (
            <button className="link" onClick={() => setPick(det.recommended!)}>Use the recommended model</button>
          )}
          <div className="row">
            <button className="primary" disabled={!!busy || !pick || !state.suggestions} onClick={review}>
              Review with {chosen?.model ?? (pick === ANTHROPIC ? "Claude" : "this model")}
            </button>
          </div>
        </>
      )}

      <details open={showCustom} onToggle={(e) => setShowCustom((e.target as HTMLDetailsElement).open)}>
        <summary className="small muted">Use another server (OpenAI-compatible)</summary>
        <div className="row">
          <input aria-label="Server address" placeholder="http://192.168.1.20:1234/v1" value={customUrl} onChange={(e) => setCustomUrl(e.target.value)} />
          <input aria-label="API key (optional)" type="password" placeholder="API key (optional)" value={customKey} onChange={(e) => setCustomKey(e.target.value)} />
          <button className="ghost" disabled={!!busy || !customUrl} onClick={() => find(customUrl, customKey)}>Check server</button>
        </div>
        <p className="muted small">The key is used for these calls only and is never saved in the project.</p>
      </details>

      {busy && <p className="muted">{busy}...</p>}
      {error && <p className="error">{error}</p>}

      {llm?.enabled && (
        <div className="llm-result">
          <h3>Review{llm.model ? ` by ${llm.model}` : ""}</h3>
          {llm.error && <p className="error small">The review failed: {llm.error}. The rules-based suggestions are unchanged.</p>}
          {!llm.error && llm.changes.length + grainItems.length === 0 && (
            <p>No changes proposed{llm.unchanged ? `; ${llm.unchanged} suggestion(s) matched your current picks` : ""}.</p>
          )}
          {llm.changes.length + grainItems.length > 0 && !llm.error && (
            <>
              <p className="muted small">Tick only the ones you agree with. Nothing changes until you apply.
                {llm.unchanged ? ` ${llm.unchanged} other suggestion(s) matched your current picks and are not listed.` : ""}</p>
              <ul className="llm-changes">
                {llm.changes.map((c) => {
                  const id = `kind:${c.table}`;
                  const now = currentKind(c.table);
                  const done0 = applied.includes(id);
                  const same = !done0 && now === c.kind;
                  const done = applied.includes(id);
                  return (
                    <li key={id}>
                      <label className={same || done ? "muted" : ""}>
                        <input type="checkbox" aria-label={`Apply ${c.table} to ${c.kind}`}
                          disabled={same || done} checked={ticked.includes(id)}
                          onChange={(e) => toggle(id, e.target.checked)} />
                        <span><b>{c.table}</b> to <b>{c.kind}</b>{now && !same ? ` (now ${now})` : ""}: {c.reason}
                          {done ? <span className="badge">applied</span>
                            : same && <span className="badge">already {c.kind}</span>}</span>
                      </label>
                    </li>
                  );
                })}
                {grainItems.map((g) => {
                  const id = `grain:${g.line}`;
                  const done = applied.includes(id);
                  const same = !done && g.now === g.choice;
                  return (
                    <li key={id}>
                      <label className={same || done ? "muted" : ""}>
                        <input type="checkbox" aria-label={`Apply ${g.line} grain ${g.choice}`}
                          disabled={same || done} checked={ticked.includes(id)}
                          onChange={(e) => toggle(id, e.target.checked)} />
                        <span><b>{g.header} + {g.line}</b> grain to <b>{GRAIN_SHORT[g.choice]}</b>
                          {!same ? ` (now ${GRAIN_SHORT[g.now]})` : ""}: {g.reason}
                          {done ? <span className="badge">applied</span>
                            : same && <span className="badge">already</span>}</span>
                      </label>
                    </li>
                  );
                })}
              </ul>
              <button className="primary" disabled={ticked.length === 0}
                onClick={() => { onApply(ticked); setApplied([...applied, ...ticked]); setTicked([]); }}>
                {ticked.length ? `Apply selected (${ticked.length})` : "Apply selected"}
              </button>
            </>
          )}
          {llm.questions.map((q) => <p key={q} className="note">{q}</p>)}
        </div>
      )}
    </div>
  );
}

function allModels(d: LlmDetection): LlmModel[] {
  return d.providers.flatMap((p) => p.models);
}
