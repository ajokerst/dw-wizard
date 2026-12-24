"""The SQL Server and Fabric calendar reaches its last day, whatever the range."""
import re

import duckdb
import pytest

from dwwizard.sqlgen import dim_date_select


def days(sql):
    """First day, last day and row count of the generated number tables, run in DuckDB."""
    inner = re.search(r"FROM \((\s+SELECT DATEADD.*)\) AS days$", sql, re.S).group(1)
    inner = re.sub(r"DATEADD\(DAY, (.*?),\s+CAST\('(.*?)' AS DATE\)\)", r"DATE '\2' + CAST(\1 AS INTEGER)", inner, flags=re.S)
    inner = re.sub(r"DATEDIFF\(DAY, (CAST\('.*?' AS DATE\)), (CAST\('.*?' AS DATE\))\)", r"DATEDIFF('day', \1, \2)", inner)
    return duckdb.sql(f"SELECT CAST(MIN(dt) AS VARCHAR), CAST(MAX(dt) AS VARCHAR), COUNT(DISTINCT dt), COUNT(*) FROM ({inner}) AS t").fetchall()[0]


@pytest.mark.parametrize("target", ["tsql", "fabric"])
@pytest.mark.parametrize("start,end,count", [(2000, 2035, 13149), (1753, 2035, 103363), (1900, 9999, 2958464)])
def test_calendar_reaches_the_last_day(target, start, end, count):
    assert days(dim_date_select(target, start, end)) == (f"{start}-01-01", f"{end}-12-31", count, count)


def test_long_ranges_cannot_overflow_a_date():
    assert "CASE WHEN" in dim_date_select("tsql", 1900, 9999).split("DATEADD")[1]
