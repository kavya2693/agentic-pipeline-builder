-- Rows of customers.csv that pass every blocking rule, typed and standardised.
with clean as (
    select * from {{ ref('stg_customers__checked') }} where len(failed_rules) = 0
),
linked as (
    select clean.*, false as has_unresolved_parent
    from clean
)

select
    _row_id,
    customer_id,
    email,
    first_name,
    last_name,
    signup_date,
    lower(country) as country,
    lower(loyalty_tier) as loyalty_tier,
    phone,
    postal_code,
    marketing_opt_in,
    birth_year,
    len(warned_rules) > 0 as has_warnings,
    has_unresolved_parent
from linked
