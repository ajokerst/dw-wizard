# Changelog

## 0.13.3 - 2026-12-24

### Fixed

- On SQL Server the security script could stop with "does not have a data masking function" when a
  column was encrypted in an existing warehouse: SQL Server checks that statement even when the
  condition around it is false. It now runs only when there is a mask to remove. When it stopped,
  people saw nothing rather than too much.

## 0.13.2 - 2026-12-24

### Added

- Daily loads: databases copied by changes, failed checks stop the run, rows deleted in the source
  are marked, old copies in bronze can be cleaned up, big facts compare only recent days.
- `warehouse.py` in every zip: set up, check, deploy, load, restart, reload dates, run log, failure
  alerts, a schedule, and row counts from source to gold.
- `warehouse.py load` copies database tables and files into bronze without a pipeline service.
- Sources: REST APIs, Oracle, MySQL and MariaDB, Snowflake.
- Step 4c: personal data, masks, encryption, roles and row access.
- Step 6b: metrics and business questions. Step 6c: data contracts (ODCS).
- A Power BI project, and Spark notebooks with a run log and restart.
- Two sources can share one dimension. Checks are grouped and scored in five areas.

### Fixed

- A row deleted in the source could hide a late row that was never copied.
- `load --restart` could skip the table that failed when the design was deployed again in between,
  and ended as "ok" after a failed date reload.
- The same file twice in a folder was loaded twice.
- A number column that became text was not reported before the load failed.
- NVARCHAR to VARCHAR is a breaking change in a data contract.
- The copy overlap on DATE columns was rounded down.
- A source that sends no rows no longer removes rows from bronze.
- Shared columns keep VARCHAR(MAX) and every whole digit of a decimal.
- Keys inside nested connection settings in a project file are dropped too, and a line break in
  a server or database name can no longer end a comment in a generated script.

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
