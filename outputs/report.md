# Run report

Final state: **DONE**

Run `20261217T103236Z-b21053`, batch date 2026-02-01, input fingerprint `f9a97d16b7e5e342`.

## State log

| state | attempt | event | seconds | failure |
|---|---|---|---|---|
| DISCOVER | 1 | ok | 21.96 |  |
| VALIDATE | 1 | ok | 53.1 |  |
| BUILD | 1 | ok | 0.02 |  |
| LAND | 1 | ok | 2.35 |  |
| DBT_BUILD | 1 | ok | 6.41 |  |
| DONE | 1 | end | 0.0 |  |

## Relationships after quarantine (policy: keep_flagged)

| relationship | source orphans | broken by parent quarantine | parent keys | held | amounts |
|---|---|---|---|---|---|
| order_items.order_id -> orders.order_id | 0 | 22,619 | 9,431 | 0 | unit_price 8,199,435.17, discount_pct 792.85 |
| order_items.sku -> products.sku | 4,863 | 0 | 0 | 0 | unit_price 0.00, discount_pct 0.00 |
| orders.customer_id -> customers.customer_id | 2,000 | 6,086 | 792 | 0 | order_total 8,843,231.05 |
| orders.store_id -> stores.store_id | 0 | 0 | 0 | 0 | order_total 0.00 |
| payments.order_ref -> orders.order_id | 0 | 9,416 | 8,886 | 0 | amount 12,382,079.37 |
| returns.order_id -> orders.order_id | 98 | 467 | 467 | 0 | refund_amount 290,828.42 |
| returns.sku -> products.sku | 0 | 0 | 0 | 0 | refund_amount 0.00 |

## Schema inference vs answer key

| method | columns typed correctly |
|---|---|
| agent | 54/54 (100.0%) |
| pandas_default | 37/54 (68.5%) |
| duckdb_sniff | 44/54 (81.5%) |

Primary keys: 7/7. Foreign keys: 7/7 found, 0 spurious (precision 100%, recall 100%).

## Defects caught vs injected

| rule set | recall | flagged rows | row precision |
|---|---|---|---|
| agent | 96.8% | 44,876 | 98.5% |
| naive_baseline | 29.5% | 934,316 | 3.4% |
| agent_without_typo_check | 92.0% | 42,688 | 98.4% |

| defect | injected | agent caught | recall |
|---|---|---|---|
| duplicate_row | 4,316 | 4,316 | 100.0% |
| future_date | 2,300 | 2,300 | 100.0% |
| invalid_enum | 4,016 | 2,546 | 63.4% |
| malformed_email | 300 | 300 | 100.0% |
| negative_value | 6,879 | 6,879 | 100.0% |
| null_required | 9,179 | 9,179 | 100.0% |
| orphan_fk | 6,961 | 6,961 | 100.0% |
| outlier_value | 4,863 | 4,863 | 100.0% |
| type_corruption | 6,863 | 6,863 | 100.0% |

| rule | rows flagged with no injected defect |
|---|---|
| orders__status__in_set | 322 |
| order_items__quantity__outlier | 311 |
| orders__order_total__outlier | 17 |
| payments__amount__outlier | 17 |
| returns__refund_amount__outlier | 2 |

## dbt build

Models: {'success': 31}. Tests: {'pass': 91, 'warn': 5}. Elapsed 4.5 s.

Warned tests (failing rows): {'relationships_stg_orders_customer_id__customer_id__ref_stg_customers_': 6086, 'relationships_stg_order_items_order_id__order_id__ref_stg_orders_': 22619, 'relationships_stg_payments_order_ref__order_id__ref_stg_orders_': 9416, 'relationships_stg_returns_order_id__order_id__ref_stg_orders_': 467, 'relationships_fct_orders_customer_id__customer_id__ref_dim_customer_': 6086}

| table | rejected by dbt SQL | blocked by pandas | both | only SQL | only pandas |
|---|---|---|---|---|---|
| customers | 1,200 | 1,200 | 1,200 | 0 | 0 |
| order_items | 19,452 | 19,452 | 19,452 | 0 | 0 |
| orders | 11,507 | 11,507 | 11,507 | 0 | 0 |
| payments | 7,409 | 7,409 | 7,409 | 0 | 0 |
| products | 0 | 0 | 0 | 0 | 0 |
| returns | 98 | 98 | 98 | 0 | 0 |
| stores | 0 | 0 | 0 | 0 | 0 |

Mart row counts: dim_customer 59,100, dim_product 4,000, dim_store 120, fct_order_items 953,193, fct_orders 390,493, fct_payments 397,725, fct_returns 19,477, agg_orders_daily 731, agg_payments_daily 733, agg_returns_daily 758
