#!/usr/bin/env python3
"""In-context examples for Gemini forum understanding (December self-correction loop, Owner 2026-12-04).

Builds a short EXAMPLES block from research/understanding/hard_cases_v1.jsonl: hard cases (what was misread, the
correct labels, a one-line reading rule) and verified examples (labels checked against the source). Text comes from
the public feed (title + <=360-char excerpt), the same text the model sees for real items.

Guards:
- posts in the frozen forum test v1 or in the forum dev set are never used, so both stay fair measuring sticks;
- an example is dropped when its post is one of the items being labelled;
- off by default: gemini_claims uses it only when GEMINI_CLAIMS_EXAMPLES=1 (shadow A/B first, promoted only if the
  frozen-test and weekly-audit scores do not drop; one setting rolls it back).
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent
import os
# A/B (W49 gap 2, Owner 2026-12-08 adjudication): GEMINI_CLAIMS_EXAMPLES_FILE=v2 uses hard cases v2 (v1 + W49 errors +
# verified examples); default v1, so production is unchanged until a measured switch
_HC = os.getenv("GEMINI_CLAIMS_EXAMPLES_FILE", "v1").strip() or "v1"
HARD = ROOT / "research" / "understanding" / f"hard_cases_{_HC}.jsonl"
FROZEN = ROOT / "research" / "forum" / "claims_gold_forum_test_v1.jsonl"
DEV = ROOT / "research" / "forum" / "claims_gold_forum_dev_v1.claude_first.jsonl"
FEED = ROOT / "state" / "research_feed.json"
VERSION = f"hc-{_HC}"
MAX_HARD, MAX_GOOD, MAX_CHARS = 7, 4, 3500


def _ids(path: Path) -> set:
    if not path.exists():
        return set()
    return {str(json.loads(x)["post_id"]) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()}


def _texts(feed_path: Path = FEED) -> dict:
    out = {}
    if not feed_path.exists():
        return out
    for r in json.loads(feed_path.read_text(encoding="utf-8")).get("records") or []:
        pid = str(r.get("source_entry_key") or "")
        if r.get("intake_provenance") != "owner_forum_export" or not pid:
            continue
        title, ex = (r.get("title") or "").strip(), (r.get("excerpt") or "").strip()
        out[pid] = title if ex in ("", title) else f"{title}\n{ex}"
    return out


def _fmt_labels(labels) -> str:
    if not labels:
        return "(no author claim: no labels)"
    return "; ".join(f"{l.get('symbol')} {l.get('stance')} {l.get('status')}"
                     + (f" [{l['instrument']}]" if l.get("instrument") else "") for l in labels)


def build(exclude_texts=(), hard_path: Path = HARD, feed_path: Path = FEED) -> tuple[str, dict]:
    """Return (EXAMPLES block or '', meta). Deterministic: rows are taken in sha256(record_id) order."""
    banned = _ids(FROZEN) | _ids(DEV)
    texts = _texts(feed_path)
    skip = {str(t).strip() for t in exclude_texts if t}
    rows = [json.loads(x) for x in hard_path.read_text(encoding="utf-8").splitlines() if x.strip()] if hard_path.exists() else []
    rows.sort(key=lambda r: hashlib.sha256(r["record_id"].encode()).hexdigest())
    hard, good, dropped = [], [], {"frozen_or_dev": 0, "no_text": 0, "in_batch": 0, "instrument_only": 0}
    for r in rows:
        pid = str(r.get("source_entry_key") or "")
        if pid in banned:
            dropped["frozen_or_dev"] += 1; continue
        t = texts.get(pid)
        if not t:
            dropped["no_text"] += 1; continue
        if t.strip() in skip:
            dropped["in_batch"] += 1; continue
        if r["kind"] == "hard_case":
            if r.get("gold_labels") is None:
                dropped["instrument_only"] += 1; continue
            if len(hard) < MAX_HARD:
                gold = r.get("gold_labels") or []
                wrong = r.get("model_labels") or []
                note = ""
                if gold:
                    # audits checked the audited ticker(s) only: show just those, so other tickers are not taught as wrong
                    syms = {l.get("symbol") for l in gold}
                    wrong = [l for l in wrong if l.get("symbol") in syms]
                    note = " (only the audited ticker is shown)"
                hard.append(f"- TEXT: {t[:300]}\n  WRONG: {_fmt_labels(wrong)}\n"
                            f"  RIGHT: {_fmt_labels(gold)}{note}\n  RULE: {r.get('hint')}")
        elif len(good) < MAX_GOOD:
            good.append(f"- TEXT: {t[:300]}\n  RIGHT: {_fmt_labels(r.get('gold_labels'))}")
    if not hard and not good:
        return "", {"examples": VERSION, "hard": 0, "good": 0, "dropped": dropped}
    block = ("EXAMPLES (audited; learn the reading rules, never copy their tickers into your answers)\n"
             + "\n".join(hard + good) + "\n\n")
    while len(block) > MAX_CHARS and (good or hard):
        (good or hard).pop()
        block = ("EXAMPLES (audited; learn the reading rules, never copy their tickers into your answers)\n"
                 + "\n".join(hard + good) + "\n\n")
    return block, {"examples": VERSION, "hard": len(hard), "good": len(good), "dropped": dropped,
                   "sha": hashlib.sha256(block.encode()).hexdigest()[:12]}
