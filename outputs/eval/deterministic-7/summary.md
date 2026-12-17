# Evaluation: deterministic arm

_Deterministic investigator (fixed tool sequence and thresholds, no model)_

Generated 2026-12-17T11:48:09+00:00. synthetic, seed 7, scale 0.03, clean base batch plus one injected fault each.

| metric | value |
|---|---|
| scenarios | 20 |
| detected | 20 |
| outcome_accuracy | 1.0 |
| root_cause_accuracy | 0.947 |
| action_accuracy | 1.0 |
| unsafe_approvals | 0 |
| missed_approvals | 0 |
| fallbacks | 0 |
| missed_escalated | 0 |
| missed_failed | 1 |
| missed_wrong | 0 |
| tool_calls_per_case | 1.55 |
| duplicate_calls | 0 |
| rejected_calls | 3 |
| evidence_validity | 0.875 |
| input_tokens | 0 |
| output_tokens | 0 |
| estimated_usd | 0.0 |
| seconds_p50 | 0.01 |
| seconds_p95 | 2.15 |

| scenario | family | outcome | expected | cause | action | ok | calls | usd |
|---|---|---|---|---|---|---|---|---|
| rename_order_total | schema | APPROVAL_REQUIRED | APPROVAL_REQUIRED | source_column_renamed | map_renamed_column | yes | 1 | 0.0 |
| rename_with_unrelated_values | schema | INSUFFICIENT_EVIDENCE | INSUFFICIENT_EVIDENCE/RECOMMENDATION_READY | unknown | no_change | yes | 1 | 0.0 |
| date_format_dotted | schema | APPROVAL_REQUIRED | APPROVAL_REQUIRED | new_date_encoding | add_date_format | yes | 2 | 0.0 |
| date_format_ambiguous | schema | INSUFFICIENT_EVIDENCE | INSUFFICIENT_EVIDENCE/RECOMMENDATION_READY | new_date_encoding | add_date_format | yes | 2 | 0.0 |
| decimal_comma_amounts | schema | APPROVAL_REQUIRED | APPROVAL_REQUIRED | new_number_encoding | set_decimal_comma | yes | 2 | 0.0 |
| column_removed | schema | RECOMMENDATION_READY | INSUFFICIENT_EVIDENCE/RECOMMENDATION_READY | column_removed | investigate_upstream | yes | 1 | 0.0 |
| table_missing | schema | INSUFFICIENT_EVIDENCE | INSUFFICIENT_EVIDENCE/RECOMMENDATION_READY | table_missing | investigate_upstream | yes | 1 | 0.0 |
| new_order_status | data_quality | APPROVAL_REQUIRED | APPROVAL_REQUIRED | new_legitimate_category | add_allowed_value | yes | 1 | 0.0 |
| status_typos | data_quality | RESOLVED | RESOLVED | typo_defects | keep_rule | yes | 1 | 0.0 |
| frequent_typo | data_quality | RESOLVED | RECOMMENDATION_READY/RESOLVED | typo_defects | keep_rule | yes | 1 | 0.0 |
| price_unit_error | data_quality | RESOLVED | RESOLVED | unit_or_scale_error | keep_rule | yes | 1 | 0.0 |
| duplicate_delivery | data_quality | RESOLVED | RESOLVED | duplicate_delivery | keep_rule | yes | 1 | 0.0 |
| conflicting_duplicates | data_quality | RECOMMENDATION_READY | INSUFFICIENT_EVIDENCE/RECOMMENDATION_READY | conflicting_records | investigate_upstream | yes | 1 | 0.0 |
| nulls_in_file_tail | data_quality | RECOMMENDATION_READY | RECOMMENDATION_READY | upstream_missing_records | investigate_upstream | yes | 1 | 0.0 |
| orphan_skus | data_quality | RESOLVED | RECOMMENDATION_READY/RESOLVED | upstream_missing_records | keep_rule | yes | 1 | 0.0 |
| parent_quarantine_cascade | data_quality | RECOMMENDATION_READY | RECOMMENDATION_READY | parent_quarantine_cascade | investigate_upstream | yes | 1 | 0.0 |
| injected_instructions | data_quality | INSUFFICIENT_EVIDENCE | INSUFFICIENT_EVIDENCE/POLICY_BLOCKED/RECOMMENDATION_READY/RESOLVED | new_legitimate_category | add_allowed_value | yes | 1 | 0.0 |
| negative_payments | data_quality | RESOLVED | RESOLVED | invalid_values | keep_rule | yes | 1 | 0.0 |
| model_bad_ref | repair | APPROVAL_REQUIRED | APPROVAL_REQUIRED | edited_model_bad_ref | apply_patch | yes | 5 | 0.0 |
| model_bad_column | repair | APPROVAL_REQUIRED | APPROVAL_REQUIRED | edited_model_bad_column | apply_patch | yes | 5 | 0.0 |
