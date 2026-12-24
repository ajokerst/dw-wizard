import { useState } from "react";
import { api } from "./api";
import type { RestAuth, RestConfig, RestProbe, SampleTable, Schema } from "./types";

const SIGN_IN: Record<RestAuth["kind"], string> = {
  none: "None", api_key_header: "API key in a header", api_key_query: "API key in the address",
  bearer: "Bearer token", basic: "User name and password", oauth2: "OAuth 2 client credentials",
};
const SECRET: Record<RestAuth["kind"], string> = {
  none: "", api_key_header: "API key", api_key_query: "API key", bearer: "Token", basic: "Password", oauth2: "Client secret",
};
// kind -> label, and the settings it starts with when you pick it yourself
const PAGING: Record<string, [string, Record<string, string | number>]> = {
  none: ["One call, no paging", {}],
  next_url: ["Next page address in the answer", { next_field: "next" }],
  link_header: ["Link header", {}],
  cursor: ["Cursor", { cursor_field: "next_cursor", cursor_param: "cursor" }],
  page: ["Page number", { page_param: "page", start: 1 }],
  offset: ["Offset and limit", { offset_param: "offset", size_param: "limit", size: 100, start: 0 }],
};
const SETTING: Record<string, string> = {
  next_field: "Field with the next address", cursor_field: "Field with the cursor", cursor_param: "Cursor parameter",
  page_param: "Page parameter", start: "First page or offset", offset_param: "Offset parameter",
  size_param: "Page size parameter", size: "Page size",
};

type Changes = { records?: string; paging?: Record<string, string | number>; since_param?: string; since_field?: string; name?: string };

