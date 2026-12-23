#!/usr/bin/env python3
"""Gemini understanding · shadow observation (Owner 2026-11-16: option "A + fallback", 2 weeks 11/17-11/30).

Every day, right after the free-tier quota resets, Gemini labels the author claims of the new feed records
(Owner forum exports in batched forum mode; Owner-forwarded articles one by one, full text read at runtime from the
private textpack). A record Gemini could not label (quota stop, model unavailable, no text) falls back to the
production ce-4 claims already stored on the feed record. Every row says who understood it: gemini | ce4_fallback.

Shadow only: reads state/research_feed.json, never writes it; every row is production_use=false and nothing here
feeds Daily, judgments, alerts or the brief. Labels and ids only, no source text is written.

Same model, prompts and schema validation as the frozen-test measurement; forum posts go 20 per call (11/19) (gemini_claims.py, measured
2026-11-16: v5 P 52/54 R 52/70; forum P 31/36 R 31/48).

A ce-4 fallback is not final: the next run (inside the window) tries Gemini again, and a later row supersedes
the earlier one (latest row per record wins). Daily stats record HTTP error statuses.

Outputs (append-only):
  research/shadow/gemini_shadow_rows.jsonl   one row per feed record (labels, ce-4 labels, understood_by)
  research/shadow/gemini_shadow_daily.jsonl  one stats row per run day
Decision gate for the Owner at the December review: coverage >= 90% and spot-checked precision >= 85%.
Backlog (Owner 2026-11-21): records captured before SHADOW_FROM are labelled with the quota left after the
window, newest first; their rows carry basis=backfill and stay out of the window statistics.

  python gemini_shadow.py                 # label every eligible record since SHADOW_FROM not yet in the ledger
  python gemini_shadow.py --max-calls 3   # small trial
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import gemini_claims as gc

ROOT = Path(__file__).resolve().parent
FEED = ROOT / "state" / "research_feed.json"
OUT_DIR = ROOT / "research" / "shadow"
ROWS = OUT_DIR / "gemini_shadow_rows.jsonl"
DAILY = OUT_DIR / "gemini_shadow_daily.jsonl"
VERSION = "gemini-shadow-0.1"
SHADOW_FROM = os.getenv("GEMINI_SHADOW_FROM", "2026-11-16")      # records captured on/after this UTC date
# Owner 2026-11-21: Gemini becomes the production understanding on 11/25, so new records keep being labelled after
# the 2-week observation (11/17-11/30); the December gate is read from rows captured inside those two weeks.
SHADOW_UNTIL = os.getenv("GEMINI_SHADOW_UNTIL", "2099-12-31")
GATE_FROM, GATE_UNTIL = "2026-11-17", "2026-11-30"
PROVENANCE = ("owner_forum_export", "owner_forward")
# Owner 2026-11-19 (option A): ~86 forum posts a day at 8 per call ran out of free-tier calls; 20 per call
# (spot-checked on the forum dev set before the December review; the frozen measurement used 8)
SHADOW_BATCH = int(os.getenv("GEMINI_SHADOW_BATCH", "20"))
# Owner 2026-11-21: all Gemini quota goes to forum/blog first, the new records and every earlier one. Records
# captured before SHADOW_FROM are labelled after the window's records with whatever quota is left (newest first,
# at most BACKFILL_MAX_CALLS calls per run); a backfill record gets a row only once Gemini labelled it (its stored
# ce-4 claims stay as they are until then). Backfill rows never enter the window's coverage/gate statistics.
BACKFILL_FROM = os.getenv("GEMINI_BACKFILL_FROM", "2026-01-01")
BACKFILL_MAX_CALLS = int(os.getenv("GEMINI_BACKFILL_MAX_CALLS", "12"))
POS = {"buy", "add", "bullish", "hold"}
# Owner 2026-11-30: after the Owner-provenance backlog is done, the leftover quota also labels the October records the
# collector gathered itself before Wenxuecity was paused (2,751 forum posts + 67 blog posts that only ce-4 ever read).
# They come strictly after the Owner backlog, use only backfill calls, and start on SCRAPED_FROM_DAY so the 12/2 image
# test keeps its quota.
# Owner 2026-12-02 ("同意"): moved from 12/03 to 12/06 so the image test (6/20 answered on 12/2) can finish first.
SCRAPED_FROM_DAY = os.getenv("GEMINI_SCRAPED_BACKFILL_FROM", "2026-12-06")
# Owner 2026-12-08 ("按照你的建议执行"): the October backlog is labelled from feed title + excerpt only and its accuracy
# was never checked, so it paused until Claude's spot check of the 820 already labelled was in.
# Spot check done the same day (30 items, see the PR): resumed under the daily cap; "1" pauses it again.
SCRAPED_PAUSED = os.getenv("GEMINI_SCRAPED_BACKFILL_PAUSED", "0") == "1"
# Owner 2026-12-08: the backlog only ever uses leftover quota. All shadow runs of one Pacific quota day together stay
# at or under SHADOW_DAY_CAP calls before any backlog call; the new records of the day are never capped. This keeps
# room for the learning loop (its gate in quant-dashboard needs shadow calls + 3 <= 20 and no quota stop) and for the
# image shadow (up to 5 calls a run). On 12/6 and 12/7 the backlog alone took 21 and 20 calls and both late runs
# ended in a 429 that starved the image shadow.
SHADOW_DAY_CAP = int(os.getenv("GEMINI_SHADOW_DAY_CAP", "14"))
try:
    from zoneinfo import ZoneInfo
    PT = ZoneInfo("America/Los_Angeles")
except Exception:  # pragma: no cover
    PT = timezone.utc


# Owner 2026-12-09 ("每天先学习循环，然后再理解"): the quant-dashboard learning loop runs right after the US close
# (Daily, ~21:30 UTC) and goes first in each Pacific quota day; understanding (text and images) runs after it. A run
# outside 21:45-08:00 UTC (e.g. GitHub's cron fired hours late, or the old 08:07 dispatch) writes nothing and spends
# no call; GEMINI_SHADOW_FORCE=1 (manual dispatch input) runs anyway.
AFTER_LOOP_FROM_MIN = 21 * 60 + 45     # UTC minutes
QUOTA_RESET_MIN = 8 * 60               # 00:00 Pacific = 08:00 UTC


def after_loop_window(now: datetime) -> bool:
    m = now.astimezone(timezone.utc).hour * 60 + now.astimezone(timezone.utc).minute
    return m >= AFTER_LOOP_FROM_MIN or m < QUOTA_RESET_MIN


def deferred_for_loop(now: datetime | None = None) -> bool:
    now = now or datetime.now(timezone.utc)
    if os.getenv("GEMINI_SHADOW_FORCE", "").strip() == "1" or after_loop_window(now):
        return False
    print(f"deferred: {now.isoformat(timespec='minutes')} is before the learning loop; understanding runs "
          "21:45-08:00 UTC (Owner 2026-12-09). Nothing written, no Gemini call.")
    return True


def calls_today(daily_rows: list[dict], now: datetime) -> int:
    """Gemini calls already made by shadow runs in the current Pacific quota day."""
    day = now.astimezone(PT).date()
    n = 0
    for r in daily_rows:
        try:
            at = datetime.fromisoformat(str(r.get("run_at") or "").replace("Z", "+00:00"))
        except ValueError:
            continue
        if at.tzinfo and at.astimezone(PT).date() == day:
            n += int(r.get("calls") or 0)
    return n
SCRAPED = {"forum": "scraped_forum", "blog": "scraped_blog"}


def prov(r: dict) -> str | None:
    """Owner provenance as recorded, else scraped_forum / scraped_blog for the collector's own Wenxuecity records."""
    if r.get("intake_provenance"):
        return r["intake_provenance"]
    if r.get("source") == "wenxuecity":
        return SCRAPED.get(r.get("source_kind"))
    return None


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


