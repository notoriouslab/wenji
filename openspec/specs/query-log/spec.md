# query-log Specification

## Purpose

Let an operator opt in to recording which questions visitors ask and how they were answered, with minimal fields, automatic expiry and a visible notice.

## Requirements

### Requirement: Query logging is opt-in and minimal

Queries SHALL be logged only when `WENJI_QUERY_LOG_DB` is set, to a SQLite file separate from the corpus database with mode `0600`. Each row SHALL hold exactly: `id`, UTC timestamp, kind (`ask` or `search`), the question truncated to 500 characters, the ids of the first 10 matched articles after all filters are applied, and an outcome. IP addresses, user agents, identities, cookies, conversation history and answer text SHALL NOT be stored. `POST /api/ask` and `GET /api/ask/stream` SHALL log as `ask`; `GET /api/search` and the home page with a non-empty `q` SHALL log as `search`. Requests answered with a 4xx or 5xx status SHALL NOT be logged, nor SHALL streamed asks aborted by a server error, nor SHALL home page searches that failed or ran before the search engine was ready. While logging is enabled, query strings SHALL be omitted from the uvicorn access log, which carries client addresses.

#### Scenario: disabled by default

- **WHEN** `WENJI_QUERY_LOG_DB` is unset
- **THEN** no log file is created and no notice is shown

#### Scenario: question answered

- **WHEN** logging is enabled and a question is answered
- **THEN** one row is written with kind `ask`, the question, the retrieved article ids and outcome `answered`

---
### Requirement: Outcomes distinguish why a question went unanswered

The outcome SHALL be the first that applies: `no_results` (retrieval finished and nothing matched); `results` (a search that matched); and for asks `interrupted` (the stream ended before completion), `llm_failed` (the LLM failed, including part-way), `not_mentioned` (the answer contains `資料中未提及`), or `answered`.

#### Scenario: visitor leaves mid-answer

- **WHEN** a client disconnects before the stream completes
- **THEN** the row's outcome is `interrupted`

#### Scenario: replayed from cache

- **WHEN** a cached answer is served
- **THEN** a row is still written with the outcome of that answer

---
### Requirement: Logged queries expire

Rows older than `WENJI_QUERY_LOG_DAYS` (default 90, allowed 1–365) SHALL be deleted at startup and, while running, on the first write after 24 hours have passed since the last cleanup. An invalid value SHALL fall back to 90 with a warning.

#### Scenario: old rows are removed

- **WHEN** the app starts with a row older than the retention period
- **THEN** that row is deleted

---
### Requirement: Visitors are told that queries are recorded

While logging is enabled, the home, search result and ask pages SHALL show a notice stating that questions are recorded, the retention period, that identity is not recorded, and that personal data should not be entered. The notice SHALL NOT be separately configurable.

#### Scenario: notice follows the setting

- **WHEN** logging is enabled with 30 days of retention
- **THEN** each of those pages shows the notice with `30`

---
### Requirement: Logging failures are loud at startup and harmless at runtime

If the log path cannot be created or written at startup, the app SHALL refuse to start and name `WENJI_QUERY_LOG_DB`. A write failure while serving SHALL be logged as a warning and SHALL NOT affect the response.

#### Scenario: disk problem while serving

- **WHEN** writing a row fails
- **THEN** the visitor's request still succeeds
