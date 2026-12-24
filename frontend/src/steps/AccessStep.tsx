import { useEffect, useState } from "react";
import { api } from "../api";
import type { AccessRole, ColumnPrivacy, PrivacyColumn, PrivacyReview, RowAccess, WizardState } from "../types";
import { newId } from "./KeysStep";

/** What the back end sees in this project. Asked again whenever a choice changes. */
function usePrivacy(state: WizardState) {
  const [review, setReview] = useState<PrivacyReview | null>(null);
  const [error, setError] = useState<string | null>(null);
  const key = JSON.stringify([state.schema, state.suggestions, state.naming, state.target, state.security,
    state.rules, state.scd, state.facts, state.kindOverrides, state.keys]);
  useEffect(() => {
    if (!state.schema) return;
    let live = true;
    const wait = setTimeout(() => {
      api.privacy(state).then((r) => { if (live) { setReview(r); setError(null); } })
        .catch((e) => live && setError((e as Error).message));
    }, 250);
    return () => { live = false; clearTimeout(wait); };
  }, [key, state.samples]); // eslint-disable-line
  return { review, error };
}

/** The amber reminder shown again in step 7. It never blocks. */
export function PrivacyNote({ state }: { state: WizardState }) {
  const { review } = usePrivacy(state);
  const open = review?.columns.filter((c) => c.action === "undecided") ?? [];
  if (!open.length) return null;
  return (
    <p className="note" role="status">
      <span className="status warn">Not decided</span>{" "}
      {open.length} column(s) may hold personal data and have no choice yet. See step 4c.
    </p>
  );
}