def _as_list(x):
    if isinstance(x, list):
        return x
    if isinstance(x, str) and x.strip().startswith("["):
        try:
            import ast
            v = ast.literal_eval(x)
            return v if isinstance(v, list) else []
        except (ValueError, SyntaxError):
            return []
    return []


def ce4_labels(rec: dict) -> list[dict]:
    """Production ce-4 claims already on the feed record (what production uses today)."""
    out = []
    for c in _as_list(rec.get("claims")):
        if isinstance(c, dict) and c.get("symbol") and c.get("stance"):
            out.append({"symbol": str(c["symbol"]).upper(), "stance": str(c["stance"])})
    return out


def backfill_eligible(records: list[dict], done: set, today: str | None = None) -> list[dict]:
    """Owner-provenance backlog first (newest first); from SCRAPED_FROM_DAY also the collector's own October records."""
    today = today or datetime.now(timezone.utc).date().isoformat()
    allowed = set(PROVENANCE) | (set(SCRAPED.values()) if today >= SCRAPED_FROM_DAY and not SCRAPED_PAUSED else set())
    out = [r for r in records if prov(r) in allowed and r.get("id") not in done
           and BACKFILL_FROM <= str(r.get("captured_at") or "")[:10] < SHADOW_FROM]
    out.sort(key=lambda r: (str(r.get("captured_at") or ""), r["id"]), reverse=True)
    return sorted(out, key=lambda r: prov(r) not in PROVENANCE)   # stable: Owner backlog stays in front


