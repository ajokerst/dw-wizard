"""Step 4c on a real SQL Server (2022 or later): who sees what, proven with EXECUTE AS USER.

Called from tests/live_sqlserver_check.py:

    from live_security import run_security
    run_security(args, master, failures)
"""
import json
import os
import pathlib
import subprocess
import sys
import tempfile

import v09_scenarios as V

from dwwizard.output import bundle_files
from dwwizard.project import AccessRole, ColumnPrivacy, RowAccess, SecuritySettings


def _project(phase: int):
    p = V.project("tsql")
    columns = [ColumnPrivacy(table="crm.dbo.customers", column="FullName",
                             action="keep" if phase < 3 else "not_personal", roles=["r2"])]
    if phase == 2:
        columns.append(ColumnPrivacy(table="shop.dbo.orders", column="Status", action="keep",
                                     roles=["r2"], encrypt=True))
    p.security = SecuritySettings(
        limit_tables=True, limit_rows=phase < 3, columns=columns, roles=[
            AccessRole(id="r1", name="Sales", rows=[RowAccess(
                dimension="dim_customer", column="full_name", values=["Ann"], by_user=True)]),
            AccessRole(id="r2", name="Finance", tables=["fact_order"])])
    return p


def run_security(args, master, failures: list[str]) -> None:
    from live_sqlserver_check import connect

    before = len(failures)
    db = f"{args.database}_security"
    drop = (f"IF DB_ID(N'{db}') IS NOT NULL BEGIN ALTER DATABASE [{db}] SET SINGLE_USER "
            f"WITH ROLLBACK IMMEDIATE; DROP DATABASE [{db}]; END")
    master.execute(drop)
    master.execute(f"CREATE DATABASE [{db}]")

    def check(label, ok, said="") -> None:
        if not ok:
            failures.append(f"security {label}: {str(said)[-700:]}")

    with tempfile.TemporaryDirectory() as folder:
        root = pathlib.Path(folder)

        def write(phase) -> None:
            for path, text in bundle_files(_project(phase)).items():
                (root / path).parent.mkdir(parents=True, exist_ok=True)
                (root / path).write_text(text, encoding="utf-8")

        def tool(*words) -> tuple[int, str]:
            done = subprocess.run(
                [sys.executable, "warehouse.py", *words, "--env", "dev"], cwd=root,
                capture_output=True, text=True, encoding="utf-8",
                env={**os.environ, "PYTHONIOENCODING": "utf-8",
                     # a throwaway password for a scratch database that is dropped below
                     "DW_KEY_PASSWORD": "Scratch-" + os.urandom(16).hex() + "!a1"})
            return done.returncode, done.stdout + done.stderr

        write(1)
        settings = (f'[warehouse]\nserver = {json.dumps(args.server)}\ndatabase = "{db}"\n'
                    'login = "windows"\ntrust_server_certificate = true\n[security]\n'
                    'master_key_password_from = "env:DW_KEY_PASSWORD"\n')
        (root / "settings" / "dev.toml").write_text(settings, encoding="utf-8")
        con = None
        try:
            code, said = tool("deploy", "--yes")
            check("deploy", code == 0, said)
            con = connect(args.server, db, autocommit=True)

            def rows(sql, user=None):
                """The rows, or the word 'denied'."""
                if user:
                    con.execute(f"EXECUTE AS USER = '{user}'")
                try:
                    return [tuple(r) for r in con.execute(sql).fetchall()]
                except Exception as e:
                    if "permission was denied" in str(e):
                        return "denied"
                    raise
                finally:
                    if user:
                        con.execute("REVERT")

            for user in ("amy", "bob", "cat", "eve", "loader"):
                con.execute(f"CREATE USER [{user}] WITHOUT LOGIN")
            (root / "settings" / "dev.toml").write_text(
                settings + '[roles]\ndwr_sales = ["amy", "cat"]\ndwr_finance = ["bob", "cat"]\n'
                'dw_loader = ["loader"]\n', encoding="utf-8")
            code, said = tool("deploy", "--yes")
            check("members", code == 0 and "add amy to dwr_sales" in said, said)
            con.execute("INSERT INTO bronze.crm__dbo__customers VALUES (1, 'Ann'), (2, 'Bob')")
            con.execute("INSERT INTO bronze.shop__dbo__orders VALUES "
                        "(1, 1, '20250601', 10, 'ok', '2026-01-01'), "
                        "(2, 2, '20260228', 20, 'ok', '2026-02-28'), "
                        "(3, 1, '20260301', 30, 'ok', '2026-03-01')")
            code, said = tool("load")
            check("load", code == 0, said)

            orders = "SELECT order_id FROM gold.fact_order ORDER BY 1"
            names = "SELECT full_name FROM gold.dim_customer ORDER BY customer_key"

            def expect(label, sql, user, want):
                got = rows(sql, user)
                check(label, got == want, f"got {got}, expected {want}")

            expect("sales rows", orders, "amy", [(1,), (3,)])
            got = rows(names, "amy")
            check("sales sees a mask", got != "denied" and len(got) == 1 and got[0][0] != "Ann", got)
            expect("finance rows", orders, "bob", [(1,), (2,), (3,)])
            expect("finance has no dimension", names, "bob", "denied")
            expect("two roles", orders, "cat", [(1,), (2,), (3,)])
            check("finance member sees names", ("Ann",) in rows(names, "cat"), rows(names, "cat"))
            expect("no role", orders, "eve", "denied")
            expect("no bronze", "SELECT * FROM bronze.crm__dbo__customers", "cat", "denied")
            con.execute("INSERT INTO ops.user_access VALUES ('amy', 'r1', 'dim_customer', 'Bob')")
            expect("per person", orders, "amy", [(1,), (2,), (3,)])
            con.execute("DELETE FROM ops.user_access")

            # the loading account sees everything and a second load changes nothing
            con.execute("GRANT EXECUTE ON SCHEMA::gold TO [loader]")
            con.execute("GRANT EXECUTE ON SCHEMA::ops TO [loader]")
            con.execute("GRANT SELECT ON SCHEMA::gold TO [loader]")
            counts = ("SELECT (SELECT COUNT(*) FROM gold.fact_order), "
                      "(SELECT COUNT(*) FROM gold.dim_customer)")
            full = rows(counts)
            con.execute("EXECUTE AS USER = 'loader'")
            try:
                cur = con.execute("EXEC gold.load_all")
                while cur.nextset():
                    pass
            finally:
                con.execute("REVERT")
            expect("loader sees all", counts, "loader", full)
            expect("nothing lost or doubled", counts, None, full)
            try:
                con.execute("EXECUTE AS USER = 'amy'")
                con.execute("EXEC ops.assert_loader")
                check("a reader cannot load", False)
            except Exception:
                pass
            finally:
                con.execute("REVERT")

            def listed(when):
                """What the server says about masks."""
                for r in rows("SELECT OBJECT_NAME(object_id), name, is_masked, masking_function "
                              "FROM sys.masked_columns WHERE OBJECT_SCHEMA_NAME(object_id) = "
                              "'gold'"):
                    if r[1] in ("status", "full_name"):
                        print(f"  masks {when}: {r[0]}.{r[1]} is_masked={r[2]} {r[3]}")

            listed("before encryption")
            write(2)
            code, said = tool("deploy", "--yes")
            listed("after encryption")
            check("encrypt an existing column", code == 0, said)
            code, said = tool("load")
            check("load with encryption", code == 0, said)
            got = rows("SELECT DISTINCT status FROM gold.fact_order")
            check("gold holds a code", len(got) == 1 and len(got[0][0]) == 64, got)
            private = "SELECT DISTINCT status FROM gold.fact_order_private"
            expect("finance reads the value", private, "bob", [("ok",)])
            check("sales has no private view or only the code",
                  rows(private, "amy") in ("denied", got), rows(private, "amy"))
            code, said = tool("deploy", "--yes", "--all")
            check("run again", code == 0, said)

            write(3)
            code, said = tool("deploy", "--yes")
            check("choices taken back", code == 0, said)
            check("no policy left",
                  rows("SELECT COUNT(*) FROM sys.security_policies") == [(0,)])
            check("no mask left", rows("SELECT COUNT(*) FROM sys.masked_columns "
                                       "WHERE is_masked = 1") == [(0,)])
            check("sales sees names", ("Bob",) in rows(names, "amy"), rows(names, "amy"))
        except Exception as e:
            check("stopped", False, f"{type(e).__name__}: {e}")
        finally:
            if con is not None:
                con.close()
            if not args.keep:
                master.execute(drop)
    if len(failures) == before:
        print("  security: roles, rows, masks, encryption and re-runs behave on this server")
