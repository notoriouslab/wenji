## MODIFIED Requirements

### Requirement: The LLM is grounded on clause text, not document summaries

`wenji.ask.Asker._compose_prompt` SHALL build each source block from the article title plus the markdown-stripped text of that article's matching chunks, wrapped in `<條文>` tags, one block per retrieved article. For an article ranked first or second by retrieval that has at least one matching chunk, the block SHALL carry the whole article when its stripped text is at most 4,000 characters; otherwise it SHALL carry the top-3 matching chunks followed by the next and then the previous chunk of each match in rank order, skipping any chunk that would push the total past 4,000 characters while still trying later ones, presented in document order. A first match longer than 4,000 characters SHALL be cut there and sent alone. Lower-ranked articles SHALL carry their top-3 matching chunks, each capped at 1,200 characters. It SHALL NOT fall back to the document-level snippet when chunk text is available.

#### Scenario: numeric lookup question is answered from the clause

- **WHEN** `Asker.ask("開公務車出車禍，我自己要付多少錢？")` runs against the policy corpus with an LLM configured
- **THEN** the prompt sent to the LLM contains the clause text including `8000`, and the answer is not `資料中未提及`

#### Scenario: no matching chunk keeps the document snippet

- **WHEN** an article is retrieved but no chunk matches the OR query
- **THEN** that source block falls back to the document-level snippet and the request still succeeds

##### Example: every content token is filtered out

- **GIVEN** the question `這個可以嗎？`, whose tokens are all dropped by `DROP_POS` or the interrogative stopword set, so `build_fts_query_or` returns `""`
- **WHEN** `Asker.ask("這個可以嗎？")` runs
- **THEN** each citation has `chunk_texts == []` and `chunk_index == 0`, each prompt source block carries the document-level snippet, and the response status is 200

#### Scenario: answer sits late in a long clause

- **WHEN** the top-ranked article is under 4,000 characters and its answer lies beyond the first 1,200 characters of a chunk
- **THEN** the prompt contains the answer text

#### Scenario: long article stays bounded

- **WHEN** the top-ranked article is longer than 4,000 characters
- **THEN** its source block holds at most 4,000 characters of article text and includes the best matching chunk; a truncation mark appears only when that chunk itself was cut