def eligible(records: list[dict], done: set) -> list[dict]:
    out = []
    for r in records:
        if r.get("intake_provenance") not in PROVENANCE or r.get("id") in done:
            continue
        day = str(r.get("captured_at") or "")[:10]
        if SHADOW_FROM <= day <= SHADOW_UNTIL:
            out.append(r)
    return sorted(out, key=lambda r: (str(r.get("captured_at") or ""), r["id"]))


# Wenxuecity blog-style posts append a "more of my blog posts" list of OTHER article titles to the excerpt; Gemini
# labelled those titles as this post's trades (spot check 2026-12-08, record 麻你/VGT). Cut it before labelling.
RELATED_MARKERS = ("更多我的博客文章",)


def clean_excerpt(text: str) -> str:
    for m in RELATED_MARKERS:
        if m in text:
            text = text.split(m, 1)[0]
    return text.strip()


def _forum_item(r: dict) -> dict:
    title, ex = (r.get("title") or "").strip(), clean_excerpt(r.get("excerpt") or "")
    tc = r.get("thread_context")
    if isinstance(tc, str):
        try:
            import ast
            tc = ast.literal_eval(tc)
        except (ValueError, SyntaxError):
            tc = {}
    par = (tc or {}).get("in_reply_to") or {}
    return {"id": r["id"], "text": title if ex in ("", title) else f"{title}\n{ex}",
            "context": f"{par.get('author')}: {par.get('title')}" if par.get("title") else None}


def pairs(labels: list[dict]) -> dict:
    d = {}
    for l in labels:
        d.setdefault(l["symbol"], set()).add("pos" if l["stance"] in POS else "neg")
    return d


