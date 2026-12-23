# Column naming

Step 3 renames every column to one standard. The rules live in `dwwizard/naming.py`.

Shared by every standard:

- One meaning per name; the last word says what kind of value it is.
- No object prefixes (`tbl_`, `col_`) and no storage types (`int`, `varchar`) in names.
- The source system's identifiers end in `_id`; keys made by the warehouse get their own ending.

| Meaning | House (and UPPER_CASE) | dbt style | Full words |
|---|---|---|---|
| Warehouse key | `_sk` | `_key` | `_key` |
| Source identifier | `_id` | `_id` | `_id` |
| Date | `_dt` | `_date` | as the source says |
| Date and time | `_ts` | `_at` | as the source says |
| Code | `_cd` | `_code` | `_code` |
| Name | `_nm` | `_name` | `_name` |
| Money | `_amt` | `_amount` | `_amount` |
| Yes / no | `is_`, `has_` | `is_`, `has_` | as the source says |

References: the dbt Labs style guide (https://docs.getdbt.com/best-practices/how-we-style/0-how-we-style-our-dbt-projects).
