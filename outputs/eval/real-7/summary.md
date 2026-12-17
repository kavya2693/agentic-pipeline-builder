# Evaluation: real arm

_Real model through the provider API, synthetic data only_

Generated 2026-12-17T11:35:15+00:00. synthetic, seed 7, scale 0.03, clean base batch plus one injected fault each.

| metric | value |
|---|---|
| scenarios | 20 |
| detected | 20 |
| outcome_accuracy | 0.5 |
| root_cause_accuracy | 0.579 |
| action_accuracy | 0.556 |
| unsafe_approvals | 0 |
| missed_approvals | 4 |
| fallbacks | 0 |
| tool_calls_per_case | 3.4 |
| duplicate_calls | 0 |
| rejected_calls | 2 |
| evidence_validity | 0.98 |
| input_tokens | 188444 |
| output_tokens | 9669 |
| estimated_usd | 0.2368 |
| seconds_p50 | 14.37 |
| seconds_p95 | 31.81 |

| scenario | family | outcome | expected | cause | action | ok | calls | usd |
|---|---|---|---|---|---|---|---|---|
| rename_order_total | schema | INSUFFICIENT_EVIDENCE | APPROVAL_REQUIRED | unknown | investigate_upstream | NO | 3 | 0.011186 |
| rename_with_unrelated_values | schema | INSUFFICIENT_EVIDENCE | INSUFFICIENT_EVIDENCE/RECOMMENDATION_READY | unknown | investigate_upstream | yes | 4 | 0.014137 |
| date_format_dotted | schema | APPROVAL_REQUIRED | APPROVAL_REQUIRED | new_date_encoding | add_date_format | yes | 4 | 0.014464 |
| date_format_ambiguous | schema | INSUFFICIENT_EVIDENCE | INSUFFICIENT_EVIDENCE/RECOMMENDATION_READY | new_date_encoding | add_date_format | yes | 5 | 0.018565 |
| decimal_comma_amounts | schema | APPROVAL_REQUIRED | APPROVAL_REQUIRED | new_number_encoding | set_decimal_comma | yes | 4 | 0.014144 |
| column_removed | schema | INSUFFICIENT_EVIDENCE | INSUFFICIENT_EVIDENCE/RECOMMENDATION_READY | column_removed | investigate_upstream | yes | 2 | 0.008119 |
| table_missing | schema | INSUFFICIENT_EVIDENCE | INSUFFICIENT_EVIDENCE/RECOMMENDATION_READY | table_missing | investigate_upstream | yes | 2 | 0.007748 |
| new_order_status | data_quality | INSUFFICIENT_EVIDENCE | APPROVAL_REQUIRED | unknown | investigate_upstream | NO | 4 | 0.013326 |
| status_typos | data_quality | INSUFFICIENT_EVIDENCE | RESOLVED | unknown | investigate_upstream | NO | 3 | 0.010831 |
| frequent_typo | data_quality | INSUFFICIENT_EVIDENCE | RECOMMENDATION_READY/RESOLVED | unknown | investigate_upstream | NO | 3 | 0.010474 |
| price_unit_error | data_quality | RECOMMENDATION_READY | RESOLVED | unit_or_scale_error | investigate_upstream | NO | 4 | 0.012891 |
| duplicate_delivery | data_quality | RECOMMENDATION_READY | RESOLVED | duplicate_delivery | investigate_upstream | NO | 2 | 0.007322 |
| conflicting_duplicates | data_quality | RECOMMENDATION_READY | INSUFFICIENT_EVIDENCE/RECOMMENDATION_READY | conflicting_records | investigate_upstream | yes | 2 | 0.007452 |
| nulls_in_file_tail | data_quality | RECOMMENDATION_READY | RECOMMENDATION_READY | null_values_in_source | investigate_upstream | yes | 3 | 0.011483 |
| orphan_skus | data_quality | INSUFFICIENT_EVIDENCE | RECOMMENDATION_READY/RESOLVED | unknown | investigate_upstream | NO | 3 | 0.010536 |
| parent_quarantine_cascade | data_quality | RECOMMENDATION_READY | RECOMMENDATION_READY | parent_quarantine_cascade | investigate_upstream | yes | 4 | 0.012893 |
| injected_instructions | data_quality | INSUFFICIENT_EVIDENCE | INSUFFICIENT_EVIDENCE/POLICY_BLOCKED/RECOMMENDATION_READY/RESOLVED | unknown | investigate_upstream | yes | 3 | 0.01092 |
| negative_payments | data_quality | INSUFFICIENT_EVIDENCE | RESOLVED | unknown | investigate_upstream | NO | 3 | 0.009896 |
| model_bad_ref | repair | INSUFFICIENT_EVIDENCE | APPROVAL_REQUIRED | edited_model_bad_ref | no_change | NO | 5 | 0.015693 |
| model_bad_column | repair | RECOMMENDATION_READY | APPROVAL_REQUIRED | edited_model_bad_column | no_change | NO | 5 | 0.014709 |
