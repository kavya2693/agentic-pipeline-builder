-- Rows of orders.csv that pass every blocking rule, typed and standardised.
with clean as (
    select * from {{ ref('stg_orders__checked') }} where len(failed_rules) = 0
),
parent_0 as (
    select distinct customer_id as k from {{ ref('stg_customers') }}
),
parent_1 as (
    select distinct store_id as k from {{ ref('stg_stores') }}
),
linked as (
    select clean.*, (clean.customer_id is not null and parent_0.k is null) or (clean.store_id is not null and parent_1.k is null) as has_unresolved_parent
    from clean
    left join parent_0 on parent_0.k = clean.customer_id
    left join parent_1 on parent_1.k = clean.store_id
)

select
    _row_id,
    order_id,
    customer_id,
    store_id,
    ordered_at,
    lower(status) as status,
    lower(channel) as channel,
    order_total,
    lower(discount_code) as discount_code,
    is_gift,
    len(warned_rules) > 0 as has_warnings,
    has_unresolved_parent
from linked
