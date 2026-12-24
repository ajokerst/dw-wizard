import { useEffect, useMemo, useRef, useState } from "react";
import { api, mergeChecks } from "../api";
import type { SharedLook, SharedMember, SharedTable, WizardState } from "../types";

/** Customers in the CRM and in the ERP: one dimension, or two on purpose. */
export default function SharedPanel({ state, update }: {
  state: WizardState; update: (p: Partial<WizardState>) => void;
}) {
  const [look, setLook] = useState<SharedLook | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [pick, setPick] = useState<[string, string]>(["", ""]);
  const latest = useRef(state);
  latest.current = state;
  const groups = state.shared ?? [];
  const many = new Set(state.schema.tables.map((t) => t.source)).size > 1;
  const sampled = Object.keys(state.samples).length;

  useEffect(() => {
    if (!many || !state.suggestions) { setLook(null); return; }
    let live = true;
    api.shared(state).then((l) => { if (live) { setLook(l); setError(null); } })
      .catch((e) => { if (live) setError((e as Error).message); });
    return () => { live = false; };
  }, [many, state.schema, state.suggestions, state.kindOverrides, state.shared, state.samples]); // eslint-disable-line

  const tables = useMemo(() => new Map((look?.tables ?? []).map((t) => [t.table, t])), [look]);
  if (!many || (!look && !error)) return null;

  const save = async (shared: SharedTable[]) => {
    update({ shared });
    if (!latest.current.checks.length) return;      // step 6 makes them when it opens
    try {
      const next = { ...latest.current, shared };
      update({ checks: mergeChecks(await api.suggestChecks(next), latest.current.checks) });
    } catch { /* step 6 shows the reason */ }
  };
  const set = (g: SharedTable) => save(groups.map((x) => (x.id === g.id ? g : x)));
  const used = new Set(groups.filter((g) => g.on).flatMap((g) => g.members.map((m) => m.table)));
  const free = (look?.tables ?? []).filter((t) => !used.has(t.table));
  const title = (t: string) => { const x = tables.get(t); return x ? `${x.source}: ${x.name}` : t; };
  const ideas = look?.ideas ?? [];
  if (!ideas.length && !groups.length && free.length < 2 && !error) return null;

  const joinTwo = () => {
    const [a, b] = pick.map((k) => tables.get(k));
    if (!a || !b) return;
    let id = `shared_${a.table.split(".").pop()}`;
    while (groups.some((g) => g.id === id)) id += "_2";
    save([...groups.filter((g) => g.on || !g.members.some((m) => pick.includes(m.table))), {
      id, name: a.name.replace(/([a-z])([A-Z])/g, "$1_$2").toLowerCase().replace(/(?<!s)s$/, ""),
      ignore_punctuation: false, on: true,
      members: [a, b].map((t) => ({ table: t.table, match: [], columns: {} })) }]);
    setPick(["", ""]);
  };

  return (
    <div className="card shared-panel" data-testid="shared-panel">
      <h2>The same thing in more than one source</h2>
      <p className="muted small">Your sources can both keep customers, under their own numbers. Joined, a customer is one row, and reports add up across systems.</p>
      {error && <p className="error">{error}</p>}

      {ideas.map((g) => (
        <div key={g.id} className="shared-idea" data-testid="shared-idea">
          <p><b>{g.name}</b> is in {g.members.map((m) => title(m.table)).join(" and ")}.
            {g.members.every((m) => m.match.length > 0)
              ? <span className="muted"> They look the same by {g.members.map((m) => m.match.join(" + ")).join(" = ")}.</span>
              : <span className="muted"> You pick the column that recognizes a record.</span>}</p>
          <div className="row">
            <button className="primary" onClick={() => save([...groups, g])}>Make it one {g.name}</button>
            <button className="ghost" onClick={() => save([...groups, { ...g, on: false }])}>Keep them apart</button>
          </div>
        </div>
      ))}

      {groups.filter((g) => g.on).map((g) => (
        <Group key={g.id} g={g} look={look} sampled={sampled > 0} title={title} set={set}
          drop={() => set({ ...g, on: false })} />
      ))}

      {groups.filter((g) => !g.on).map((g) => (
        <p key={g.id} className="muted small">{g.name}: kept apart ({g.members.map((m) => title(m.table)).join(", ")}).{" "}
          <button className="link" disabled={g.members.some((m) => used.has(m.table))} onClick={() => set({ ...g, on: true })}>Join them after all</button></p>
      ))}

      {free.length > 1 && (
        <details className="small">
          <summary className="small">Join two other tables</summary>
          <div className="row pick">
            {[0, 1].map((i) => (
              <select key={i} aria-label={i ? "Second table to join" : "First table to join"} value={pick[i]}
                onChange={(e) => setPick(i ? [pick[0], e.target.value] : [e.target.value, pick[1]])}>
                <option value="">{i ? "and this table" : "this table"}</option>
                {free.filter((t) => t.table !== pick[1 - i]).map((t) => <option key={t.table} value={t.table}>{t.source}: {t.name}</option>)}
              </select>
            ))}
            <button className="ghost" disabled={!pick[0] || !pick[1]} onClick={joinTwo}>Join</button>
          </div>
        </details>
      )}
    </div>
  );
}