export default function AccessStep({ state, update }: { state: WizardState; update: (p: Partial<WizardState>) => void }) {
  const { review, error } = usePrivacy(state);
  const [extra, setExtra] = useState("");
  const security = state.security;
  const supports = review?.supports;

  const same = (c: { table: string; column: string }) => (x: ColumnPrivacy) => x.table === c.table && x.column === c.column;
  const choiceOf = (c: PrivacyColumn): ColumnPrivacy => security.columns.find(same(c))
    ?? { table: c.table, column: c.column, action: "undecided", kind: c.kind, roles: [], encrypt: false };

  const save = (changes: ColumnPrivacy[], roles = security.roles) => {
    const rest = security.columns.filter((x) => !changes.some(same(x)));
    update({ security: { ...security, roles, columns: [...rest, ...changes] } });
  };
  const setRoles = (roles: AccessRole[]) => update({ security: { ...security, roles } });
  const setRole = (id: string, patch: Partial<AccessRole>) =>
    setRoles(security.roles.map((r) => (r.id === id ? { ...r, ...patch } : r)));
  const blankRole = (): AccessRole => ({ id: newId(), name: `Role ${security.roles.length + 1}`, members: [], tables: [], rows: [] });
  const dropRole = (id: string) => update({ security: {
    ...security, roles: security.roles.filter((r) => r.id !== id),
    columns: security.columns.map((c) => ({ ...c, roles: c.roles.filter((x) => x !== id) })),
  } });

  if (!state.schema) return <section><h1>4c. Privacy and access</h1><p className="muted">Load your tables in step 1 first.</p></section>;

  const columns = review?.columns ?? [];
  const open = columns.filter((c) => c.action === "undecided").length;
  const others = state.schema.tables.flatMap((t) => t.columns.map((c) => ({
    table: `${t.source}.${t.schema_name}.${t.name}`.toLowerCase(), column: c.name, label: `${t.name}.${c.name}`,
  }))).filter((o) => !columns.some(same(o)));
  const showRoles = security.limit_tables || security.limit_rows || security.roles.length > 0;
  const gold = review?.gold ?? [];
  const dims = gold.filter((g) => g.kind === "dimension");

  return (
    <section>
      <h1>4c. Privacy and access</h1>
      <p className="muted">Choose what happens to personal data. You can skip this and come back.</p>
      {error && <p className="error" role="alert">{error}</p>}
      {supports?.note && <p className="note">{supports.note}</p>}

      <div className="card">
        <div className="row between">
          <h3>{columns.length} column(s) may hold personal data</h3>
          {open > 0 && <span className="status warn">{open} not decided</span>}
        </div>
        {!review && !error && <p className="muted">Looking...</p>}
        {columns.map((c) => {
          const choice = choiceOf(c);
          const id = `${c.table}.${c.column}`;
          const like = columns.filter((o) => o.kind === c.kind && o !== c && o.action === "undecided");
          const set = (patch: Partial<ColumnPrivacy>, roles = security.roles) => save([{ ...choice, ...patch }], roles);
          return (
            <div key={id} className="privacy-row">
              <strong>{c.label}</strong> <span className="badge">{c.kind_label}</span>{" "}
              {choice.action === "undecided" && <span className="status warn">Not decided</span>}
              <div className="muted small">{c.confidence === "maybe" ? "Maybe: " : ""}{c.reason}</div>
              <fieldset className="radios">
                <legend>What to do with {c.label}</legend>
                {([["remove", "Remove"], ["keep", "Keep"], ["not_personal", "Not personal"]] as const).map(([value, text]) => (
                  <label key={value} className="radio">
                    <input type="radio" name={id} checked={choice.action === value}
                      disabled={value === "remove" && !!c.block_remove}
                      onChange={() => set({ action: value })} />
                    <span>{text}</span>
                  </label>
                ))}
              </fieldset>
              {c.block_remove && <div className="muted small">Cannot remove: {c.block_remove}. Choose Keep to hide it.</div>}
              {choice.action === "keep" && (supports?.mask ? (
                <div className="privacy-keep">
                  <div className="small">Who may see it? Everyone else sees it masked.</div>
                  <div className="chips" role="group" aria-label={`Who may see ${c.label}`}>
                    {security.roles.map((r) => {
                      const on = choice.roles.includes(r.id);
                      return (
                        <button key={r.id} type="button" className={`chip ${on ? "on" : ""}`} aria-pressed={on}
                          onClick={() => set({ roles: on ? choice.roles.filter((x) => x !== r.id) : [...choice.roles, r.id] })}>
                          {r.name || "(no name)"}
                        </button>
                      );
                    })}
                    <button type="button" className="link" onClick={() => {
                      const role = blankRole();
                      set({ roles: [...choice.roles, role.id] }, [...security.roles, role]);
                    }}>+ new role</button>
                  </div>
                  {!choice.roles.length && <div className="muted small">No role picked: only database owners see it.</div>}
                  {supports.encrypt && (
                    <label className="check">
                      <input type="checkbox" role="switch" checked={choice.encrypt} disabled={!!c.block_encrypt}
                        onChange={(e) => set({ encrypt: e.target.checked })} />
                      <span>Encrypt<br /><span className="muted small">
                        {c.block_encrypt ? `Not possible: ${c.block_encrypt}.`
                          : "Stored unreadable. You must back up the certificate. Bronze still holds the plain value."}
                      </span></span>
                    </label>
                  )}
                </div>
              ) : <div className="muted small">This target cannot hide it. It stays readable.</div>)}
              {choice.action !== "undecided" && like.length > 0 && (
                <button type="button" className="link small" onClick={() => save(like.map((o) => ({
                  ...choiceOf(o), action: choice.action === "remove" && o.block_remove ? "keep" : choice.action,
                  roles: choice.roles, encrypt: choice.encrypt && !o.block_encrypt,
                })))}>
                  Do the same for the other {like.length} "{c.kind_label}" column(s)
                </button>
              )}
            </div>
          );
        })}
        {others.length > 0 && (
          <label className="field">
            <span>Missed one? Add it</span>
            <select value={extra} onChange={(e) => {
              const found = others.find((o) => `${o.table}|${o.column}` === e.target.value);
              setExtra("");
              if (found) save([{ table: found.table, column: found.column, action: "keep", kind: "sensitive", roles: [], encrypt: false }]);
            }}>
              <option value="">Pick a column</option>
              {others.map((o) => <option key={`${o.table}|${o.column}`} value={`${o.table}|${o.column}`}>{o.label}</option>)}
            </select>
          </label>
        )}
      </div>

      <div className="card">
        <h3>Who can see what</h3>
        <p className="muted small">Off means everyone you give access sees all tables and rows.</p>
        {([["limit_tables", "Limit tables", "Each role reads only the tables you pick."],
          ["limit_rows", "Limit rows", "Each role reads only its own rows, for example one region."]] as const).map(([key, label, what]) => (
          <label key={key} className="check">
            <input type="checkbox" role="switch" checked={security[key]} disabled={!!supports && !supports.tables}
              onChange={(e) => update({ security: { ...security, [key]: e.target.checked,
                roles: e.target.checked && !security.roles.length ? [blankRole()] : security.roles } })} />
            <span>{label}<br /><span className="muted small">{what}</span></span>
          </label>
        ))}
        {security.limit_rows && <p className="note">A person in no role sees no rows. A table with no link to the chosen dimension is not limited.</p>}
        {showRoles && security.roles.map((role) => (
          <RoleEditor key={role.id} role={role} tables={security.limit_tables} rows={security.limit_rows}
            gold={gold} dims={dims} onChange={(p) => setRole(role.id, p)} onRemove={() => dropRole(role.id)} />
        ))}
        {showRoles && <button type="button" className="ghost" onClick={() => setRoles([...security.roles, blankRole()])}>+ Add role</button>}
      </div>

      {!!review?.warnings.length && (
        <div className="card">
          <h3>Check these</h3>
          <ul>{review.warnings.map((w, i) => <li key={i} className="small">{w}</li>)}</ul>
        </div>
      )}
    </section>
  );
}

