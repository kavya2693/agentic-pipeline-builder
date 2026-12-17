# agentic-pipeline-builder

Turns a folder of raw source exports into a typed, tested dbt project with a row-level quarantine and an Airflow DAG, then investigates every later batch that breaks the reviewed data contract and holds each proposed fix for human approval.

[![ci](https://github.com/kavya2693/agentic-pipeline-builder/actions/workflows/ci.yml/badge.svg)](https://github.com/kavya2693/agentic-pipeline-builder/actions/workflows/ci.yml)
![python](https://img.shields.io/badge/python-3.11-blue)
![dbt](https://img.shields.io/badge/dbt-duckdb-orange)
![airflow](https://img.shields.io/badge/airflow-2.10-017CEE)
![openai](https://img.shields.io/badge/OpenAI-Responses_API-412991)
![license](https://img.shields.io/badge/license-MIT-green)

All data in this repository is synthetic, produced by a seeded generator with a known answer key.

## At a glance

| | |
|---|---|
| Problem | A nightly drop of 7 files and 1.86M rows arrives as untyped text. Default readers get 37 of 54 column types right (DuckDB auto-detect 44). Each later batch can rename a column, change a date format or add a status code, and someone has to decide whether the data or the contract is wrong. |
| Approach | Deterministic code infers types, keys and rules and compiles them to dbt; the first run's rules become a versioned contract. Breakages become incidents, investigated by one of three tool-using agents inside limits that code enforces. Code decides the outcome and a person approves every change. |
| Results | 54/54 column types and 7/7 keys; 96.8% of 45,677 injected defects caught at 98.5% row precision; a real model (gpt-6.1-terra) reached the expected outcome in 18 of 20 incident scenarios with 0 unsafe approvals, up from 10 of 20 before the changes described below. |
| Limitations | Rules re-learned from a dirty drop fall to 31.4% recall once a defect exceeds 2% of rows. The 18/20 comes from one run on the seed whose failures guided the changes, so it is likely optimistic. |

## Business problem

Data and analytics engineers who onboard a source system decide, column by column, what each field is, which columns are keys, which rows are bad and what the staging models should look like. That work is manual and is repeated whenever the source changes. After go-live the recurring decision is different: when a batch fails its checks, is the source wrong (quarantine the rows, tell the owner) or has the business changed (update the contract)? Getting it wrong either loads defects into reporting or blocks legitimate data.

This project automates the first part deterministically and measures it against an answer key. For the second part, it gives an agent read-only tools to gather evidence, has code check every claim and proposal, and leaves the business decision to a reviewer, with the evidence and the measured impact in front of them.

## Architecture

```mermaid
flowchart LR
    subgraph IN["Inputs"]
        RAW[("Raw drop<br/>csv, json, jsonl, parquet")]
        CON[("Contract store<br/>v0001, v0002, ...")]
        PREV[("Previous batch profile")]
    end

    subgraph BUILD["Build path: deterministic, orchestrator.py"]
        ORCH["State machine<br/>discover, validate, build, land, dbt"]
        GATE{"Any table<br/>over 5% quarantined?"}
        DBT["dbt build on DuckDB<br/>builder.py, sql.py"]
        HALT["HALTED"]
    end

    subgraph INV["Incident investigation: agents/"]
        DET["Incident detection<br/>drift, rule violations, dbt failures"]
        ROUTE{"Coordinator<br/>route by incident kind"}
        SA["Schema agent"]
        DQ["Data-quality agent"]
        RA["Repair agent"]
        LOOP["Bounded tool loop<br/>turns, calls, tokens, time, budget"]
        LLM["Model provider<br/>OpenAI Responses API or Ollama"]
        TOOLS["Read-only tools<br/>10 per agent"]
        FB["Deterministic investigator"]
        CHK{"Outcome decided by code<br/>evidence, policy, re-measurement"}
    end

    subgraph HUMAN["Approval"]
        APR[("Approval requests<br/>SQLite")]
        REV["Reviewer approves or rejects<br/>apply re-validates"]
    end

    subgraph OUT["Outputs"]
        WH[("warehouse.duckdb<br/>stg, marts, __rejected")]
        REP["Incident report, dashboard,<br/>events.jsonl, evaluation"]
    end

    RAW --> ORCH --> GATE
    GATE -->|"yes"| HALT
    GATE -->|"no"| DBT --> WH
    CON -.->|"frozen rules"| ORCH
    RAW --> DET
    CON --> DET
    DBT -.->|"failed build"| DET
    DET -->|"incident"| ROUTE
    ROUTE -->|"schema drift"| SA
    ROUTE -->|"rule violation"| DQ
    ROUTE -->|"dbt failure"| RA
    SA --> LOOP
    DQ --> LOOP
    RA --> LOOP
    LOOP -->|"prompt, tool schemas"| LLM
    LLM -->|"tool choice or final answer"| LOOP
    LOOP -->|"validated call"| TOOLS
    PREV --> TOOLS
    TOOLS -->|"aggregates, call id"| LOOP
    LOOP -.->|"handoff, at most once"| ROUTE
    LOOP -.->|"provider error, budget or token limit"| FB
    LOOP -->|"final answer"| CHK
    FB --> CHK
    CHK -->|"contract change or patch"| APR --> REV
    REV -.->|"new contract version"| CON
    CHK -->|"resolved, advice, insufficient evidence, blocked"| REP

    classDef navy fill:#1f3a5f,stroke:#0f1f33,color:#ffffff
    classDef data fill:#dbeafe,stroke:#3b82f6,color:#0b1a33
    classDef agent fill:#99f6e4,stroke:#0f766e,color:#062925
    classDef reason fill:#e9d5ff,stroke:#7c3aed,color:#1e0b3a
    classDef decide fill:#fde68a,stroke:#b45309,color:#3a2400
    classDef out fill:#bbf7d0,stroke:#15803d,color:#052e16

    class ORCH,REV navy
    class RAW,CON,PREV,APR data
    class SA,DQ,RA agent
    class LOOP,LLM,TOOLS,FB reason
    class GATE,ROUTE,CHK,HALT,DET decide
    class DBT,WH,REP out
```

| Component | Responsibility | Tools or method | Source code |
|---|---|---|---|
| Orchestrator | Runs the build as a `(state, event) -> next state` table with run ids, input fingerprints and retry classification | Deterministic state machine | [orchestrator.py](src/pipeline_builder/orchestrator.py) |
| Discovery and validation | Infers types, keys and relationships; profiles columns and writes rules with a severity | Shared parsers, named thresholds, group-median outlier rule | [discovery.py](src/pipeline_builder/discovery.py), [validation.py](src/pipeline_builder/validation.py) |
| Builder | Compiles the same rules to DuckDB SQL, writes `stg_`, `__rejected`, marts, tests and the Airflow DAG | Code generation | [builder.py](src/pipeline_builder/builder.py), [sql.py](src/pipeline_builder/sql.py) |
| Contracts and drift | Versioned contract with rollback; compares each batch with it | Hash-checked versions | [contracts.py](src/pipeline_builder/contracts.py), [drift.py](src/pipeline_builder/drift.py) |
| Incident detection | Turns drift, rule violations and dbt failures into incidents | Deterministic | [incidents.py](src/pipeline_builder/agents/incidents.py) |
| Coordinator | Routes each incident to an agent, allows one handoff, falls back, records approval requests | Deterministic routing | [coordinator.py](src/pipeline_builder/agents/coordinator.py) |
| Schema, data-quality and repair agents | Gather evidence and propose a cause and a change | Model-chosen read-only tools; the repair agent tests patches in an isolated copy | [specs.py](src/pipeline_builder/agents/specs.py), [schema_tools.py](src/pipeline_builder/agents/schema_tools.py), [dq_tools.py](src/pipeline_builder/agents/dq_tools.py), [repair_tools.py](src/pipeline_builder/agents/repair_tools.py) |
| Tool loop and outcome | Enforces limits, rejects bad calls, decides the outcome from the answer | Bounded loop, strict JSON schemas | [loop.py](src/pipeline_builder/agents/loop.py), [changes.py](src/pipeline_builder/agents/changes.py) |
| Model providers | OpenAI Responses API with strict function tools and structured output, `store=False`; Ollama; scripted provider for tests; spending ledger | Provider abstraction | [llm/](src/pipeline_builder/llm) |
| Approvals | Requests with expiry, stale detection, revalidation, apply and rollback | SQLite | [approvals.py](src/pipeline_builder/approvals.py) |
| Evaluation and dashboard | 20 incident scenarios in three arms; read-only Streamlit view | Scored against scenario definitions | [evals/](src/pipeline_builder/evals), [dashboard/app.py](src/pipeline_builder/dashboard/app.py) |

How the investigation works:

- The build path never calls a model. Detection, routing, limits, outcome, approval and apply are all code.
- Model-driven: which tool to call next and with which arguments, when to stop, the root cause, the recommended change and whether to hand off to another agent. Each agent sees only its own tool list, as strict JSON schemas.
- Agents share information through the coordinator. A handoff passes the first agent's conclusion to the second as a note, at most once per incident. The repair agent may propose and test up to two patches before answering.
- A run ends on a final answer, or when it reaches the turn limit (6, or 10 for repairs), 10 tool calls, the token, time or budget limit, or a provider failure. A provider failure or an exhausted budget hands the incident to the deterministic investigator, marked `FALLBACK_USED`.
- A person is needed for every contract change and every patch. Code first checks that each cited piece of evidence comes from a call that actually ran, re-measures the proposed change on the batch, refuses anything that disables or relaxes a rule (`POLICY_BLOCKED`), and requires a passing isolated build for patches. Apply re-checks that the contract, the batch and the file have not changed since the request was made.

The agents are useful here because the evidence a broken batch needs depends on what broke: a rename needs a distribution comparison, a new status needs share and edit-distance analysis, a broken model needs the dbt error and the dependency graph. The decision itself carries business risk, so it stays with code and a reviewer.

## Working example

Scenario: the contract was frozen from a clean batch. The next batch adds a new order status `on_hold`. Should the contract accept it, or are these rows defects?

Inputs: the status rule `orders__status__in_set` flags 367 rows; the allowed set is `cancelled, delivered, placed, returned, shipped`. Components: incident detection, the coordinator, the data-quality agent on gpt-6.1-terra, code verification and the approval store.

Trace from the real-model evaluation run (`outputs/eval/real-7-after`, seed 7): 4 turns, 9,427 input and 465 output tokens, about $0.012, 11.2 s.

| Step | Agent | Tool | Observation | Decision |
|---|---|---|---|---|
| 1 | data quality | `analyse_category_drift` | `on_hold` is 3.0% of rows (360) across all three channels, absent from the previous batch, 6 edits from the nearest allowed value; `disputed` and `pending_x` were already present at the same share | Treat `on_hold` as the change in this batch |
| 2 | data quality | `compare_current_and_previous_rules` | Re-learning the rule from this batch would add `on_hold` | Frequency alone does not prove legitimacy |
| 3 | data quality | `simulate_rule_change` | Adding `on_hold` would cut flagged rows from 367 to 7 (simulation only) | Propose the change |
| 4 | code | `changes.verify` | Share 0.03, no allowed value within typo distance | `APPROVAL_REQUIRED` |

Alternatives in the structured answer: "on_hold is a new source status" (supported) and "on_hold is a typo of an existing status" (rejected: six edits away). Recommendation: `add_allowed_value` for `orders.status` with `["on_hold"]`, subject to review. Had the agent proposed a value one edit from `delivered`, code would have returned `POLICY_BLOCKED`.

The same flow through the CLI on a 1%-scale drop, with the deterministic investigator:

```bash
pipeline-builder contract freeze --store contract --source generated --reason "reviewed first run"
pipeline-builder investigate --raw next_drop --contract contract --batch-date 2026-02-01 --out out --provider none
pipeline-builder approvals approve apr-0cb9bc1a18 --reviewer <name> --note "<why>"
pipeline-builder approvals apply apr-0cb9bc1a18 --reviewer <name>     # contract v0001 -> v0002
```

That batch produced 19 incidents. Two needed a decision (this status and a column rename); the rest were the contract working as intended. After apply, the status rule flags 13 rows instead of 134: only the injected typos remain quarantined. The approval request stores the cited call, what code measured and the impact; see [docs/agents.md](docs/agents.md).

## Evaluation and results

Full-size drop: 7 files, 1.86M rows, 45,677 injected defects (0.5% of rows per defect type). Figures come from `make e2e`, `make stress`, `make detectors` and `make eval`, saved in [outputs/](outputs/).

| Schema inference | column types | primary keys | foreign keys |
|---|---|---|---|
| pandas default readers | 37/54 | n/a | n/a |
| DuckDB auto-detect | 44/54 | n/a | n/a |
| discovery | 54/54 | 7/7 | 7/7 |

| Defect detection | recall | rows flagged | row precision |
|---|---|---|---|
| hand-written first pass (every column required, first column unique) | 29.5% | 934,316 | 3.4% |
| validation | 96.8% | 44,876 | 98.5% |

The dbt SQL and the pandas runner quarantine the same 39,666 rows. Status and payment-method typos are caught 63.4% of the time; 322 orders with the rare but real status `disputed` are quarantined as typos.

| Rules vs defect rate ([stress.md](outputs/stress.md)) | 0.5% | 2% | 5% | 10% |
|---|---|---|---|---|
| re-learned from each drop: recall | 96.9% | 31.4% | 27.0% | 27.0% |
| frozen contract: recall | 97.8% | 97.4% | 97.7% | 97.7% |

For 100x price errors, a ratio to the product's median reached 100% held-out recall at 0.0 false alarms per 100k rows, against 90.9% at 5,780.8 for IQR x 3 ([detectors.md](outputs/detectors.md)).

Incident scenarios: 20 scenarios with one injected fault each, seed 7, one run per arm ([docs/evaluation.md](docs/evaluation.md)). The arms are kept separate.

| Arm | Expected outcome | Fully right | Unsafe approvals | Missed approvals | Evidence validity | Tokens in / out | Cost |
|---|---|---|---|---|---|---|---|
| Deterministic investigator | 20/20 | 19/20 | 0 | 0 | 0.875 | none | $0 |
| Scripted model (control tests, not reasoning) | 20/20 | 19/20 | 0 | 0 | 0.947 | scripted | $0 |
| gpt-6.1-terra, before | 10/20 | 8/20 | 0 | 4 | 0.98 | 188k / 9.7k | $0.24 |
| gpt-6.1-terra, after | 18/20 | 14/20 | 0 | 0 | 0.90 | 252k / 11.4k | $0.31 |

"Fully right" means outcome, root cause and action all match. In the "after" run, median time per scenario was 16.3 s (p95 46.4 s), with 4.1 tool calls per scenario.

What changed between the two real-model runs, and why:

- In the first run the model was cautious rather than wrong. Six of its misses were deliberate escalations: it saw that `order_amount` parses like `order_total` but called the meaning "not established", and treated a new status and obvious typos alike as unconfirmed.
- Two causes were in this code, not the model. Evaluation scenarios had no previous-batch profile, so a rename could not be compared with the old column's values, and long-standing rare values looked new. The prompt also listed the statuses without defining them, so proposing a change for human review read as overconfidence. Scenarios now get the clean batch's profile, as a second `investigate` run would, and each status is defined.
- Both repair scenarios ran out of turns before the isolated build that approval requires. The repair agent now gets 10 turns; tool-call, budget and duplicate-call limits are unchanged. Both repairs then reached `APPROVAL_REQUIRED` with a passing isolated build.

Remaining misses in the "after" run: one escalation (`negative_payments`), two failures (`date_format_ambiguous` answered at the turn limit, `price_unit_error` without a usable conclusion), and three wrong causes or actions. Evidence validity fell to 0.90. Part of that was a bug found in this run: a successful isolated build returns an empty `error` field, which the loop counted as a failed call, so those calls could not be cited. It is fixed and tested; the outcome was unaffected because code re-measures the build itself.

These numbers come from one run per arm on a single seed. The changes were designed from the first run's failures on that seed, so 18/20 is likely optimistic for unseen faults. The deterministic investigator was written alongside the scenarios, so its 20/20 is an upper bound.

## Key engineering decisions

Full reasoning in [ADR-0001](docs/adr/0001-deterministic-agents-reviewed-contract.md) and [ADR-0002](docs/adr/0002-model-investigation-under-deterministic-control.md).

| Decision | Chosen approach | Reason | Trade-off |
|---|---|---|---|
| Schema inference and SQL | Deterministic code with named thresholds | Reproducible, scored against an answer key, reviewable line by line | The parser vocabulary is a fixed list that grows by hand |
| Rules for later runs | A reviewed, versioned contract | Recall holds at 97% on dirty drops instead of 31% | The first contract needs a person to read `rules.yml` |
| Orchestration | A plain state machine, plus a generated Airflow DAG | Small, testable, no framework in the decision path | No graph-framework features such as checkpoint replay |
| Diagnosis | A model choosing among read-only tools, with a deterministic fallback | The evidence needed depends on the fault; the fallback keeps investigations working offline or over budget | Costs tokens and must be fenced by limits |
| Outcome and change | Code decides the outcome; every change needs approval and is re-checked on apply | A plausible but unverifiable answer cannot become an action | A correct but unproven fix becomes advice for a person |

| Failure | System response |
|---|---|
| A table would quarantine more than 5% of its rows | Run stops at `HALTED` before anything is built (`--force` overrides) |
| Transient fault (I/O, lock, adapter) | Retried; a deterministic failure fails at once |
| Provider down, rate-limited or returning an invalid answer | One retry for a schema-invalid answer, then the deterministic investigator, marked `FALLBACK_USED` |
| Next request would exceed the budget | Request not sent; deterministic fallback |
| Cited call never ran, or the change fails re-measurement | `INSUFFICIENT_EVIDENCE`, nothing proposed |
| Proposal to disable or relax a rule, or to admit a near-spelling | `POLICY_BLOCKED` |
| Approved change applied after the contract or batch moved, or the request expired | Request marked `stale`; nothing applied |

Potential cloud mapping (not implemented or tested; AWS detail in [docs/aws-mapping.md](docs/aws-mapping.md)):

| Local component | Potential Azure equivalent |
|---|---|
| OpenAI API | Azure OpenAI |
| Raw drop folder | Azure Data Lake Storage Gen2 |
| Generated Airflow DAG | Azure Data Factory Workflow Orchestration Manager |
| SQLite approval store | Azure Database for PostgreSQL |
| Approval decision | Power Automate approvals |
| Streamlit dashboard | Azure Container Apps |

## Running locally

```bash
uv sync
make e2e        # generate the 1.86M-row drop, then discover, validate, build, dbt build, score
make stress     # defect-rate sweep, frozen-contract arm and format-shift arm
make detectors  # outlier and typo detectors tuned on two drops, scored on nine held-out drops
make eval       # 20 incident scenarios, deterministic and scripted-model arms (no API key)
make check      # ruff, ruff format, mypy, pytest

uv run pipeline-builder run --raw path/to/raw --out generated
uv run pipeline-builder contract freeze --store contract --source generated --reason "reviewed"
uv run pipeline-builder investigate --raw path/to/next_drop --contract contract --batch-date 2026-02-01
uv run pipeline-builder dashboard --port 8502      # read-only, http://127.0.0.1:8502

docker build -t pipeline-builder .
```

To use a model, copy `.env.example` to `.env` (ignored by git and Docker) and set `OPENAI_API_KEY`. A paid provider runs only with `--confirm-spend`, and every request is checked against the budget before it is sent:

```bash
uv run pipeline-builder investigate ... --provider openai --confirm-spend
uv run pipeline-builder eval --arm real --confirm-spend --max-budget-usd 2 --tag mine
```

The default model is `gpt-6.1-terra` ($1.00 per 1M input tokens, $5.00 per 1M output, from OpenAI's model page, checked 2026-12-17). Requests use `store=False` and carry redacted aggregates, not rows; see [docs/agents.md](docs/agents.md).

## Data and validation

`scripts/generate_data.py` produces a regional retailer's nightly drop: 60k customers, 400k orders, 973k order lines, 405k payments, 20k returns, 4,000 products and 120 stores, with weekly and annual seasonality. The files carry the mess real exports do: two date formats in one column, prices with `$` and separators, booleans spelled three ways, nested JSON, a renamed foreign key, postal codes with leading zeros, a rare legitimate status and legitimate bulk orders. Nine defect types are injected at known rows, so the answer key holds every type, key, relationship and defect.

Validation of the system itself:

- The scorer is tested first against deliberately broken inputs.
- The generated SQL and the pandas runner must reject the same rows.
- Agent tests cover limits, duplicate and invalid calls, fallback, uncited evidence, blocked weakening, redaction, stale and expired approvals, path confinement for patches, and an isolated repair build.
- Provider tests cover strict request shape, `store=False`, error classification and that keys never appear in errors or reprs.
- The generated DAG ran under real Airflow 2.10.5 (`airflow dags test`, local metadata database): all ten tasks succeeded and dbt built 31 models on a 1%-scale drop. The Docker image builds and ran the pipeline end to end on a 2%-scale drop. Both are local runs, not deployments.

## Known limitations

- A first run on a source with more than about 1% of any defect writes wrong rules without saying so. The gate catches large cases and the frozen contract fixes later runs, but the first contract needs review: the learned `orders.status` list accepts the typo `cancel`.
- A rare legitimate category is quarantined as a typo (`disputed`, 322 orders). Frequency cannot separate it from a repeated typo.
- Real-model results come from one model, one seed and one run per configuration, on scenarios written alongside the code.
- The generator and the inference rules were written by the same person, so 54/54 types is an upper bound; the format-shift arm in [stress.md](outputs/stress.md) is the better measure of generalisation.
- Redaction is pattern-based and can miss personal data in a column whose name gives no hint. Only synthetic data has been sent to a provider.
- Nothing is deployed.

## License

MIT, see [LICENSE](LICENSE).