/** Paste an address, try it, check what was found, add it. */
export default function RestForm({ source, current, onAdd }: {
  source: string; current: RestConfig | null;
  onAdd: (schema: Schema, config: RestConfig, samples: Record<string, SampleTable>, endpoints: string[]) => void;
}) {
  const [url, setUrl] = useState("");
  const [auth, setAuth] = useState<RestAuth>(current?.auth ?? { kind: "none" });
  const [secret, setSecret] = useState("");      // memory only
  const [found, setFound] = useState<RestProbe | null>(null);
  const [changes, setChanges] = useState<Changes>({});
  const [dirty, setDirty] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [added, setAdded] = useState<string | null>(null);

  const change = (c: Changes) => { setChanges({ ...changes, ...c }); setDirty(true); };
  const fresh = () => { setFound(null); setChanges({}); setDirty(false); setError(null); };
  const setA = (k: keyof RestAuth) => (e: React.ChangeEvent<HTMLInputElement>) => { setAuth({ ...auth, [k]: e.target.value }); setDirty(true); };

  const tryIt = async () => {
    setBusy(true); setError(null); setAdded(null);
    try {
      // A path on its own belongs to the API already added under this source name.
      const relative = current && !/^[a-z]+:\/\//i.test(url.trim());
      const got = await api.restTest({ url: url.trim(), base_url: relative ? current.base_url : "", source,
        auth: { ...auth, secret: secret || null }, ...changes });
      setFound(got); setAuth(got.config.auth); setDirty(false);
    } catch (e) { setError((e as Error).message); }
    finally { setBusy(false); }
  };

  const add = () => {
    if (!found) return;
    const mine = found.config;
    if (current && current.base_url !== mine.base_url) {
      setError(`${source} already reads ${current.base_url}. Give this API another source name.`);
      return;
    }
    const names = new Set(mine.endpoints.map((e) => e.name));
    onAdd(found.schema, { base_url: mine.base_url, auth: mine.auth,
      endpoints: [...(current?.endpoints ?? []).filter((e) => !names.has(e.name)), ...mine.endpoints],
      tables: [...(current?.tables ?? []).filter((t) => !names.has(t.endpoint)), ...mine.tables],
    }, found.samples, [...names]);
    setAdded(found.schema.tables.map((t) => t.name).join(", "));
    setUrl(""); fresh();
  };

  const paging = changes.paging ?? found?.paging;
  const columns = found?.schema.tables[0]?.columns.map((c) => c.name) ?? [];
  const sinceParam = changes.since_param ?? found?.since_param ?? "";

  return (
    <div className="form">
      {current && <p className="small">Already added from <b>{current.base_url}</b>: {current.endpoints.map((e) => e.name).join(", ")}.
        Type another path to add more.</p>}
      <label className="field"><span>{current ? "Next path or address" : "API address"}</span>
        <input value={url} onChange={(e) => { setUrl(e.target.value); fresh(); }}
          placeholder={current ? "v1/customers" : "https://api.example.com/v1/orders"} /></label>
      <label className="field"><span>Sign-in</span>
        <select value={auth.kind} onChange={(e) => { setAuth({ kind: e.target.value as RestAuth["kind"] }); setSecret(""); setDirty(true); }}>
          {Object.entries(SIGN_IN).map(([k, v]) => <option key={k} value={k}>{v}</option>)}
        </select></label>
      {(auth.kind === "api_key_header" || auth.kind === "api_key_query") && (
        <label className="field"><span>{auth.kind === "api_key_header" ? "Header name" : "Parameter name"}</span>
          <input value={auth.name ?? ""} onChange={setA("name")} placeholder={auth.kind === "api_key_header" ? "X-API-Key" : "api_key"} /></label>
      )}
      {auth.kind === "basic" && <label className="field"><span>User name</span><input value={auth.username ?? ""} onChange={setA("username")} /></label>}
      {auth.kind === "oauth2" && (<>
        <label className="field"><span>Token address</span><input value={auth.token_url ?? ""} onChange={setA("token_url")} placeholder="https://login.example.com/oauth/token" /></label>
        <label className="field"><span>Client ID</span><input value={auth.client_id ?? ""} onChange={setA("client_id")} /></label>
        <label className="field"><span>Scope (optional)</span><input value={auth.scope ?? ""} onChange={setA("scope")} /></label>
      </>)}
      {auth.kind !== "none" && (
        <label className="field"><span>{SECRET[auth.kind]}</span>
          <input type="password" autoComplete="off" value={secret} onChange={(e) => { setSecret(e.target.value); setDirty(true); }} /></label>
      )}
      {(!found || dirty) && <button className="primary" disabled={busy || !url.trim()} onClick={tryIt}>{busy ? "Trying..." : "Try it"}</button>}
      {!found && <p className="muted small">Only reads (GET). The key is never saved.</p>}
      {error && <p className="error">{error}</p>}
      {added && <p className="note" role="status">Added: {added}.</p>}

      {found && paging && (
        <div className="rest-found" data-testid="rest-found">
          <h3>Found {found.rows} records in {found.pages} page{found.pages === 1 ? "" : "s"}</h3>
          {found.notes.map((n) => <p key={n} className="note">{n}</p>)}
          <label className="field"><span>Records are in</span>
            <select value={changes.records ?? found.records} onChange={(e) => change({ records: e.target.value })}>
              {Array.from(new Set([found.records, ...found.record_choices])).map((r) => <option key={r} value={r}>{r || "the whole answer"}</option>)}
            </select></label>
          <label className="field"><span>Paging</span>
            <select value={paging.kind} onChange={(e) => change({ paging: e.target.value === found.paging.kind ? found.paging
              : { ...PAGING[e.target.value][1], kind: e.target.value } })}>
              {Object.entries(PAGING).map(([k, [v]]) => <option key={k} value={k}>{v}</option>)}
            </select></label>
          {Object.entries(paging).filter(([k]) => SETTING[k]).map(([k, v]) => (
            <label key={k} className="field"><span>{SETTING[k]}</span>
              <input value={String(v)} onChange={(e) => change({ paging: { ...paging, [k]: e.target.value } })} /></label>
          ))}
          <details open={!!sinceParam}>
            <summary className="small">Copy only new and changed rows (optional)</summary>
            <label className="field"><span>Changed-since parameter</span>
              <input value={sinceParam} onChange={(e) => change({ since_param: e.target.value })} placeholder="updated_since" /></label>
            <label className="field"><span>Field it compares</span>
              <select value={changes.since_field ?? found.since_field} onChange={(e) => change({ since_field: e.target.value })}>
                <option value="">Choose...</option>
                {columns.map((c) => <option key={c} value={c}>{c}</option>)}
              </select></label>
          </details>
          {found.schema.tables.map((t) => (
            <p key={t.name} className="small rest-fields"><b>{t.name}</b> ({t.columns.length} fields): {t.columns.map((c) => c.name).join(", ")}</p>
          ))}
          <label className="field"><span>Table name</span>
            <input value={changes.name ?? found.config.endpoints[0].name} onChange={(e) => change({ name: e.target.value })} /></label>
          {!dirty && <button className="primary" onClick={add}>Add</button>}
        </div>
      )}
    </div>
  );
}