const list = (text: string) => text.split(",").map((x) => x.trim()).filter(Boolean);

/** A comma separated box that keeps what you type and saves it when you leave it. */
function ListInput({ value, onSave, label, placeholder }: {
  value: string[]; onSave: (v: string[]) => void; label: string; placeholder: string;
}) {
  const [text, setText] = useState(value.join(", "));
  return <input type="text" aria-label={label} placeholder={placeholder} value={text}
    onChange={(e) => setText(e.target.value)} onBlur={() => onSave(list(text))} />;
}

function RoleEditor({ role, tables, rows, gold, dims, onChange, onRemove }: {
  role: AccessRole; tables: boolean; rows: boolean; gold: PrivacyReview["gold"]; dims: PrivacyReview["gold"];
  onChange: (p: Partial<AccessRole>) => void; onRemove: () => void;
}) {
  const setRow = (i: number, patch: Partial<RowAccess>) =>
    onChange({ rows: role.rows.map((r, n) => (n === i ? { ...r, ...patch } : r)) });
  const first = dims.find((d) => d.columns.length);
  return (
    <div className="rule">
      <label className="field"><span>Role name</span>
        <input type="text" value={role.name} onChange={(e) => onChange({ name: e.target.value })} /></label>
      <label className="field"><span>People (optional)</span>
        <ListInput value={role.members} onSave={(members) => onChange({ members })} label={`People in ${role.name}`}
          placeholder="names or groups, comma separated" /></label>
      {tables && (
        <>
          <div className="small">Tables it reads. None picked means all.</div>
          <div className="chips" role="group" aria-label={`Tables for ${role.name}`}>
            {gold.map((g) => {
              const on = role.tables.includes(g.name);
              return <button key={g.name} type="button" className={`chip ${on ? "on" : ""}`} aria-pressed={on}
                onClick={() => onChange({ tables: on ? role.tables.filter((x) => x !== g.name) : [...role.tables, g.name] })}>
                {g.name}</button>;
            })}
          </div>
        </>
      )}
      {rows && (
        <>
          <div className="small">Rows it reads. No limit added means all rows.</div>
          {role.rows.map((r, i) => (
            <div key={i} className="row">
              <select aria-label="Dimension" value={r.dimension} onChange={(e) => setRow(i, {
                dimension: e.target.value, column: dims.find((d) => d.name === e.target.value)?.columns[0] ?? "" })}>
                {dims.map((d) => <option key={d.name}>{d.name}</option>)}
              </select>
              <select aria-label="Column" value={r.column} onChange={(e) => setRow(i, { column: e.target.value })}>
                {(dims.find((d) => d.name === r.dimension)?.columns ?? []).map((c) => <option key={c}>{c}</option>)}
              </select>
              <ListInput value={r.values} onSave={(values) => setRow(i, { values })} label="Allowed values"
                placeholder="allowed values, comma separated" />
              <label className="check">
                <input type="checkbox" checked={r.by_user} onChange={(e) => setRow(i, { by_user: e.target.checked })} />
                <span>Also per person (table ops.user_access)</span>
              </label>
              <button type="button" className="link" onClick={() => onChange({ rows: role.rows.filter((_, n) => n !== i) })}>Remove limit</button>
            </div>
          ))}
          {first && <button type="button" className="link" onClick={() => onChange({
            rows: [...role.rows, { dimension: first.name, column: first.columns[0], values: [], by_user: false }] })}>+ limit rows</button>}
        </>
      )}
      <div><button type="button" className="link" onClick={onRemove}>Delete role</button></div>
    </div>
  );
}
