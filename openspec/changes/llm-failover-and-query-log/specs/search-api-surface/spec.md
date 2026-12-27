## MODIFIED Requirements

### Requirement: `/api/ask` citations carry the source text that grounded the answer

Each citation object returned by `POST /api/ask` SHALL include `chunk_texts`: an ordered list of the `chunk_text_raw` values (markdown-stripped) that ground the answer. The top-3 chunks of that article as ranked by `bm25()` under `build_fts_query_or` SHALL come first in rank order, followed by any additional chunks supplied to the LLM in document order. It SHALL also include `chunk_indexes` listing the chunk indexes in the same order. `chunk_index` SHALL remain present and SHALL equal the first entry of `chunk_indexes`. When no chunk matches, `chunk_texts` SHALL be an empty list and `chunk_index` SHALL be `0`. Both new fields SHALL declare list defaults so that cached answers serialised before this change deserialise without error. Each citation SHALL also include `matched_chunk_count`, the number of leading `chunk_texts` entries that matched the question; the web UI SHALL present only those as the cited clause.

#### Scenario: citation points at the clause that contains the answer

- **WHEN** `POST /api/ask` is called with `{"q": "開公務車出車禍，我自己要付多少錢？"}` against the policy corpus
- **THEN** the citation for 公務車輛管理辦法 has `chunk_indexes` containing the chunk whose text includes `8000`, and `chunk_texts` contains that clause text

#### Scenario: additive shape preserves existing readers

- **WHEN** an existing consumer reads `citations[i].article_id`, `.chunk_index`, `.title`, `.snippet`, `.bm25_score`
- **THEN** all five fields are present with unchanged meaning

---
### Requirement: `/api/ask` accepts caller-held conversation history

`POST /api/ask` SHALL accept an optional `history` field: a list of `{role, content}` objects where `role` is `"user"` or `"assistant"`. When `history` is non-empty, the server SHALL first call the LLM with the rewrite prompt to condense history plus the new question into one self-contained retrieval query, use that query for retrieval only, and SHALL NOT include the rewritten text in the response `answer`. When the rewrite call fails, the server SHALL fall back to concatenating the last user turn with the new question and SHALL still answer. The conversation turns SHALL be part of the answer cache key. The key SHALL NOT depend on the rewritten query, so that a cache hit costs no LLM call at all. The key SHALL include a prompt revision number, so that answers produced under an earlier prompt shape are not replayed.

#### Scenario: follow-up with elided subject retrieves the right document

- **WHEN** `POST /api/ask` is called with `q = "那病假呢？"` and `history` whose last user turn is `"結婚可以請幾天婚假？"`
- **THEN** retrieval runs on a rewritten query that names 病假 explicitly, and the response `answer` contains no rewrite scaffolding text

#### Scenario: rewrite failure degrades instead of erroring

- **WHEN** the rewrite LLM call raises `LLMClientError` and `history` is non-empty
- **THEN** the endpoint returns HTTP 200 with an answer produced from the concatenated-query retrieval

#### Scenario: repeated follow-up costs no LLM call

- **WHEN** the same `q` and `history` are posted twice
- **THEN** the second request makes zero LLM calls (neither rewrite nor answer) and returns the cached answer

#### Scenario: history is optional

- **WHEN** `POST /api/ask` is called without `history`
- **THEN** no rewrite call is made and behaviour matches the single-turn path

#### Scenario: prompt change invalidates earlier answers

- **WHEN** a question was cached under an earlier prompt revision and is asked again
- **THEN** a new answer is generated
