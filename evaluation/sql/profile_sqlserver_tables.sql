-- DW Wizard: lightweight SQL Server profiling (read-only, but scans every table)
-- Run in: the source database, e.g. WideWorldImporters. Use a copy or test server,
-- not production: it reads every row of every user table once per column.
-- Distinct counts compare values in their own type; (max) text and binary columns are
-- compared on their first 4000 characters, so their distinct count is approximate.
SET NOCOUNT ON;
IF OBJECT_ID('tempdb..#DWProfile') IS NOT NULL DROP TABLE #DWProfile;
CREATE TABLE #DWProfile(
 schema_name sysname, table_name sysname, column_name sysname NULL,
 row_count bigint, null_count bigint NULL, distinct_count bigint NULL
);
DECLARE @s sysname, @t sysname, @c sysname, @maxlen smallint, @expr nvarchar(400),
        @sql nvarchar(max);
DECLARE cur CURSOR LOCAL FAST_FORWARD FOR
SELECT s.name, t.name, c.name, c.max_length
FROM sys.tables t
JOIN sys.schemas s ON s.schema_id = t.schema_id
LEFT JOIN sys.columns c ON c.object_id = t.object_id
 AND c.system_type_id NOT IN (34, 35, 99, 240, 241)   -- image, text, ntext, CLR (spatial, hierarchyid), xml
WHERE t.is_ms_shipped = 0
ORDER BY s.name, t.name, c.column_id;
OPEN cur;
FETCH NEXT FROM cur INTO @s, @t, @c, @maxlen;
WHILE @@FETCH_STATUS = 0
BEGIN
 IF @c IS NULL
 BEGIN
  SET @sql = N'INSERT INTO #DWProfile(schema_name, table_name, row_count) SELECT @s, @t, COUNT_BIG(*) FROM '
           + QUOTENAME(@s) + N'.' + QUOTENAME(@t) + N';';
  EXEC sys.sp_executesql @sql, N'@s sysname, @t sysname', @s = @s, @t = @t;
 END
 ELSE
 BEGIN
  SET @expr = CASE WHEN @maxlen = -1
                   THEN N'TRY_CONVERT(nvarchar(4000), ' + QUOTENAME(@c) + N')'
                   ELSE QUOTENAME(@c) END;
  SET @sql = N'INSERT INTO #DWProfile(schema_name, table_name, column_name, row_count, null_count, distinct_count)
   SELECT @s, @t, @c, COUNT_BIG(*),
   SUM(CASE WHEN ' + QUOTENAME(@c) + N' IS NULL THEN CONVERT(bigint, 1) ELSE CONVERT(bigint, 0) END),
   COUNT_BIG(DISTINCT ' + @expr + N')
   FROM ' + QUOTENAME(@s) + N'.' + QUOTENAME(@t) + N';';
  EXEC sys.sp_executesql @sql, N'@s sysname, @t sysname, @c sysname', @s = @s, @t = @t, @c = @c;
 END;
 FETCH NEXT FROM cur INTO @s, @t, @c, @maxlen;
END;
CLOSE cur; DEALLOCATE cur;
SELECT schema_name, table_name, column_name, row_count, null_count, distinct_count,
 CASE WHEN row_count = 0 OR null_count IS NULL THEN NULL
      ELSE CONVERT(decimal(9,4), null_count * 1.0 / row_count) END AS null_fraction,
 CASE WHEN row_count = 0 OR distinct_count IS NULL THEN NULL
      ELSE CONVERT(decimal(9,4), distinct_count * 1.0 / row_count) END AS distinct_ratio
FROM #DWProfile
ORDER BY schema_name, table_name, column_name;
DROP TABLE #DWProfile;
