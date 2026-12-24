"""The v0.9 daily load story on DuckDB. The SQL Server check runs the same steps."""
import duckdb
import v09_scenarios as V
from test_daily_loads import run as as_duckdb

from dwwizard import dq
from dwwizard.design import build_design


class Duck:
    target = "duckdb"

    def __init__(self):
        self.con = duckdb.connect()
        self.con.execute("CREATE SCHEMA dbo")

    def setup(self, files):
        for path in sorted(k for k in files if k.startswith("sql/0") and k[4:6] < "05"):
            self.con.execute(files[path])

    def native(self, sql):
        return as_duckdb(self.con, sql).fetchall()

    def ask(self, sql):
        return self.con.execute(sql).fetchall()

    def insert(self, schema, table, rows):
        if rows:
            self.con.executemany(f'INSERT INTO "{schema}"."{table}" VALUES '
                                 f"({', '.join('?' * len(rows[0]))})", rows)

    def load(self, files):
        self.con.execute(files["sql/05_load_gold.sql"])

    def gate(self, files):
        p = V.project("duckdb")
        rows = [self.con.execute(s).fetchone() for s in self.con.extract_statements(
            dq.render_sql_checks(p.checks, build_design(p), "duckdb"))]
        return " ".join(f"{i} ({n})" for i, sev, n in rows if sev == "error" and n)

    def clean_up(self, files):
        self.con.execute(files["sql/09_bronze_clean_up.sql"])


def test_four_days():
    assert V.run(Duck()) == []
