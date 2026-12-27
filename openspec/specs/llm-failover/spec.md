# llm-failover Specification

## Purpose

Keep `/ask` and the aggregate endpoints useful when an LLM provider fails: hand over to a backup, keep search responsive, report provider health, and keep output in Traditional Chinese.

## Requirements

### Requirement: A backup LLM provider takes over when the primary fails

When `WENJI_LLM_FALLBACK_BASE_URL`, `WENJI_LLM_FALLBACK_API_KEY` and `WENJI_LLM_FALLBACK_MODEL` are all set alongside a configured primary, the web app SHALL retry a failed LLM call on the backup before giving up. Each provider SHALL be tried at most once per LLM call. With no backup configured, behaviour SHALL match a single-provider deployment. A partially configured backup SHALL be ignored with a warning that names the missing variables and contains no variable values.

#### Scenario: retired model

- **WHEN** the primary returns HTTP 404 and the backup is healthy
- **THEN** the response carries the backup's answer

#### Scenario: both providers fail

- **WHEN** every configured provider fails
- **THEN** the ask response still returns its citations with `answer` null, and the failure is not cached

#### Scenario: only the backup is configured

- **WHEN** the fallback variables are set and the primary variables are not
- **THEN** the LLM is treated as unconfigured

---
### Requirement: Failing providers cool down without blocking service

A provider SHALL cool down after a failure for 600 seconds (HTTP 401, 403, 404, 410), the `retry-after` value clamped to 30–3600 seconds or 60 seconds when absent or unparseable (HTTP 429), or 30 seconds (HTTP 5xx, timeout, network error). Other failures SHALL NOT start a cooldown. Cooling providers SHALL be tried after the others rather than skipped. A success SHALL clear that provider's cooldown.

#### Scenario: later requests go straight to the backup

- **WHEN** the primary failed with HTTP 404 ten seconds ago and a new question arrives
- **THEN** the backup is called first

#### Scenario: every provider is cooling

- **WHEN** both providers are in cooldown
- **THEN** the request still tries both, primary first

---
### Requirement: A started answer is never spliced across providers

Once a streamed answer has produced text, a later failure SHALL end the stream without switching provider.

#### Scenario: failure before the first text

- **WHEN** the primary stream fails before producing text
- **THEN** the backup streams the whole answer

#### Scenario: failure after the first text

- **WHEN** the primary stream fails after producing text
- **THEN** the backup is not called and the partial answer is not cached

---
### Requirement: Waiting on an LLM does not block search

`POST /api/ask` and the aggregate endpoints SHALL NOT block the event loop while waiting on an LLM. `POST /api/ask` SHALL hold the shared query lock only while accessing the database.

#### Scenario: slow provider

- **WHEN** a `POST /api/ask` or `POST /api/aggregate/concept` request is waiting on an LLM
- **THEN** a concurrent `GET /api/search` completes without waiting for it

---
### Requirement: LLM health is observable

`GET /healthz` SHALL include an `llm` object with `configured`, `active` (role of the last provider that succeeded, or null) and `providers` (role, `cooling_down`, `last_failure` with `reason` and `at`). It SHALL NOT expose provider URLs, model names, credentials or raw error text. `status` SHALL remain `"ok"` when only the LLM is failing. `wenji doctor --llm` SHALL call each configured provider once and exit 1 if any fails; without the flag, doctor SHALL make no network request.

#### Scenario: running on the backup

- **WHEN** the primary model has been retired and the backup answered the last question
- **THEN** `/healthz` reports `active` as `backup` and the primary's `last_failure.reason` as `model_unavailable`

#### Scenario: checking the configuration

- **WHEN** an operator runs `wenji doctor --llm` with one invalid key
- **THEN** the output names that provider's role with reason `auth`, and the exit code is 1

---
### Requirement: Output conversion can keep Traditional wording intact

`WENJI_LLM_OUTPUT_ZH` SHALL accept `tw` (character forms only, preserving an original `台`) and `twp` (identical to `WENJI_LLM_OUTPUT_S2TWP=1`). It SHALL take precedence over `WENJI_LLM_OUTPUT_S2TWP`. Any other value SHALL be ignored with a warning. `WENJI_LLM_OUTPUT_S2TWP` SHALL keep its behaviour when used alone.

#### Scenario: correct wording is untouched

- **WHEN** the mode is `tw` and the model returns `台北辦公室的證明文件與申請程序`
- **THEN** the text is unchanged

#### Scenario: Simplified output is converted

- **WHEN** the mode is `tw` and the model returns `这些来源规范`
- **THEN** the output is `這些來源規範`

#### Scenario: conversion package is missing

- **WHEN** output conversion is enabled but its optional package is not installed
- **THEN** the provider failure reason is `output_conversion`, and the ask response still returns its citations with `answer` null
