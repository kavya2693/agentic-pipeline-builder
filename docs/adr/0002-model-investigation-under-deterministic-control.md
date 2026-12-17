# ADR-0002: A model investigates incidents; code detects, limits, verifies and decides

## Status
Accepted

## Context
ADR-0001 keeps discovery, validation and building deterministic, and makes the reviewed
contract the source of truth for later runs. That leaves a gap after the contract is
frozen: when a new batch breaks it, someone has to work out why. A renamed column, a new
date encoding, a legitimate new category and a burst of typos all show up the same way,
as rows failing a rule, and the right response differs (update the contract, keep
quarantining, ask the source owner). That diagnosis takes judgment and looking around the
data, which is the part a model can help with. Everything else (whether something is an
incident, what is allowed to change, whether a change is safe) must stay checkable.

## Decision
- **Code detects incidents.** Drift findings, format warnings, rule violations above a
  floor, rows referencing quarantined parents and failed dbt builds become incidents with
  stable ids. A model never decides whether something is wrong.
- **Three agents, ten read-only tools each, chosen by the model.** Schema, data quality
  and pipeline repair. Tools return aggregates and redacted samples; arguments are
  validated against strict schemas and table and column names are checked against the
  batch. The model picks the next tool from what it has seen; there is no fixed sequence.
- **Code owns the loop.** Iterations, tool calls, repair attempts, tokens, wall time and
  estimated spend are capped; repeated calls are refused; on the last turn tools are
  withdrawn so the model must answer. A provider failure or an exhausted budget hands the
  incident to the deterministic investigator, and the result says so (`FALLBACK_USED`).
- **Code decides the outcome, not the model's status field.** Evidence must cite a tool
  call that ran and succeeded. A contract change is re-measured on the batch by code
  (parse rate, ambiguity between date formats, category share, edit distance to allowed
  values). Changes that would weaken validation (`disable_rule`, `relax_threshold`,
  `lower_severity`, `remove_test`, admitting a near-spelling of an allowed value) are
  `POLICY_BLOCKED`. Every material change that passes is `APPROVAL_REQUIRED`.
- **A person approves; applying re-checks everything.** Requests live in SQLite with the
  evidence, the before and after, the impact and the contract version. Applying refuses
  an expired request, a contract that has moved on, a batch whose bytes changed, or a
  model file edited since the patch was validated, and re-runs verification. Contract
  changes become a new contract version; patches keep the original text. Both roll back.
- **Repairs are structured, not free-form SQL.** Four operations on generated models,
  compiled and built in a copy of the project and warehouse before anyone is asked.
- **No LangGraph or agent framework.** The run is already a state machine and each
  investigation is a bounded loop of under a hundred lines; a framework would add a
  dependency without adding a control this needs.

## Consequences
- The model is optional. With `LLM_PROVIDER=none` the deterministic investigator answers
  every incident through the same outcome checks, which is also the evaluation baseline.
- A model that is wrong costs a reviewer's time, not a bad contract: the worst it can
  do is propose a change that fails verification, or one a reviewer rejects.
- The guards are only as good as the verifications written for each change type. A
  change type without one cannot be proposed (the action enum does not offer it).
- Redaction is pattern-based. It removes emails, phone numbers, long digit runs, key-like
  strings and instruction-like text, and reduces columns with personal-data names to
  character shapes. It will miss personal data in a column whose name gives no hint.
