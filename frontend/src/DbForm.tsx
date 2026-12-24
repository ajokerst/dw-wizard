import { useState } from "react";

const ENGINES: Record<string, string> = {
  sqlserver: "SQL Server / Azure SQL", fabric: "Fabric Warehouse / Lakehouse SQL endpoint",
  postgres: "Postgres", duckdb: "DuckDB file",
};
const PORTS: Record<string, string> = { sqlserver: "1433", fabric: "1433", postgres: "5432",
  oracle: "1521", mysql: "3306", mariadb: "3306" };

export default function DbForm({ busy, onConnect, engines = ENGINES, button = "Read metadata", source = true }: {
  busy: boolean; onConnect: (r: Record<string, unknown>) => void; engines?: Record<string, string>;
  button?: string; source?: boolean;      // source: reading source tables, not a warehouse
}) {
  // A source card names its database already, so there is nothing to choose.
  const chooser = !source || Object.keys(engines).length > 1;
  const [f, setF] = useState({ kind: Object.keys(engines)[0], server: "", port: "", database: "",
    auth: Object.keys(engines)[0] === "fabric" ? "entra_interactive" : "sql",
    username: "", password: "", path: "", schemas: "", trust: false, views: false,
    tls: false, warehouse: "", role: "", keyFile: "" });
  const set = (k: string) => (e: React.ChangeEvent<HTMLInputElement | HTMLSelectElement>) =>
    setF({ ...f, [k]: e.target.value });
  const isOdbc = f.kind === "sqlserver" || f.kind === "fabric";
  const isMy = f.kind === "mysql" || f.kind === "mariadb";
  const isSnow = f.kind === "snowflake";
  const needsUser = !["entra_default", "windows"].includes(f.auth);
  const needsPassword = needsUser && !["entra_interactive", "browser"].includes(f.auth);
  const submit = () => onConnect({
    kind: f.kind, server: f.server || null, database: f.database || null,
    port: f.port ? Number(f.port) : null, auth: f.auth, username: f.username || null,
    password: f.password || null, path: f.path || null,
    trust_server_certificate: isOdbc && f.trust, include_views: source && f.views,
    require_tls: isMy && f.tls, warehouse: isSnow ? f.warehouse || null : null,
    role: isSnow ? f.role || null : null, key_file: f.auth === "key_pair" ? f.keyFile || null : null,
    schemas: f.schemas ? f.schemas.split(",").map((s) => s.trim()).filter(Boolean) : null,
  });

  return (
    <div className="form">
      {chooser && (
        <label className="field"><span>Engine</span>
          <select value={f.kind} onChange={(e) => setF({ ...f, kind: e.target.value,
            auth: e.target.value === "fabric" ? "entra_interactive" : f.auth })}>
            {Object.entries(engines).map(([k, v]) => <option key={k} value={k}>{v}</option>)}
          </select>
        </label>
      )}
      {f.kind === "duckdb" ? (
        <label className="field"><span>File path</span><input value={f.path} onChange={set("path")} /></label>
      ) : (
        <>
          <label className="field"><span>{isSnow ? "Account" : "Server"}</span>
            <input value={f.server} onChange={set("server")} placeholder={isSnow ? "myorg-myaccount" : ""} /></label>
          {!isSnow && <label className="field"><span>Port</span>
            <input value={f.port} onChange={set("port")} placeholder={PORTS[f.kind] ?? "default"} /></label>}
          <label className="field"><span>{f.kind === "oracle" ? "Service name" : "Database"}</span>
            <input value={f.database} onChange={set("database")} placeholder={f.kind === "oracle" ? "ORCLPDB1" : ""} /></label>
          {isSnow && (<>
            <label className="field"><span>Warehouse</span><input value={f.warehouse} onChange={set("warehouse")} placeholder="COMPUTE_WH" /></label>
            <label className="field"><span>Role (optional)</span><input value={f.role} onChange={set("role")} /></label>
            <label className="field"><span>Sign-in</span>
              <select value={f.auth} onChange={set("auth")}>
                <option value="sql">User name and password</option>
                <option value="browser">Browser (single sign-on)</option>
                <option value="key_pair">Key pair</option>
              </select></label>
            {f.auth === "key_pair" && <label className="field"><span>Private key file</span>
              <input value={f.keyFile} onChange={set("keyFile")} placeholder="C:\keys\rsa_key.p8" /></label>}
          </>)}
          {isMy && (
            <label className="check small"><input type="checkbox" checked={f.tls}
              onChange={(e) => setF({ ...f, tls: e.target.checked })} />
              Require an encrypted connection (cloud servers)</label>
          )}
          {isOdbc && (
            <label className="field"><span>Auth</span>
              <select value={f.auth} onChange={set("auth")}>
                {f.kind !== "fabric" && <option value="sql">SQL login</option>}
                {f.kind !== "fabric" && <option value="windows">Windows login (this PC's account)</option>}
                <option value="entra_interactive">Entra interactive</option>
                <option value="entra_service_principal">Entra service principal</option>
                <option value="entra_default">Entra default (az login)</option>
              </select>
            </label>
          )}
          {isOdbc && f.kind !== "fabric" && (
            <label className="check small"><input type="checkbox" checked={f.trust}
              onChange={(e) => setF({ ...f, trust: e.target.checked })} />
              Trust the server certificate (local or self-signed servers only)</label>
          )}
          {needsUser && (
            <>
              <label className="field"><span>{f.auth === "entra_service_principal" ? "Client ID" : "Username"}</span>
                <input value={f.username} onChange={set("username")} /></label>
              {needsPassword && (
                <label className="field"><span>{f.auth === "entra_service_principal" ? "Client secret" : f.auth === "key_pair" ? "Key passphrase" : "Password"}</span>
                  <input type="password" value={f.password} onChange={set("password")} /></label>
              )}
            </>
          )}
        </>
      )}
      {source && (<>
        <label className="field"><span>Schemas (optional)</span>
          <input value={f.schemas} onChange={set("schemas")} placeholder="dbo, sales" /></label>
        <label className="check small"><input type="checkbox" checked={f.views}
          onChange={(e) => setF({ ...f, views: e.target.checked })} />
          Offer views as source tables too</label>
      </>)}
      <button className="primary" disabled={busy} onClick={submit}>{button}</button>
      <p className="muted small">{source ? "Credentials are never saved. They stay in memory while you are on this step, so you can check column types."
        : "Credentials are used for this one read and not stored."}</p>
    </div>
  );
}
