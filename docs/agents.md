# Incident investigation

When a batch breaks the reviewed contract, `pipeline-builder investigate` turns what broke
into incidents, sends each to an agent, and stops every material change at a human
approval. Decision record: [ADR-0002](adr/0002-model-investigation-under-deterministic-control.md).

```mermaid
flowchart LR
    B[("batch + contract")] --> D["detect incidents<br/>incidents.py"]
    D --> R{"route by kind"}
    R --> S["schema agent"]
    R --> Q["data-quality agent"]
    R --> P["repair agent"]
    S & Q & P --> L["bounded loop<br/>loop.py"]
    L -->|"provider down or budget spent"| F["deterministic investigator<br/>fallback.py"]
    L --> V["outcome by code<br/>evidence check · policy · re-verification"]
    F --> V
    V -->|"material change"| A[("approval request<br/>SQLite")]
    A -->|"approve + apply<br/>re-checked"| C[("new contract version<br/>or patched model")]
```

## Who decides what

| Decided by code | Decided by the model |
|---|---|
| whether something is an incident, and which agent gets it | which tool to call next, with which arguments |
| which tools exist and what arguments are valid | which explanations to consider, and which the evidence supports |
| how many turns, tool calls, repair attempts, tokens, seconds and dollars | the root cause, from the agent's fixed list |
| whether cited evidence came from a call that ran | which change to recommend, from the agent's fixed list |
| whether a recommended change survives re-measurement on the batch | whether to hand off to another agent (at most once) |
| whether a change weakens validation (blocked) | |
| the final outcome, and that every material change needs approval | |
| whether an approved change is still safe to apply | |

## Incidents

| Kind | Source | Agent |
|---|---|---|
| `column_renamed`, `column_removed`, `table_missing`, `format_changed` | drift against the contract | schema |
| `format_unrecognised` | discovery warning: date-like or number-like text in no known format | schema |
| `unexpected_category`, `numeric_outliers`, `negative_values`, `date_out_of_range`, `null_values`, `duplicate_keys`, `orphan_references`, `unparseable_values`, `pattern_mismatch` | a contract rule flagging at least 5 rows | data quality |
| `children_of_quarantined_parents` | integrity check after quarantine | data quality |
| `dbt_failure` | failed `dbt build` | repair |

Incident ids are a hash of the batch fingerprint, kind, table and column, so the same
batch gives the same ids.

## Tools

All read-only except the repair agent's patch staging, which writes only to a scratch
workspace. Results are aggregates or redacted samples, cut to 6,000 characters.

| Schema agent | Data-quality agent | Repair agent |
|---|---|---|
| `inspect_column_profile` | `inspect_quarantine_summary` | `inspect_dbt_failure` |
| `inspect_redacted_samples` | `compare_historical_distributions` | `inspect_generated_model` |
| `compare_previous_schema` | `investigate_null_patterns` | `inspect_schema_contract` |
| `test_date_formats` | `evaluate_duplicate_records` | `inspect_dependency_graph` |
| `test_numeric_formats` | `inspect_relationship_failures` | `identify_affected_models` |
| `calculate_parse_success` | `analyse_category_drift` | `propose_structured_patch` |
| `investigate_primary_key` | `evaluate_numeric_outliers` | `validate_candidate_patch` |
| `evaluate_foreign_key` | `compare_current_and_previous_rules` | `compile_candidate_model` |
| `compare_candidate_mappings` | `simulate_rule_change` | `run_isolated_tests` |
| `retrieve_contract_history` | `estimate_downstream_impact` | `compare_before_and_after_results` |

Repair operations: `replace_ref`, `replace_source_table`, `rename_column_reference`,
`restore_generated_model`. A patch is checked statically (refs resolve, sources are in the
contract, no self-reference, file unchanged), then compiled and built with its parents and
children in a copy of the dbt project and warehouse. At most two patches are tested per
incident.

## The loop

Defaults, all set in `.env` or the environment:

| Limit | Default |
|---|---|
| model turns | 6 (`LLM_MAX_ITERATIONS`) |
| model turns, repair agent | 10 (`LLM_REPAIR_MAX_ITERATIONS`) |
| tool calls | 10 (`LLM_MAX_TOOL_CALLS`) |
| repair attempts | 2 (`LLM_MAX_REPAIR_ATTEMPTS`) |
| input tokens per request | 40,000, estimated before sending |
| output tokens per request | 4,000 |
| wall time | 60 s |
| estimated spend, across runs | $5 (`LLM_MAX_BUDGET_USD`), checked against the worst case before every request |

A repeated call (same tool, same arguments) is refused and points at the earlier result.
An unknown tool, unknown argument, wrong type, over-long string or unknown table or
column is refused with a message the model can correct. On the last turn tools are
withdrawn. An answer that does not match the schema gets one retry.

## Outcomes

| Outcome | When |
|---|---|
| `RESOLVED` | the cause is explained and the contract is doing its job (for example typos correctly quarantined) |
| `RECOMMENDATION_READY` | explained, with advice that changes nothing (investigate upstream, keep as text) |
| `APPROVAL_REQUIRED` | a contract change or patch passed re-verification and waits for a person |
| `INSUFFICIENT_EVIDENCE` | no valid evidence, the model said it could not tell, or the change failed re-verification |
| `POLICY_BLOCKED` | the change would weaken validation |
| `FALLBACK_USED` | the provider failed or the budget ran out; the deterministic result follows it |
| `FAILED` | no valid answer within the limits |

## Data sent to a model provider

- Only aggregates, profiles and up to 15 sample values per call. Never a file or a table.
- Columns whose names suggest personal data (name, email, phone, address, account,
  birth, ...) are sent as character shapes: `Aisha Khan` becomes `Aaaaa Aaaa`.
- Other text has emails, phone numbers, digit runs of 9 or more and key-like strings
  replaced, and any value that reads like an instruction to a model removed.
- OpenAI requests use `store=False`. Reasoning items come back encrypted, stay in memory
  for the next turn of the same investigation, and are never logged or written.
- No chain of thought is requested or stored; the answer has a short summary and a
  justification.
- A paid provider runs only with `--confirm-spend`. Use synthetic data for model runs;
  the evaluation uses only the repository's generator.

## Approvals

```bash
pipeline-builder approvals list --db generated/approvals.db
pipeline-builder approvals show apr-... --db generated/approvals.db
pipeline-builder approvals approve apr-... --reviewer <name> --note "matches the source release notes"
pipeline-builder approvals apply apr-... --reviewer <name>          # contract change -> new version
pipeline-builder approvals apply apr-... --dbt-dir generated/dbt    # model patch
pipeline-builder approvals rollback apr-... --reviewer <name>
```

Each request stores the incident and run ids, the change, the contract as it was and as
it would be, the evidence, the verification, the impact, the contract version and batch
fingerprint it was made against, an expiry (72 h), the reviewer and a status history.
`apply` re-checks expiry, contract version, batch bytes and (for patches) the model
file's hash, then re-runs verification. Any mismatch marks the request `stale` or
`revalidation_failed` and changes nothing. After applying a contract change, re-run the
batch with `pipeline-builder run --contract <store>` to resume.

## Event log

`<out>/investigations/<run_id>/events.jsonl`, one line per event: investigation start and
end, each model turn (tokens, estimated cost, latency), each tool call (tool, redacted
arguments, ok or error, duplicate), handoffs and approval requests. No credentials, raw
rows or model reasoning.
