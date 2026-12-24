# Changelog

## Unreleased

### Fixed

- On SQL Server, Azure SQL and Fabric the calendar table stopped after 100,000 days. With a
  placeholder date such as 1753-01-01 in the data it ended in 2026 instead of 2035.

## 0.8.0 - 2026-12-23 - First public version

### Fixed

- Spark notebooks changed backslashes in the SQL they ran, which broke the hash key
  statements. The SQL is now passed to Spark unchanged.
- The server accepted requests addressed to any host name and file uploads from any web
  page. Only this computer's names and the app's own page are accepted now.
- Names containing line breaks, hand-edited check ids and typed values in dbt files could end
  up as code in generated scripts. They are now refused, flattened or escaped.
- A source name containing `..` could create zip entries outside the project folder.
- `checks/find_missing_rows.py` changed the words "true" and "false" inside table names, a
  source name with quotes could break the script, and a key starting with `=` became an
  Excel formula.
- An unrecognised column type is written as `NVARCHAR(MAX)` in external table scripts instead
  of being copied into the SQL.
- Downloading the zip failed when the project name had characters outside Latin-1.
- The DuckDB pipeline runner failed when a check value or description contained `;`.
- The sample test database can no longer read files or reach the network.
- Passwords and keys in a project file's connection settings are dropped.
- A model server address must start with `http://` or `https://`.
- The ODBC driver name is quoted like the other connection values.
- The screen text now says that the optional model review can send table and column names to
  a server elsewhere if you choose one.
