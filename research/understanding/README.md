# Understanding dev material (not a test set)

`hard_cases_v1.jsonl` — built 2026-12-02 from Claude's audited batches (2026-11-28 error analysis, W48 weekly audit,
2026-11-30 backlog audit; Claude project `claude/understanding/`).

- `hard_case`: the model was wrong; `gold_labels` is the audited answer (`null` with `gold_scope=instrument_only`
  when only the instrument was wrong), `hint` states the reading rule in one line.
- `verified_example`: the model's labels were checked against the source and kept.
- Ids and labels only. Text is resolved at run time from `state/owner_forum_index.jsonl` (public excerpts ≤360 chars).
- Posts in the frozen `forum_test_v1` are excluded (6 audited rows dropped) so the frozen test stays unseen.
- Use: in-context examples and a regression set for the December loop (shadow first; promoted only if frozen-test
  and weekly-audit scores do not drop). Not evidence of accuracy on its own.
