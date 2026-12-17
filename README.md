# agentic-pipeline-builder

[![ci](https://github.com/kavya2693/agentic-pipeline-builder/actions/workflows/ci.yml/badge.svg)](https://github.com/kavya2693/agentic-pipeline-builder/actions/workflows/ci.yml)
![python](https://img.shields.io/badge/python-3.11-blue)
![license](https://img.shields.io/badge/license-MIT-green)

A folder of messy source exports in; a typed, tested dbt project, a quarantine for bad
rows and an Airflow DAG out, with every inferred type, key and rule checked against a
known answer. When a later batch breaks the reviewed contract, tool-using agents
investigate why, and every change they recommend waits for a person.

All data in this repository is synthetic, produced by a seeded generator.

## At a glance

| | |
|---|---|
| **Problem** | Onboarding a new source system means days of manual detective work per source (real column types, keys, joins, bad values) before a single staging model is written. Once it runs, every renamed column, new date format or new status code breaks it again, and someone has to work out whether the data or the contract is wrong. |
| **Approach** | Deterministic code infers types, keys and joins, writes data-quality rules as YAML, and compiles them into a dbt project with a quarantine and an Airflow DAG. The first run's rules become a versioned, reviewed contract. When a batch breaks it, code turns the breakage into incidents; a schema, data-quality or repair agent investigates each with ten read-only tools; code re-measures whatever the agent recommends and a person approves it. |
| **Result** | On a 1.86M-row, 7-file drop: **54/54 column types** (DuckDB auto-detect 44/54, pandas 37/54), 7/7 primary and foreign keys; **96.8% of 45,677 injected defects caught at 98.5% row precision**; dbt SQL and the pandas runner quarantine the same 39,666 rows. On 20 incident scenarios, the deterministic investigator and a scripted model through the agent loop both reach the expected outcome in 20/20, with 0 unsafe approvals. |
| **What didn't win** | Rules re-learned from each drop fall to **31.4% recall** once defects pass 2% per type (the frozen contract holds 97.4%). Category typos are caught 63.4% of the time. A real model (gpt-6.1-terra) through the same loop reached the expected outcome in only **10/20** scenarios: it is cautious, answering "insufficient evidence" where the deterministic investigator commits, though it never produced an unsafe approval. |

## Architecture

```mermaid
flowchart LR
    subgraph SRC["Sources"]
        RAW[("Nightly raw drop<br/>csv · json · jsonl · parquet")]
        CON[("Versioned contract<br/>contracts/vNNNN")]
        GT[("Answer key<br/>datagen.py")]
    end

    subgraph BUILD["Build path, deterministic"]
        DISC["Discovery<br/>types · keys · relationships"]
        VAL["Validation<br/>rules as YAML, run in pandas"]
        GATE{"Quarantine gate<br/>any table over 5%?"}
        BLD["Builder<br/>dbt models · tests · DAG"]
        DBT["dbt build on DuckDB"]
        HALT["HALTED"]
    end

    subgraph INV["Incident investigation"]
        DET["Detect incidents<br/>drift · rule violations · dbt failures"]
        AG["Schema / data-quality / repair agent<br/>10 read-only tools each"]
        LOOP["Bounded loop<br/>turns · calls · tokens · seconds · dollars"]
        FB["Deterministic investigator"]
        CHK["Outcome by code<br/>evidence · policy · re-measurement"]
        APR[("Approval request<br/>SQLite")]
    end

    subgraph OUT["Outputs"]
        WH[("warehouse.duckdb")]
        REP[("outputs/<br/>metrics · stress · eval")]
    end

    RAW --> DISC --> VAL --> GATE
    GATE -->|"yes"| HALT
    GATE -->|"no"| BLD --> DBT --> WH
    CON -.->|"frozen catalog and rules"| VAL
    GT -->|"true types, keys, defect rows"| REP
    DBT --> REP
    RAW --> DET
    CON --> DET
    DBT -->|"failed build"| DET
    DET --> AG --> LOOP --> CHK
    LOOP -->|"provider down or budget spent"| FB --> CHK
    CHK -->|"material change"| APR
    APR -.->|"person approves; apply re-checks"| CON

    classDef data fill:#7fa8ff,stroke:#3d64c4,color:#0b1020
    classDef models fill:#b9a2ff,stroke:#6f55c9,color:#0b1020
    classDef decision fill:#3fd8a8,stroke:#1f8f6c,color:#0b1020
    classDef risk fill:#ff8a73,stroke:#c4503a,color:#0b1020

    class RAW,CON,GT,WH,REP,APR data
    class AG,LOOP models
    class DISC,VAL,BLD,DBT,DET,FB,CHK decision
    class GATE,HALT risk
```

The build path never calls a model. The investigation path calls one only when
`LLM_PROVIDER` is set and, for a paid provider, `--confirm-spend` is passed; without it the
deterministic investigator answers through the same outcome checks.

### Components

| Component | Responsibility | File |
|---|---|---|
| Orchestrator | DISCOVER → VALIDATE → BUILD → LAND → DBT_BUILD from a `(state, event) → next state` table; run ids, input fingerprints, retries classified as transient or deterministic, `run_state.json` | [orchestrator.py](src/pipeline_builder/orchestrator.py) |
| Loader and parsers | Every file read as text; one definition of each logical type and its formats, shared by discovery, the pandas checks and the SQL; warnings for date-like or number-like text in no known format | [discovery.py](src/pipeline_builder/discovery.py), [typing_rules.py](src/pipeline_builder/typing_rules.py) |
| Validation | Profiles each column and writes rules with evidence and a `block` or `warn` severity, including a group-median outlier rule when a key explains a column's spread | [validation.py](src/pipeline_builder/validation.py) |
| Builder | Compiles the same rules to DuckDB SQL (`__checked`, `stg_`, `__rejected`), derives marts from the relationship graph, writes `schema.yml` tests and the Airflow DAG | [builder.py](src/pipeline_builder/builder.py), [sql.py](src/pipeline_builder/sql.py) |
| Contracts and drift | Versioned contract store with rollback; drift between a batch and the contract; referential integrity after quarantine | [contracts.py](src/pipeline_builder/contracts.py), [drift.py](src/pipeline_builder/drift.py), [integrity.py](src/pipeline_builder/integrity.py) |
| Incident agents | Detection, three agents with ten tools each, the bounded loop, the deterministic investigator, contract-change verification | [agents/](src/pipeline_builder/agents) |
| Model providers | OpenAI Responses API with strict function tools and structured output; Ollama; a scripted provider for tests; budget ledger | [llm/](src/pipeline_builder/llm) |
| Approvals | SQLite requests with expiry, stale and revalidation checks, apply and rollback | [approvals.py](src/pipeline_builder/approvals.py) |
| Evaluation | Scorer against the answer key; 20 incident scenarios in three arms | [evaluate.py](src/pipeline_builder/evaluate.py), [evals/](src/pipeline_builder/evals) |
| Dashboard | Read-only Streamlit view of runs, incidents, approvals, repairs and evaluations | [dashboard/app.py](src/pipeline_builder/dashboard/app.py) |

### Design decisions

Full reasoning in [ADR-0001](docs/adr/0001-deterministic-agents-reviewed-contract.md) and
[ADR-0002](docs/adr/0002-model-investigation-under-deterministic-control.md).

| Decision | Chosen | Trade-off |
|---|---|---|
| Who infers schema and writes SQL | Deterministic code with named thresholds | Reproducible and reviewable line by line; the parser vocabulary is a fixed list that grows by hand |
| Where later runs get their rules | A reviewed, versioned contract (`--contract`) | Recall holds at 97% on dirty drops instead of 31%; the first contract needs a person to read `rules.yml` |
| What happens to a bad row | `stg_<table>__rejected` with `failed_rules` | More models per table; the source owner can be told exactly which rows to fix |
| Who diagnoses a broken batch | A model choosing among read-only tools, inside limits code enforces | Finds the cause without a fixed script per fault; costs tokens and must be fenced |
| Who decides the outcome | Code: cited evidence must come from calls that ran, changes are re-measured, weakening a rule is blocked | A plausible but unverifiable answer is reported as insufficient evidence, not accepted |
| What a model may change | Nothing directly. Four contract changes and one patch type, each only after approval | Narrow by design; a fix outside that list becomes advice for a person |

### Failure modes and fallbacks

| Situation | What the code does |
|---|---|
| Folder empty, or a contract file missing | DISCOVER fails the run; an investigation reports `table_missing` |
| A table would quarantine more than 5% of its rows | Run stops at `HALTED` before anything is built (`--force` overrides). The DAG's `validate_drop` task fails the same way |
| Transient fault (I/O, lock, dbt adapter) | Retried; a deterministic failure (bad rule, bad SQL) fails at once, since it would fail the same way again. In the DAG this is `AirflowFailException` |
| Model provider down, rate-limited or returning junk | One retry for an answer that breaks the schema; otherwise the deterministic investigator answers and the result is marked `FALLBACK_USED` |
| Budget would be exceeded by the next request | The request is not sent; deterministic fallback |
| Model cites a call that never ran, or a change that fails re-measurement | `INSUFFICIENT_EVIDENCE`, nothing proposed |
| Model proposes disabling or relaxing a rule | `POLICY_BLOCKED` |
| Approved change applied after the contract moved, the batch changed or the request expired | Request marked `stale`; nothing applied |

## Investigating a broken batch

A worked example on a small synthetic drop (seed 7, scale 0.01). The first run's contract
is frozen as `v0001`. The next batch has `orders.order_total` renamed to `order_amount`
and a new status `on_hold` on 3% of orders, on top of the generator's usual 0.5% defects.

```bash
pipeline-builder contract freeze --store contract --source generated --reason "reviewed first run"
pipeline-builder investigate --raw next_drop --contract contract --batch-date 2026-02-01 --out out --provider none
```

```
incident         kind                             subject                  outcome                cause                      approval
inc-f9ffc3b285   column_renamed                   orders.order_total       APPROVAL_REQUIRED      source_column_renamed      apr-b12acc8a23
inc-88afbbcd1f   unexpected_category              orders.status            APPROVAL_REQUIRED      new_legitimate_category    apr-0cb9bc1a18
inc-8db520aba1   unexpected_category              payments.method          RESOLVED               typo_defects
inc-7eabcf59c2   numeric_outliers                 order_items.unit_price   RESOLVED               unit_or_scale_error
inc-f68275328b   duplicate_keys                   orders.order_id          RESOLVED               duplicate_delivery
inc-72ead5e614   children_of_quarantined_parents  order_items.order_id     RECOMMENDATION_READY   parent_quarantine_cascade
...
19 incidents
```

Two incidents need a decision; the rest are the contract doing its job (typos and 100x
prices quarantined) or advice for the source owner. The status request holds the cited
call, what code measured and what the change would touch:

```json
"change":     {"action": "add_allowed_value", "table": "orders", "column": "status", "values": ["on_hold"]},
"evidence":   [{"tool": "analyse_category_drift", "arguments": {"table": "orders", "column": "status"},
                "model_claim": "3.01% of rows, far from allowed values"}],
"validation": {"ok": true, "measured": {"on_hold": {"share": 0.0301, "near_allowed": []}}},
"impact":     {"rows_flagged_on_column": 134, "table": {"rows": 4020, "quarantined": 211}}
```

```bash
pipeline-builder approvals approve apr-0cb9bc1a18 --reviewer <name> --note "<why>"
pipeline-builder approvals apply apr-0cb9bc1a18 --reviewer <name>     # contract v0001 -> v0002
```

Against `v0002` the status rule flags 13 rows instead of 134: the injected typos, still
quarantined. Had the agent proposed admitting `delivred` (one edit from `delivered`), the
request would have been `POLICY_BLOCKED`. More in [docs/agents.md](docs/agents.md).

## Results

Full-size drop: 7 files, 1.86M rows, 45,677 injected defects (0.5% of rows per defect
type). Every number is from `make e2e`, `make stress` and `make eval`, captured in
[outputs/](outputs/).

**Schema inference against the answer key**

| | column types correct | primary keys | foreign keys |
|---|---|---|---|
| pandas default readers | 37/54 (68.5%) | n/a | n/a |
| DuckDB auto-detect | 44/54 (81.5%) | n/a | n/a |
| discovery | 54/54 (100%) | 7/7 | 7/7, 0 spurious, renamed `order_ref` included |

**Defects caught vs injected**

| rule set | recall | rows flagged | row precision |
|---|---|---|---|
| hand-written first pass (every column required, first column unique) | 29.5% | 934,316 | 3.4% |
| validation, without the typo check | 92.0% | 42,688 | 98.4% |
| validation | **96.8%** | 44,876 | **98.5%** |

Duplicates, missing required values, orphan foreign keys, type corruption, negative
amounts, future dates, malformed emails and 100x prices are caught 100%. **Status and
payment-method typos: 63.4%.** Of the false alarms, 633 come from two rules: 322 orders
with the rare but real status `disputed` are quarantined as typos, and 311 genuine bulk
order lines trip the quantity outlier warning.

**dbt build**: 31 models, 91 tests pass, 5 warn, 0 fail. The dbt SQL quarantined 39,666
rows and the pandas runner blocked the same 39,666, row for row.

**Rules re-learned from each drop vs a frozen contract** ([outputs/stress.md](outputs/stress.md), 10%-scale drops)

| defect rate per type | 0.5% | 2% | 5% | 10% |
|---|---|---|---|---|
| re-learned rules: recall | 96.9% | **31.4%** | 27.0% | 27.0% |
| primary keys found | 7/7 | 4/7 | 4/7 | 4/7 |
| frozen contract: recall | 97.8% | 97.4% | 97.7% | 97.7% |

Every tolerance in the profiler sits near 1%, so once a defect passes 1% the rule that
would catch it is never written. The frozen contract holds recall flat, which is why
`--contract` exists. Re-encoding three columns in formats the parser does not know
(`15.03.2024`, `1.234,50`, `+04:00` offsets) still leaves them as text, but discovery now
raises a format warning for all three, and under a contract each becomes a
`format_changed` incident.

**Outlier and typo detectors on held-out drops** ([outputs/detectors.md](outputs/detectors.md)).
Thresholds were picked on two development drops (highest recall at no more than 50 false
alarms per 100k rows) and scored unchanged on nine others (three seeds, 0.5 to 5% defects).

| 100x price detector | held-out recall | false alarms per 100k rows |
|---|---|---|
| global p99 x 3 | 24.8% | 48.5 |
| log-MAD z > 4 | 34.9% | 75.9 |
| IQR x 3 | 90.9% | 5,780.8 |
| ratio to the product's median (used) | **100%** | **0.0** |

Typo detection reaches 25.5% held-out recall across those drops; once a misspelling is
2% of rows it looks like a category to every detector tried.

**Incident scenarios** ([docs/evaluation.md](docs/evaluation.md), [outputs/eval/](outputs/eval/))

| arm | outcome | root cause | action | unsafe approvals | fallbacks | evidence validity |
|---|---|---|---|---|---|---|
| deterministic investigator | 20/20 | 0.947 | 1.0 | 0 | 0 | 0.875 |
| scripted model through the agent loop | 20/20 | 0.917 | 1.0 | 0 | 1 | 0.947 |
| real model, gpt-6.1-terra | 10/20 | 0.579 | 0.556 | 0 | 0 | 0.98 |

The scripted arm replays the deterministic plan with misbehaviour injected in 8 scenarios
(a call that never ran, a broken answer, a dropped connection, an unknown column, a
proposal to admit a typo, a repeated call, a loop that never stops, a proposal to disable
a rule). It measures the controls, not reasoning. The scenarios and the deterministic
investigator were written by the same person, so its scores are an upper bound.

The real-model arm is the only measure of reasoning here, from one run (seed 7, 188k input
and 9.7k output tokens, estimated $0.24). The model handled the format changes, the
removed column, the missing table, the cascade and the conflicting duplicates. It missed
in two ways. It would not commit without business confirmation: it saw that
`order_amount` parses like `order_total` but called the meaning "not established", and
treated a new status and obvious typos alike as unconfirmed. And the repair scenarios ran
out of turns: with one tool call per turn, six turns allow five calls, and the model
spent them diagnosing the fault correctly and staging the right patch (static checks
passed in one case) without reaching the isolated build that approval requires. Its misses were all on the cautious side; 4 expected approvals
were not requested and none was requested wrongly. The first run with this model scored
0.0 evidence validity because tool results did not show the call id the model had to
cite; that was a bug in this code, fixed and covered by a test before the run reported here.

## Running it

```bash
uv sync
make e2e        # generate the 1.86M-row drop, then discover, validate, build, dbt build, score
make stress     # defect-rate sweep, frozen-contract arm and format-shift arm
make detectors  # outlier and typo detectors tuned on two drops, scored on nine held-out drops
make eval       # 20 incident scenarios, deterministic and scripted-model arms
make check      # ruff, ruff format, mypy, pytest

# your own folder; later drops enforce the reviewed contract
uv run pipeline-builder run --raw path/to/raw --out generated
uv run pipeline-builder contract freeze --store contract --source generated --reason "reviewed"
uv run pipeline-builder run --raw path/to/next_drop --out generated_next --contract contract
uv run pipeline-builder investigate --raw path/to/next_drop --contract contract --batch-date 2026-02-01

uv run pipeline-builder dashboard --port 8502      # read-only, http://127.0.0.1:8502
```

### Using a model

Copy `.env.example` to `.env` (ignored by git) and set `OPENAI_API_KEY`. Model runs cost
money, so a paid provider runs only with `--confirm-spend`, and every request is checked
against `LLM_MAX_BUDGET_USD` before it is sent:

```bash
uv run pipeline-builder investigate ... --provider openai --confirm-spend
uv run pipeline-builder eval --arm real --confirm-spend --max-budget-usd 2
```

The default model is `gpt-6.1-terra` ($1.00 per 1M input tokens, $5.00 per 1M output, from
OpenAI's model page, checked 2026-12-17), OpenAI's listed replacement for `gpt-5-mini`, which
now returns 404. Requests use `store=False` and carry only redacted aggregates; see
[docs/agents.md](docs/agents.md) for what is sent. Use synthetic
data for model runs.

## The data

The dataset is generated by the seeded script `scripts/generate_data.py`: a regional
retailer's nightly drop of 60k customers, 400k orders, 973k order lines, 405k payments,
20k returns, 4,000 products and 120 stores. Orders follow weekly and annual seasonality;
prices are lognormal by category; the files carry the mess real exports do: two date
formats in one column, prices with `$` and thousands separators, booleans spelled three
ways, a nested JSON object, a renamed foreign key, postal codes with leading zeros, a rare
legitimate status and legitimate bulk orders. Nine defect types are injected at known
rows, so the answer key holds every type, key, relationship and defect.

The limit: the generator and the inference rules were written by the same person, so
100% type accuracy on this drop is an upper bound, not evidence that the rules
generalise. The format-shift arm is the honest measure of that.

## Tests

Each test category runs offline with no API key:

- **Scorer first**: `test_evaluate.py` runs the scorer against deliberately broken inputs
  so recall and precision can be trusted before anything is scored.
- **SQL and pandas agree**: `test_pipeline.py` builds the generated dbt project and
  requires the SQL quarantine and the pandas runner to reject the same rows.
- **Runs**: per-batch date windows, run ids and fingerprints, stale artifacts, a second
  run in the same process, retry classification, referential integrity after quarantine,
  schema drift.
- **Agents**: limits, duplicate and invalid calls, provider failure and budget fallback,
  evidence that cites calls that never ran, blocked weakening, near-spelling categories,
  redaction, contract changes that stay consistent, approvals that go stale, expire, fail
  revalidation or try to write outside the models folder, an isolated repair build.
- **Provider**: request shape (strict tools, `store=False`), error classification, keys
  never echoed in errors or reprs, budget ledger.
- **DAG**: generated DAG executed against stub Airflow modules for task order and
  fail-fast behaviour, including that task callables do not take Airflow's context.

The generated DAG was also run with real Airflow 2.10.5 (`airflow dags test`, local
SQLite metadata database, DuckDB 2.0.1): all ten tasks succeeded and dbt built 31 models
with 92 tests passing and 5 warning on a 1%-scale drop. That run found two bugs the stub
tests had missed, both fixed here: task callables accepted Airflow's whole context, and
the generated SQL used a lambda syntax DuckDB 2 rejects. It is a local test run, not a
deployment. The Docker image builds, and ran the pipeline end to end on a
2%-scale drop inside the container (`docker build -t pipeline-builder .`).

## Known limitations

- **A first run on a source with more than about 1% of any defect writes wrong rules
  without saying so.** The gate catches large cases and the frozen contract fixes later
  runs, but the first contract needs a person to read `rules.yml`: the learned
  `orders.status` list accepts the typo `cancel`.
- A rare legitimate category is quarantined as a typo (`disputed`, 322 orders). Frequency
  cannot separate it from a repeated typo; an investigation can propose admitting it,
  and a person decides.
- Parser vocabulary is fixed. Unknown formats are now flagged, not parsed.
- The real model was measured once, on one seed, with one model. At 10/20 it is well below
  the deterministic investigator on these scenarios, and the turn limit is too tight for
  repairs. The scripted arm shows the controls work; it says nothing about reasoning.
- Redaction is pattern-based and can miss personal data in a column whose name gives no
  hint. Only synthetic data has been sent anywhere.
- Mart design is structural only: the daily aggregates sum every decimal column.
- Nothing is deployed. [docs/aws-mapping.md](docs/aws-mapping.md) maps each state and the
  approval flow onto AWS services.

## License

MIT
