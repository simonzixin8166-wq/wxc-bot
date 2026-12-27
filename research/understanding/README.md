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

`hard_cases_v2.jsonl` — 2026-12-06: v1 unchanged as its prefix, plus the W49 weekly audit (seed 202649; 2 hard cases:
a mixed support-level view labelled bullish, and a sector word mapped to an invented ticker; 16 verified examples).
Same guards (no frozen-test or forum-dev post, ids and labels only). Owner adjudication 2026-12-07: the SPY mixed-view hard case (528bf308…) is short-term bearish
(gold `bearish/opinion`, `audited_by=owner`). `understanding_examples.py` still reads v1 until a
shadow A/B shows the frozen-test and weekly-audit scores do not drop.

`hard_cases_v3.jsonl` — 2026-12-20: v2 unchanged except one row, plus two audited batches. The SPY mixed-view row
(528bf308…) follows the Owner's later ruling R10 (2026-12-14: no clear net direction = no label), which supersedes the
2026-12-07 adjudication. Added: the W50 case the Owner re-ruled under R9 (a target the author calls a guess = no label)
and the W51 weekly audit (seed 202651; 4 hard cases: three self-declared guesses, one "大盘" mapped to SPY; 14 verified
examples). Two W51 items the Owner is asked about (a "not investment advice" disclaimer; long-hold SPY/QQQ as bullish vs
hold) are left out until answered. Same guards. Production still reads v1 / no examples.

Reading rules R6–R10 (Owner 2026-12-14) are a separate A/B arm: `GEMINI_CLAIMS_RULES=r10` (workflow input `rules`), dev
sets only, off by default.

`hard_cases_v4.jsonl` — 2026-12-27: v3 unchanged as its prefix, plus the W52 weekly audit (seed 202652; 1 hard case: a
target the author calls a joke ('开玩笑') labelled bullish, R9; 15 verified examples). Left out: two items whose ticker
comes only from a parent post not in the index (cannot verify) and two items the Owner is asked about (a two-sided
price condition under R10; "he is 50% late than us" read as an earlier AVGO buy). Same guards (no frozen-test or
forum-dev post, ids and labels only). Production still reads v1 / no examples.