function Group({ g, look, sampled, title, set, drop }: {
  g: SharedTable; look: SharedLook | null; sampled: boolean; title: (t: string) => string;
  set: (g: SharedTable) => void; drop: () => void;
}) {
  const info = look?.groups.find((x) => x.id === g.id);
  const of = (t: string) => info?.members.find((m) => m.table === t);
  const width = Math.max(1, ...g.members.map((m) => m.match.length));
  const setMember = (i: number, patch: Partial<SharedMember>) =>
    set({ ...g, members: g.members.map((m, j) => (j === i ? { ...m, ...patch } : m)) });
  const setMatch = (i: number, at: number, column: string) => {
    const match = Array.from({ length: width }, (_, n) => g.members[i].match[n] ?? "");
    match[at] = column;
    setMember(i, { match: match.filter((x, n) => x || n < at) });
  };
  const missing = g.members.some((m) => m.match.filter(Boolean).length < width);
  const first = of(g.members[0]?.table);
  const flat = (n: string) => n.toLowerCase().replace(/[^a-z0-9]/g, "");
  const firstNames = new Set((first?.columns ?? []).map(flat));
  return (
    <div className="shared-group" data-testid="shared-group">
      <div className="row between">
        <label className="row gap"><b>One dimension:</b> dim_
          <input aria-label="Name of the shared dimension" value={g.name} onChange={(e) => set({ ...g, name: e.target.value })} /></label>
        <button className="link" onClick={drop}>Keep them apart</button>
      </div>
      {missing && <p className="note">Pick the column that recognizes a record in every source, for example an email, a tax number or a product code.</p>}
      <div className="scroll">
        <table className="grid">
          <thead><tr><th>Source</th><th>Recognized by</th><th>In your sample</th><th></th></tr></thead>
          <tbody>
            {g.members.map((m, i) => {
              const x = of(m.table);
              const best = info?.options.find((o) => o.table === m.table)?.candidates ?? [];
              return (
                <tr key={m.table}>
                  <td>{title(m.table)}{i === 0 && <div className="muted small">wins where both have a value</div>}</td>
                  <td>
                    {Array.from({ length: width }, (_, n) => (
                      <select key={n} aria-label={`Match column ${n + 1} of ${title(m.table)}`} value={m.match[n] ?? ""}
                        onChange={(e) => setMatch(i, n, e.target.value)}>
                        <option value="">choose a column</option>
                        {(x?.columns ?? m.match).map((c) => {
                          const hit = i > 0 && n === 0 ? best.find((b) => b.columns[1] === c && b.columns[0] === g.members[0].match[0]) : undefined;
                          return <option key={c} value={c}>{c}{hit?.rate ? " (values match)" : ""}</option>;
                        })}
                      </select>
                    ))}
                  </td>
                  <td className="small">
                    {!sampled ? <span className="muted">no rows loaded</span> : !x || !x.rows ? <span className="muted">no rows</span> : (<>
                      {i === 0 ? <div>{x.rows} rows</div>
                        : <div><span className={`status ${x.matched ? "pass" : "fail"}`}>{x.matched} of {x.rows} match</span></div>}
                      {x.missing > 0 && <div>{x.missing} not in {title(g.members[0].table)}{x.examples.length ? `: ${x.examples.join(", ")}` : ""}</div>}
                      {x.blank > 0 && <div>{x.blank} with nothing to match on</div>}
                      {x.twice > 0 && <div>{x.twice} double</div>}
                    </>)}
                  </td>
                  <td>{i > 0 && <button className="link" onClick={() => set({ ...g,
                    members: [m, ...g.members.filter((o) => o !== m)].map((o) => ({ ...o, columns: {} })) })}>Let it win</button>}</td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      {!sampled && <p className="muted small">Load sample rows in step 5 and come back to see how many match.</p>}
      {info?.personal && <p className="muted small">This column is personal data, so the warehouse stores a number made from it, never the value.</p>}
      <div className="row gap">
        <label className="row gap small"><input type="checkbox" checked={g.ignore_punctuation}
          onChange={(e) => set({ ...g, ignore_punctuation: e.target.checked })} />Ignore spaces, dashes and dots (AB-12 = AB12)</label>
        {!missing && width < 3 && <button className="link" onClick={() => set({ ...g, members: g.members.map((m) => ({ ...m, match: [...m.match, ""] })) })}>+ Match on one more column</button>}
        {width > 1 && <button className="link" onClick={() => set({ ...g, members: g.members.map((m) => ({ ...m, match: m.match.slice(0, width - 1) })) })}>Remove the last column</button>}
      </div>
      <p className="muted small">Records only one source knows stay in, as their own row. Step 6 counts them after every load.</p>
      {g.members.slice(1).map((m, j) => {
        const other = (of(m.table)?.columns ?? []).filter((c) => !firstNames.has(flat(c)) && !m.match.includes(c) && c !== of(m.table)?.key);
        if (!other.length || !first) return null;
        return (
          <details key={m.table} className="small">
            <summary className="small">Columns of {title(m.table)} with another name ({Object.keys(m.columns).length} paired)</summary>
            {other.map((c) => (
              <label key={c} className="row gap"><code>{c}</code> is the same as
                <select aria-label={`${c} is the same as`} value={m.columns[c] ?? ""} onChange={(e) => {
                  const columns = { ...m.columns };
                  if (e.target.value) columns[c] = e.target.value; else delete columns[c];
                  setMember(j + 1, { columns });
                }}>
                  <option value="">nothing (a column of its own)</option>
                  {first.columns.filter((n) => n !== first.key).map((n) => <option key={n} value={n}>{n}</option>)}
                </select></label>
            ))}
          </details>
        );
      })}
    </div>
  );
}
