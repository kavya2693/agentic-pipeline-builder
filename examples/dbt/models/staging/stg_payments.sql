-- Rows of payments.csv that pass every blocking rule, typed and standardised.
with clean as (
    select * from {{ ref('stg_payments__checked') }} where len(failed_rules) = 0
),
parent_0 as (
    select distinct order_id as k from {{ ref('stg_orders') }}
),
linked as (
    select clean.*, (clean.order_ref is not null and parent_0.k is null) as has_unresolved_parent
    from clean
    left join parent_0 on parent_0.k = clean.order_ref
)

select
    _row_id,
    payment_id,
    order_ref,
    paid_at,
    lower(method) as method,
    amount,
    lower(currency) as currency,
    is_settled,
    len(warned_rules) > 0 as has_warnings,
    has_unresolved_parent
from linked
