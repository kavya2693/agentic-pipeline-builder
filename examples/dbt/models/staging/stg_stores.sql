-- Rows of stores.csv that pass every blocking rule, typed and standardised.
with clean as (
    select * from {{ ref('stg_stores__checked') }} where len(failed_rules) = 0
),
linked as (
    select clean.*, false as has_unresolved_parent
    from clean
)

select
    _row_id,
    store_id,
    store_name,
    lower(region) as region,
    opened_on,
    is_online,
    square_meters,
    len(warned_rules) > 0 as has_warnings,
    has_unresolved_parent
from linked
