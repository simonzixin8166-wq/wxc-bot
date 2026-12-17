#!/usr/bin/env python3
"""Owner image understanding · daily shadow (Owner 2026-12-02: wire in only after the 20-image test passes).

The 20-image test (research/understanding/image_test_2026-12.md, seed 20261202) finished 2026-12-04: 20/20 answered,
20/20 correct, gate >= 90% passed. This script labels the Owner's other exported images a few at a time, with the
same prompt, schema check and models as the test (owner_image_test.call), after the text shadow run has had the
day's quota first.

Budget: at most IMAGE_SHADOW_MAX_CALLS Gemini calls per run (default 8 since Owner 2026-12-17, was 5; hard cap, counted
per HTTP request), and never more than what is left of the Pacific quota day: IMAGE_DAY_TOTAL (20) minus the calls the
text shadow and earlier image runs already made that day, minus LOOP_RESERVE (3) kept for the learning loop.
Images already in the ledger and the 20 test images are never sent again; newest index rows first.

Shadow only: production_use=false; nothing here feeds Daily, judgments, alerts or the brief, and the image index is
not modified. Images are read from the private textpack at runtime and never written anywhere. Outputs hold labels
(has_investment_info, symbols, author action, prices, a <=200-char note) and ids only (append-only):
  research/shadow/image_shadow_rows.jsonl    one row per labelled image (latest row per sha256 wins)
  research/shadow/image_shadow_daily.jsonl   one stats row per run (calls, answered, busy, quota, remaining)
Roll back: set IMAGE_SHADOW_MAX_CALLS=0 (the run then only writes a stats row) or remove the workflow step.

  python owner_image_shadow.py                 # default budget
  python owner_image_shadow.py --max-calls 2   # small trial
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

import gemini_claims as gc
import owner_image_test as t

ROOT = Path(__file__).resolve().parent
INDEX = ROOT / "state" / "owner_image_index.jsonl"
OUT_DIR = ROOT / "research" / "shadow"
ROWS = OUT_DIR / "image_shadow_rows.jsonl"
DAILY = OUT_DIR / "image_shadow_daily.jsonl"
VERSION = "owner-image-shadow-0.1"
# Owner 2026-12-17 ("同意把图片理解的每日上限从 5 次提高到 8 次"): the October text backlog is done, ~8 calls a day
# are free, and the image backlog (59 left, more arriving) moved at 2-3 answers a day.
MAX_CALLS = int(os.getenv("IMAGE_SHADOW_MAX_CALLS", "8"))
DAY_TOTAL = int(os.getenv("IMAGE_DAY_TOTAL", "20"))              # ~ free-tier calls per Pacific day (W50: 429 above ~20)
LOOP_RESERVE = int(os.getenv("IMAGE_LOOP_RESERVE", "3"))         # learning loop gate: shadow calls + 3 <= 20
BUSY_STOP = int(os.getenv("IMAGE_SHADOW_BUSY_STOP", "2"))       # busy images in a row before the run stops
BUSY_WAIT = float(os.getenv("IMAGE_SHADOW_BUSY_WAIT", "120"))


class Budget(RuntimeError):
    pass


def read_jsonl(p: Path) -> list[dict]:
    if not p.exists():
        return []
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]


def append_jsonl(p: Path, rows: list[dict]) -> None:
    if not rows:
        return
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n")


def todo(index: list[dict], done: set[str], test_shas: set[str]) -> list[dict]:
    seen, out = set(), []
    for r in sorted(index, key=lambda r: r.get("indexed_at") or r.get("retrieved_at") or "", reverse=True):
        sha = r.get("sha256")
        if not sha or sha in seen or sha in done or sha in test_shas or r.get("textpack") != "stored":
            continue
        if not r.get("textpack_path") or not r.get("referenced_in"):
            continue
        seen.add(sha)
        out.append(r)
    return out


def run(index: list[dict], done: set[str], test_shas: set[str], max_calls: int = MAX_CALLS,
        post=None, get_image=None) -> tuple[list[dict], dict]:
    post, get_image = post or requests.post, get_image or t.image_bytes
    calls = {"n": 0}

    def capped_post(*a, **kw):
        if calls["n"] >= max_calls:
            raise Budget("budget")
        calls["n"] += 1
        return post(*a, **kw)

    queue = todo(index, done, test_shas)
    now = datetime.now(timezone.utc)
    rows, stats, busy_run, stop = [], {"answered": 0, "busy": 0, "unavailable": 0, "stop": None}, 0, None
    for i, it in enumerate(queue):
        if calls["n"] >= max_calls:
            stop = "budget"
            break
        img = get_image(it)
        if img is None:
            stats["unavailable"] += 1
            continue
        try:
            ans, m = t.call(img, t.MIME.get(it.get("ext"), "image/png"), t.title_of(it), post=capped_post)
        except Budget:
            stop = "budget"
            break
        except RuntimeError:
            stop = "quota"
            break
        print(f"image {it['sha256'][:12]}: status={m.get('status')} model={m.get('model')}")
        if ans is not None:
            stats["answered"] += 1
            rows.append({"sha256": it["sha256"], "ext": it.get("ext"), "referenced_in": it["referenced_in"][:3],
                         "labels": ans, "model": m.get("model"), "usage": m.get("usage"), "version": VERSION,
                         "production_use": False, "recorded_at": now.isoformat(timespec="seconds")})
            busy_run = 0
            time.sleep(gc.PAUSE)
            continue
        if m.get("busy"):
            stats["busy"] += 1
            busy_run += 1
            if busy_run >= BUSY_STOP:
                stop = "busy"
                break
            time.sleep(BUSY_WAIT)
    stats["stop"] = stop
    daily = {"date": now.date().isoformat(), "run_at": now.isoformat(timespec="seconds"), "version": VERSION,
             "calls": calls["n"], "max_calls": max_calls, **stats,
             "remaining": len(queue) - stats["answered"], "production_use": False}
    return rows, daily


def day_budget(max_calls: int, used_today: int) -> int:
    """Calls this run may make: the per-run cap, but never past DAY_TOTAL - LOOP_RESERVE for the Pacific day."""
    return max(0, min(max_calls, DAY_TOTAL - LOOP_RESERVE - used_today))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--max-calls", type=int, default=MAX_CALLS)
    a = ap.parse_args(argv)
    import gemini_shadow as _gs  # same after-the-learning-loop window as the text labels (Owner 2026-12-09)
    if _gs.deferred_for_loop():
        return 0
    done = {r["sha256"] for r in read_jsonl(ROWS) if r.get("sha256")}
    test_shas = {it["sha256"] for it in t.load_sample()}
    now = datetime.now(timezone.utc)
    used = _gs.calls_today(read_jsonl(_gs.DAILY), now) + _gs.calls_today(read_jsonl(DAILY), now)
    budget = day_budget(max(0, a.max_calls), used)
    rows, daily = run(read_jsonl(INDEX), done, test_shas, max_calls=budget)
    daily.update({"cap_per_run": max(0, a.max_calls), "used_before_today": used})
    append_jsonl(ROWS, rows)
    append_jsonl(DAILY, [daily])
    print(json.dumps(daily, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
