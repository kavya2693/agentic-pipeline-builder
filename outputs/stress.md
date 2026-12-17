# Stress runs

Scale 0.1 (about 40,000 orders). Run date 2026-02-01.

## Defect-rate sweep

| defect rate | types | PKs | FK recall | spurious FKs | DQ recall | row precision |
|---|---|---|---|---|---|---|
| 0.5% | 100.0% | 7/7 | 100% | 0 | 96.9% | 98.4% |
| 2.0% | 98.2% | 4/7 | 43% | 0 | 31.4% | 99.7% |
| 5.0% | 96.3% | 4/7 | 43% | 0 | 27.0% | 99.9% |
| 10.0% | 96.3% | 4/7 | 43% | 0 | 27.0% | 100.0% |

| defect | 0.5% | 2.0% | 5.0% | 10.0% |
|---|---|---|---|---|
| duplicate_row | 100% | 0% | 0% | 0% |
| future_date | 100% | 100% | 100% | 100% |
| invalid_enum | 64% | 0% | 0% | 0% |
| malformed_email | 100% | 100% | 100% | 100% |
| negative_value | 100% | 0% | 0% | 0% |
| null_required | 100% | 0% | 0% | 0% |
| orphan_fk | 100% | 70% | 70% | 70% |
| outlier_value | 100% | 100% | 100% | 100% |
| type_corruption | 100% | 29% | 0% | 0% |

## Same drops, rules frozen from last month's drop

Rules learned once on a separate 0.5% drop (seed 3), then enforced unchanged.

| defect rate | DQ recall | row precision | duplicate_row | future_date | invalid_enum | malformed_email | negative_value | null_required | orphan_fk | outlier_value | type_corruption |
|---|---|---|---|---|---|---|---|---|---|---|---|
| 0.5% | 97.8% | 98.5% | 100% | 100% | 75% | 100% | 100% | 100% | 100% | 100% | 100% |
| 2.0% | 97.4% | 99.7% | 100% | 100% | 71% | 100% | 100% | 100% | 100% | 100% | 100% |
| 5.0% | 97.7% | 99.9% | 100% | 100% | 74% | 100% | 100% | 100% | 100% | 100% | 100% |
| 10.0% | 97.7% | 100.0% | 100% | 100% | 73% | 100% | 100% | 100% | 100% | 100% | 100% |

## Format shift

Changed: customers.signup_date -> 15.03.2024; orders.order_total -> 1.234,50; payments.paid_at -> +04:00.

Type accuracy 94.4%. Wrong: customers.signup_date: string (true date), orders.order_total: string (true decimal), payments.paid_at: string (true timestamp).
DQ recall 91.8%, row precision 98.5%.
Format warnings raised by discovery: customers.signup_date: date_like_unrecognised, orders.order_total: number_like_unrecognised, payments.paid_at: date_like_unrecognised.