def run(records: list[dict], done: set, max_calls: int | None = None, label_post=None, label_batch=None,
        textpack=None, now=None, retry: set | None = None, backfill: bool = True,
        used_today: int = 0) -> tuple[list[dict], dict]:
    """done = records Gemini already labelled; retry = records whose latest row is a ce-4 fallback (tried again)."""
    retry = retry or set()
    label_post = label_post or gc.label_post
    label_batch = label_batch or gc.label_batch
    textpack = textpack or gc._textpack_text
    now = now or datetime.now(timezone.utc)
    todo = eligible(records, done)
    back = backfill_eligible(records, done, now.date().isoformat()) if backfill else []
    back_ids = {r["id"] for r in back}
    answers, meta, stop = {}, {"calls": 0, "quota_stop": False, "text_basis": Counter(), "models": Counter(), "models_served": Counter(),
                                "errors": Counter(), "backfill_calls": 0, "tokens": {}, "http": {"requests": 0, "failed": {}}}, False

    def budget_left(is_back=False):
        if is_back and meta["backfill_calls"] >= BACKFILL_MAX_CALLS:
            return False
        if is_back and used_today + meta["calls"] >= SHADOW_DAY_CAP:
            meta["backfill_day_cap_hit"] = True
            return False
        return max_calls is None or meta["calls"] < max_calls

    def chunks(rows):
        f = [r for r in rows if prov(r) in ("owner_forum_export", "scraped_forum")]
        return [f[k:k + SHADOW_BATCH] for k in range(0, len(f), SHADOW_BATCH)]

    # Order (11/24): the window's forum batches, then the window's articles, then the backlog. Articles used to wait
    # behind the backlog's forum batches, so on 11/23 the 27 new newsletter articles met the quota stop unlabelled.
    win_longs = [r for r in todo if r["intake_provenance"] == "owner_forward"]
    back_longs = [r for r in back if prov(r) in ("owner_forward", "scraped_blog")]
    work = ([("batch", c) for c in chunks(todo)] + [("post", r) for r in win_longs]
            + [("batch", c) for c in chunks(back)] + [("post", r) for r in back_longs])
    for kind, item in work:
        is_back = (item[0] if kind == "batch" else item)["id"] in back_ids
        if stop or not budget_left(is_back):
            if is_back:
                continue
            break
        if kind == "batch":
            try:
                got, m = label_batch([_forum_item(r) for r in item])
            except RuntimeError as e:
                gc.add_http(meta["http"], getattr(e, "http", None))
                meta["quota_stop"] = "http_429"; stop = True
                break
            meta["calls"] += 1; meta["models"][str(m.get("model"))] += 1; meta["models_served"][str(m.get("model_served"))] += 1; meta["backfill_calls"] += is_back
            gc.add_usage(meta["tokens"], m.get("usage"), m.get("model"))
            gc.add_http(meta["http"], m.get("http"))
            if m.get("model") is None:
                meta["errors"][str(m.get("status"))] += 1
            for r in item:
                meta["text_basis"]["feed_title_excerpt"] += 1
                answers[r["id"]] = (got.get(r["id"]), m.get("model"))
        else:
            r = item
            body = textpack(r.get("owner_forward_item_id") or "") if r.get("owner_forward_item_id") else None
            basis = "full_text" if body else "feed_excerpt"
            body = body or (r.get("excerpt") or "")
            try:
                ans, m = label_post(r.get("title") or "", body)
            except RuntimeError as e:
                gc.add_http(meta["http"], getattr(e, "http", None))
                meta["quota_stop"] = "http_429"; stop = True
                break
            meta["calls"] += 1; meta["models"][str(m.get("model"))] += 1; meta["models_served"][str(m.get("model_served"))] += 1; meta["text_basis"][basis] += 1
            gc.add_usage(meta["tokens"], m.get("usage"), m.get("model"))
            gc.add_http(meta["http"], m.get("http"))
            meta["backfill_calls"] += is_back
            if m.get("model") is None:
                meta["errors"][str(m.get("status"))] += 1
            answers[r["id"]] = (ans, m.get("model"))
        time.sleep(gc.PAUSE)

    rows, st = [], Counter()
    for r in back:   # backlog: a row only for what Gemini actually labelled; the rest waits for the next run
        ans, model = answers.get(r["id"], (None, None))
        if ans is None or ans.get("note") == "unavailable":
            continue
        labels = [{k: l.get(k) for k in ("symbol", "stance", "status") if l.get(k)} for l in ans["labels"]]
        rows.append({"version": VERSION, "record_id": r["id"], "provenance": prov(r),
                     "source_entry_key": r.get("source_entry_key"), "author": r.get("author"),
                     "captured_at": r.get("captured_at"), "understood_by": "gemini", "model": model, "basis": "backfill",
                     "labels": labels, "ce4_labels": ce4_labels(r), "production_use": False,
                     "recorded_at": now.isoformat(timespec="seconds")})
        st["backfill_gemini"] += 1
    for r in todo:
        ce4 = ce4_labels(r)
        ans, model = answers.get(r["id"], (None, None))
        if r["id"] not in answers and not stop:
            continue  # never sent (trial cap): stays for the next run; only a quota stop forces the ce-4 fallback
        by = "gemini" if ans is not None and ans.get("note") != "unavailable" else "ce4_fallback"
        labels = [{k: l.get(k) for k in ("symbol", "stance", "status") if l.get(k)} for l in ans["labels"]] if by == "gemini" else ce4
        rows.append({"version": VERSION, "record_id": r["id"], "provenance": r["intake_provenance"],
                     "source_entry_key": r.get("source_entry_key"), "author": r.get("author"),
                     "captured_at": r.get("captured_at"), "understood_by": by, "model": model if by == "gemini" else None,
                     "labels": labels, "ce4_labels": ce4, "production_use": False, "recorded_at": now.isoformat(timespec="seconds")})
        st[by] += 1
        if by == "gemini":
            pg, pc = pairs(labels), pairs(ce4)
            st["gemini_pairs"] += len(pg); st["ce4_pairs"] += len(pc)
            both = set(pg) & set(pc)
            st["both_pairs"] += len(both); st["direction_agree"] += sum(1 for s in both if pg[s] & pc[s])
            st["gemini_only_pairs"] += len(set(pg) - set(pc)); st["ce4_only_pairs"] += len(set(pc) - set(pg))
    n = st["gemini"] + st["ce4_fallback"]
    daily = {"version": VERSION, "run_at": now.isoformat(timespec="seconds"), "day": now.date().isoformat(),
             "records": n, "gemini": st["gemini"], "ce4_fallback": st["ce4_fallback"],
             "coverage": round(st["gemini"] / n, 3) if n else None,
             "gemini_pairs": st["gemini_pairs"], "ce4_pairs": st["ce4_pairs"], "both_pairs": st["both_pairs"],
             "direction_agree": st["direction_agree"], "gemini_only_pairs": st["gemini_only_pairs"],
             "ce4_only_pairs": st["ce4_only_pairs"], "calls": meta["calls"], "quota_stop": meta["quota_stop"],
             "text_basis": dict(meta["text_basis"]), "models": dict(meta["models"]), "models_served": dict(meta["models_served"]), "errors": dict(meta["errors"]),
             "tokens": meta["tokens"],
             # requests really sent (busy retries and the second model included); `calls` keeps counting label calls, and
             # the day cap still reads `calls` until it is known whether a 503 uses free-tier quota (E-28)
             "http": meta["http"],
             "retried": sum(1 for r in todo if r["id"] in retry), "batch": SHADOW_BATCH,
             "trial": max_calls is not None, "remaining": len(todo) - n,
             "quota_day": {"cap": SHADOW_DAY_CAP, "used_before_run": used_today,
                           "backlog_stopped_by_cap": bool(meta.get("backfill_day_cap_hit")),
                           "scraped_backlog_paused": SCRAPED_PAUSED},
             "backfill": {"pending_before": len(back), "labelled": st["backfill_gemini"], "calls": meta["backfill_calls"],
                          "remaining": len(back) - st["backfill_gemini"]},
             "production_use": False}
    return rows, daily


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--max-calls", type=int, default=None)
    a = ap.parse_args(argv)
    if not os.getenv("GEMINI_API_KEY"):
        print("GEMINI_API_KEY not set: shadow observation off")
        return 0
    if deferred_for_loop():
        return 0
    records = json.loads(FEED.read_text(encoding="utf-8"))["records"]
    # a record counts as done once Gemini labelled it; a ce-4 fallback (quota stop / model error) is retried by
    # the next runs inside the observation window, and the newer row supersedes it (append-only, latest wins)
    rows_all = read_jsonl(ROWS)
    gem = {r["record_id"] for r in rows_all if r.get("understood_by") == "gemini"}
    done = gem
    retry = {r["record_id"] for r in rows_all if r.get("understood_by") == "ce4_fallback"} - gem
    used = calls_today(read_jsonl(DAILY), datetime.now(timezone.utc))
    rows, daily = run(records, done, max_calls=a.max_calls, retry=retry, used_today=used)
    append_jsonl(ROWS, rows)
    append_jsonl(DAILY, [daily])
    print(json.dumps(daily, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
