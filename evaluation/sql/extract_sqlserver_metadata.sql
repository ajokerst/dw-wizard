-- DW Wizard: SQL Server schema metadata extraction (read-only)
-- Run in: the source database, e.g. WideWorldImporters, then again in WideWorldImportersDW.
-- Note: max_length is in bytes (nvarchar(50) shows 100); -1 means (max).
SET NOCOUNT ON;

-- Tables and descriptions
SELECT s.name AS schema_name, t.name AS table_name, ep.value AS table_description,
       t.create_date, t.modify_date
FROM sys.tables t
JOIN sys.schemas s ON s.schema_id=t.schema_id
LEFT JOIN sys.extended_properties ep
  ON ep.major_id=t.object_id AND ep.minor_id=0 AND ep.name=N'MS_Description'
WHERE t.is_ms_shipped=0 ORDER BY s.name,t.name;

-- Columns, SQL types, defaults, and descriptions
SELECT s.name AS schema_name,t.name AS table_name,c.column_id,c.name AS column_name,
       TYPE_NAME(c.user_type_id) AS data_type,c.max_length,c.precision,c.scale,
       c.is_nullable,c.is_identity,c.is_computed,dc.definition AS default_definition,
       ep.value AS column_description
FROM sys.tables t
JOIN sys.schemas s ON s.schema_id=t.schema_id
JOIN sys.columns c ON c.object_id=t.object_id
LEFT JOIN sys.default_constraints dc
  ON dc.parent_object_id=c.object_id AND dc.parent_column_id=c.column_id
LEFT JOIN sys.extended_properties ep
  ON ep.major_id=c.object_id AND ep.minor_id=c.column_id AND ep.name=N'MS_Description'
WHERE t.is_ms_shipped=0 ORDER BY s.name,t.name,c.column_id;

-- PK and unique keys
SELECT s.name AS schema_name,t.name AS table_name,i.name AS index_name,
       i.is_primary_key,i.is_unique,ic.key_ordinal,c.name AS column_name
FROM sys.tables t
JOIN sys.schemas s ON s.schema_id=t.schema_id
JOIN sys.indexes i ON i.object_id=t.object_id
JOIN sys.index_columns ic ON ic.object_id=i.object_id AND ic.index_id=i.index_id
JOIN sys.columns c ON c.object_id=ic.object_id AND c.column_id=ic.column_id
WHERE i.is_primary_key=1 OR i.is_unique=1
ORDER BY s.name,t.name,i.name,ic.key_ordinal;

-- Foreign keys (one row per column pair; preserves composite-key order)
SELECT ps.name AS parent_schema,pt.name AS parent_table,pc.name AS parent_column,
       rs.name AS referenced_schema,rt.name AS referenced_table,rc.name AS referenced_column,
       f.name AS foreign_key_name,fkc.constraint_column_id AS key_ordinal,
       f.delete_referential_action_desc,f.update_referential_action_desc
FROM sys.foreign_keys f
JOIN sys.foreign_key_columns fkc ON fkc.constraint_object_id=f.object_id
JOIN sys.tables pt ON pt.object_id=f.parent_object_id
JOIN sys.schemas ps ON ps.schema_id=pt.schema_id
JOIN sys.columns pc ON pc.object_id=fkc.parent_object_id AND pc.column_id=fkc.parent_column_id
JOIN sys.tables rt ON rt.object_id=f.referenced_object_id
JOIN sys.schemas rs ON rs.schema_id=rt.schema_id
JOIN sys.columns rc ON rc.object_id=fkc.referenced_object_id AND rc.column_id=fkc.referenced_column_id
ORDER BY ps.name,pt.name,f.name,fkc.constraint_column_id;

-- Views (semantic clues; do not treat as base tables)
SELECT s.name AS schema_name,v.name AS view_name,OBJECT_DEFINITION(v.object_id) AS view_definition
FROM sys.views v JOIN sys.schemas s ON s.schema_id=v.schema_id
WHERE v.is_ms_shipped=0 ORDER BY s.name,v.name;
