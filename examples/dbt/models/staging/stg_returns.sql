-- Rows of returns.jsonl that pass every blocking rule, typed and standardised.
with clean as (
    select * from {{ ref('stg_returns__checked') }} where len(failed_rules) = 0
),
parent_0 as (
    select distinct order_id as k from {{ ref('stg_orders') }}
),
parent_1 as (
    select distinct sku as k from {{ ref('stg_products') }}
),
linked as (
    select clean.*, (clean.order_id is not null and parent_0.k is null) or (clean.sku is not null and parent_1.k is null) as has_unresolved_parent
    from clean
    left join parent_0 on parent_0.k = clean.order_id
    left join parent_1 on parent_1.k = clean.sku
)

select
    _row_id,
    return_id,
    order_id,
    sku,
    returned_on,
    lower(reason) as reason,
    refund_amount,
    len(warned_rules) > 0 as has_warnings,
    has_unresolved_parent
from linked
