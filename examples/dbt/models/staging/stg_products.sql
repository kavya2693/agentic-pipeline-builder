-- Rows of products.json that pass every blocking rule, typed and standardised.
with clean as (
    select * from {{ ref('stg_products__checked') }} where len(failed_rules) = 0
),
linked as (
    select clean.*, false as has_unresolved_parent
    from clean
)

select
    _row_id,
    sku,
    product_name,
    lower(category) as category,
    list_price,
    launched_on,
    is_active,
    weight_kg,
    lower(attributes_brand) as attributes_brand,
    lower(attributes_color) as attributes_color,
    len(warned_rules) > 0 as has_warnings,
    has_unresolved_parent
from linked
