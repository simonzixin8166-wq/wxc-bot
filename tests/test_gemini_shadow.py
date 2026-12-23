"""Gemini shadow observation: Gemini first, ce-4 fallback only when Gemini could not label; every row says who
understood it; a 429 sends the rest to the fallback; a trial cap leaves the rest for the next run; append-only
ledger never relabels a record; labels and ids only, never source text; production_use is always false."""
import json
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import gemini_shadow as gs

gs.gc.PAUSE = 0
assert gs.SHADOW_BATCH == 20      # Owner 11/19 option A
NOW = datetime(2026, 11, 17, 8, 6, tzinfo=timezone.utc)


def rec(i, prov="owner_forum_export", day="2026-11-16", claims=None, text="NVDA 我加仓了"):
    r = {"id": f"r{i}", "intake_provenance": prov, "captured_at": f"{day}T02:00:00Z", "title": text, "excerpt": text,
         "author": "a", "source_entry_key": str(i), "claims": claims or []}
    if prov == "owner_forward":
        r["owner_forward_item_id"] = f"C-{i}"
    return r


records = [rec(1, claims=[{"symbol": "NVDA", "stance": "add"}]), rec(2), rec(3, day="2026-11-10"),
           rec(4, prov=None), rec(5, prov="owner_forward", claims=[{"symbol": "AMD", "stance": "sell"}])]
calls = []


def batch(items):
    calls.append(("batch", [i["id"] for i in items]))
    return {i["id"]: {"labels": [{"symbol": "NVDA", "stance": "add", "status": "executed"}], "note": None} for i in items}, {"model": "m"}


def post(title, text):
    calls.append(("post", text))
    return {"labels": [{"symbol": "AMD", "stance": "trim", "status": "executed"}, {"symbol": "TSM", "stance": "bullish", "status": "opinion"}], "note": None}, {"model": "m"}


rows, daily = gs.run(records, set(), backfill=False, label_post=post, label_batch=batch, textpack=lambda i: "FULL TEXT", now=NOW)
assert [r["record_id"] for r in rows] == ["r1", "r2", "r5"]          # window + provenance filter
assert all(r["understood_by"] == "gemini" and r["production_use"] is False for r in rows)
assert calls == [("batch", ["r1", "r2"]), ("post", "FULL TEXT")]
assert daily["coverage"] == 1.0 and daily["text_basis"] == {"feed_title_excerpt": 2, "full_text": 1}
assert daily["gemini_pairs"] == 4 and daily["both_pairs"] == 2 and daily["direction_agree"] == 2 and daily["gemini_only_pairs"] == 2
r5 = next(r for r in rows if r["record_id"] == "r5")
assert r5["ce4_labels"] == [{"symbol": "AMD", "stance": "sell"}] and {l["symbol"] for l in r5["labels"]} == {"AMD", "TSM"}

# the served model comes from the response (3.5-flash is routed to 3.6-flash since 2026-10-08); silent -> "None"
assert daily["models"] == {"m": 2} and daily["models_served"] == {"None": 2}, daily
assert gs.gc.served({"model": "gemini-3.6-flash"}) == "gemini-3.6-flash" and gs.gc.served({}) is None and gs.gc.served(None) is None
_, _ds = gs.run(records, set(), backfill=False, label_post=lambda t, x: (post(t, x)[0], {"model": "a", "model_served": "b"}),
                label_batch=lambda i: (batch(i)[0], {"model": "a", "model_served": "b"}), textpack=lambda i: None, now=NOW)
assert _ds["models"] == {"a": 2} and _ds["models_served"] == {"b": 2}, _ds

# 429 on the first call: everything falls back to the production ce-4 claims, marked as such
def batch429(items):
    raise RuntimeError("quota")
rows2, d2 = gs.run(records, set(), backfill=False, label_post=post, label_batch=batch429, textpack=lambda i: None, now=NOW)
assert {r["understood_by"] for r in rows2} == {"ce4_fallback"} and d2["quota_stop"] == "http_429" and d2["coverage"] == 0.0
assert next(r for r in rows2 if r["record_id"] == "r1")["labels"] == [{"symbol": "NVDA", "stance": "add"}]

# a model answer marked unavailable falls back for that record only
def batch_unavail(items):
    return {i["id"]: {"labels": [], "note": "unavailable"} for i in items}, {"model": None}
rows3, d3 = gs.run(records, set(), backfill=False, label_post=post, label_batch=batch_unavail, textpack=lambda i: None, now=NOW)
assert [r["understood_by"] for r in rows3] == ["ce4_fallback", "ce4_fallback", "gemini"] and d3["text_basis"]["feed_excerpt"] == 1

# trial cap: unsent records are not written (they stay for the scheduled run), no fallback
calls.clear()
rows4, d4 = gs.run(records, set(), max_calls=1, backfill=False, label_post=post, label_batch=batch, textpack=lambda i: "x", now=NOW)
assert [r["record_id"] for r in rows4] == ["r1", "r2"] and d4["remaining"] == 1 and d4["trial"] is True

# append-only ledger: records already observed are never relabelled
with tempfile.TemporaryDirectory() as t:
    p = Path(t) / "rows.jsonl"
    gs.append_jsonl(p, rows4)
    done = {r["record_id"] for r in gs.read_jsonl(p)}
    rows5, _ = gs.run(records, done, backfill=False, label_post=post, label_batch=batch, textpack=lambda i: "x", now=NOW)
    assert [r["record_id"] for r in rows5] == ["r5"]

# labels and ids only: no text field leaks into the ledger
blob = json.dumps(rows + rows2 + rows3, ensure_ascii=False)
assert "加仓了" not in blob and "FULL TEXT" not in blob
src = (ROOT / "gemini_shadow.py").read_text(encoding="utf-8")
assert "research_feed" in src and "FEED.write" not in src and "production_use\": False" in src
print("PASS gemini shadow: Gemini first, ce-4 fallback marked, 429 -> fallback, trial cap, append-only, no text, production_use=false")

# a model error falls back now and is retried by the next run; the error status is recorded (11/17 run 2)
def batch_err(items):
    return {i["id"]: {"labels": [], "note": "unavailable"} for i in items}, {"model": None, "status": 503}
rows6, d6 = gs.run(records, set(), backfill=False, label_post=post, label_batch=batch_err, textpack=lambda i: "x", now=NOW)
assert d6["errors"] == {"503": 1} and {r["record_id"] for r in rows6 if r["understood_by"] == "ce4_fallback"} == {"r1", "r2"}
retry = {r["record_id"] for r in rows6 if r["understood_by"] == "ce4_fallback"}
done = {r["record_id"] for r in rows6 if r["understood_by"] == "gemini"}
rows7, d7 = gs.run(records, done, backfill=False, label_post=post, label_batch=batch, textpack=lambda i: "x", now=NOW, retry=retry)
assert [(r["record_id"], r["understood_by"]) for r in rows7] == [("r1", "gemini"), ("r2", "gemini")] and d7["retried"] == 2
print("PASS shadow retry: model error -> fallback with status recorded, retried next run and superseded")
wf = (ROOT / ".github/workflows/gemini-shadow.yml").read_text(encoding="utf-8")
assert 'GEMINI_CLAIMS_TIMEOUT: "300"' in wf and "timeout-minutes: 150" in wf
assert "GEMINI_SHADOW_BATCH: ${{ vars.GEMINI_SHADOW_BATCH || '20' }}" in wf      # 40 after the spot check (variable)
print("PASS shadow workflow: 240 s read timeout for 20-post batches")

# backlog (Owner 11/21): records before the window are labelled after it, newest first; only Gemini-labelled rows
# are written (basis=backfill) and they stay out of the window statistics; a per-run call cap bounds the backlog
calls.clear()
old = [rec(10 + k, day="2026-11-0%d" % (1 + k % 9)) for k in range(25)]
rows8, d8 = gs.run(records + old, set(), label_post=post, label_batch=batch, textpack=lambda i: "x", now=NOW)
win = [r for r in rows8 if r.get("basis") != "backfill"]
back = [r for r in rows8 if r.get("basis") == "backfill"]
assert [r["record_id"] for r in win] == ["r1", "r2", "r5"] and d8["records"] == 3 and d8["coverage"] == 1.0
assert len(back) == 26 and all(r["understood_by"] == "gemini" for r in back)          # 25 old + r3 (11/10)
assert d8["backfill"] == {"pending_before": 26, "labelled": 26, "calls": 2, "remaining": 0}
# window articles (r5) go before any backlog batch (11/23: 27 newsletter articles were starved by the backlog)
assert calls[0] == ("batch", ["r1", "r2"]) and calls[1][0] == "post" and calls[2][0] == "batch" and len(calls[2][1]) == 20
first_back = calls[2][1]
old_ids = [r["id"] for r in sorted(old + [records[2]], key=lambda r: (r["captured_at"], r["id"]), reverse=True)]
assert first_back == old_ids[:20]
# unavailable answers are not written for the backlog; the cap stops backlog calls but never the window
rows9, d9 = gs.run(records + old, set(), label_post=post, label_batch=batch_unavail, textpack=lambda i: None, now=NOW)
assert not [r for r in rows9 if r.get("basis") == "backfill"] and d9["backfill"]["remaining"] == 26
gs.BACKFILL_MAX_CALLS = 1
rows10, d10 = gs.run(records + old, set(), label_post=post, label_batch=batch, textpack=lambda i: "x", now=NOW)
assert d10["backfill"]["calls"] == 1 and d10["backfill"]["labelled"] == 20 and d10["records"] == 3
# already labelled backlog records are not sent again
done = {r["record_id"] for r in rows8}
rows11, d11 = gs.run(records + old, done, label_post=post, label_batch=batch, textpack=lambda i: "x", now=NOW)
assert rows11 == [] and d11["backfill"]["pending_before"] == 0
print("PASS shadow backlog: window first, backlog newest first, Gemini-only rows, per-run cap, out of window stats")


# token usage (Owner 2026-11-24): Gemini's reported counts are summed per run and kept in the daily row
def batch_u(items):
    return ({i["id"]: {"labels": [], "note": None} for i in items},
            {"model": "m1", "usage": {"input": 5000, "output": 900, "thinking": 1500, "total": 7400}})
def post_u(title, text):
    return ({"labels": [], "note": None}, {"model": "m1", "usage": {"input": 2500, "output": 400, "thinking": 600, "total": 3500}})
gs.BACKFILL_MAX_CALLS = 12
_, du = gs.run(records, set(), backfill=False, label_post=post_u, label_batch=batch_u, textpack=lambda i: "x", now=NOW)
assert du["tokens"] == {"input": 7500, "output": 1300, "thinking": 2100, "total": 10900, "calls_with_usage": 2,
                        "by_model": {"m1": {"total": 10900, "calls": 2}}}, du["tokens"]
assert gs.gc.usage({"usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 3, "totalTokenCount": 13}}) == \
    {"input": 10, "output": 3, "thinking": 0, "total": 13}
# the Interactions API (our endpoint) reports usage{total_*_tokens}; 11/24 production recorded zeros without this
assert gs.gc.usage({"usage": {"total_input_tokens": 5200, "total_output_tokens": 800, "total_thought_tokens": 1400,
                              "total_tokens": 7400}}) == {"input": 5200, "output": 800, "thinking": 1400, "total": 7400}
assert gs.gc.usage({}) is None and gs.gc.usage([{"x": 1}]) is None and gs.gc.usage({"usage": {}}) is None
acc = gs.gc.add_usage({}, None, "m"); assert acc == {}                     # no usage reported: not counted
print("PASS shadow tokens: usageMetadata summed per run into the daily row")

# Owner 2026-11-30: from SCRAPED_FROM_DAY the backlog also covers the collector's own October Wenxuecity records,
# strictly after the Owner-provenance backlog; before that day nothing changes
import gemini_shadow as _gs
_recs = [
    {"id": "o1", "intake_provenance": "owner_forum_export", "captured_at": "2026-11-10T01:00:00Z", "title": "a"},
    {"id": "s1", "source": "wenxuecity", "source_kind": "forum", "captured_at": "2026-10-20T01:00:00Z", "title": "b"},
    {"id": "s2", "source": "wenxuecity", "source_kind": "blog", "captured_at": "2026-10-21T01:00:00Z", "title": "c"},
    {"id": "x1", "source": "youtube", "source_kind": "video", "captured_at": "2026-10-21T01:00:00Z", "title": "d"},
]
_old = _gs.SHADOW_FROM
_gs.SHADOW_FROM = "2026-11-17"
# Owner 2026-12-08: the pause switch (resumed by default after the spot check; "1" pauses again)
assert _gs.SCRAPED_PAUSED is False
_gs.SCRAPED_PAUSED = True
assert [r["id"] for r in _gs.backfill_eligible(_recs, set(), "2026-12-08")] == ["o1"], "paused: Owner backlog only"
_gs.SCRAPED_PAUSED = False
assert [r["id"] for r in _gs.backfill_eligible(_recs, set(), "2026-12-05")] == ["o1"]
assert [r["id"] for r in _gs.backfill_eligible(_recs, set(), "2026-12-06")] == ["o1", "s2", "s1"]
assert [r["id"] for r in _gs.backfill_eligible(_recs, {"o1"}, "2026-12-06")] == ["s2", "s1"]
assert _gs.prov(_recs[1]) == "scraped_forum" and _gs.prov(_recs[2]) == "scraped_blog" and _gs.prov(_recs[3]) is None
_gs.SHADOW_FROM = _old
print("PASS shadow backfill: October scraped forum/blog after the Owner backlog, from 2026-12-06 only (Owner 12/2)")

# Owner 2026-12-08: the backlog only uses leftover quota. Shadow runs of one Pacific quota day stay at or under
# SHADOW_DAY_CAP calls before any backlog call; the day's new records are never capped.
assert gs.SHADOW_DAY_CAP == 14
gs.BACKFILL_MAX_CALLS = 12
_old_from = gs.SHADOW_FROM
gs.SHADOW_FROM = "2026-11-17"
old_recs = [rec(100 + i, day="2026-11-12") for i in range(200)]          # Owner-provenance backlog: 10 batches
new_recs = [rec(500 + i, day="2026-11-17") for i in range(40)]           # 2 window batches
_, dc = gs.run(new_recs + old_recs, set(), label_post=post, label_batch=batch, textpack=lambda i: "x", now=NOW, used_today=0)
assert dc["calls"] == 12 and dc["backfill"]["calls"] == 10 and dc["quota_day"]["backlog_stopped_by_cap"] is False, dc
_, dc2 = gs.run(new_recs + old_recs, set(), label_post=post, label_batch=batch, textpack=lambda i: "x", now=NOW, used_today=9)
assert dc2["calls"] == 5 and dc2["backfill"]["calls"] == 3 and dc2["quota_day"]["backlog_stopped_by_cap"] is True, dc2
assert dc2["calls"] + 9 == gs.SHADOW_DAY_CAP, "the day total stops exactly at the cap"
_, dc3 = gs.run(new_recs + old_recs, set(), label_post=post, label_batch=batch, textpack=lambda i: "x", now=NOW, used_today=20)
assert dc3["calls"] == 2 and dc3["backfill"]["calls"] == 0 and dc3["records"] == 40, "new records are never capped"
assert dc3["quota_day"] == {"cap": 14, "used_before_run": 20, "backlog_stopped_by_cap": True, "scraped_backlog_paused": False}
gs.SHADOW_FROM = _old_from
# calls_today counts only shadow runs of the current Pacific day (quota resets at 00:00 PT = 08:00 UTC)
_daily = [{"run_at": "2026-12-07T08:07:19+00:00", "calls": 15}, {"run_at": "2026-12-07T21:42:18+00:00", "calls": 8},
          {"run_at": "2026-12-08T08:07:00+00:00", "calls": 4}, {"run_at": "bad", "calls": 99}]
assert gs.calls_today(_daily, datetime(2026, 12, 8, 7, 59, tzinfo=timezone.utc)) == 23
assert gs.calls_today(_daily, datetime(2026, 12, 8, 8, 30, tzinfo=timezone.utc)) == 4
print("PASS shadow quota day: backlog stops at the daily cap (14), new records never capped, Pacific-day counting")

# spot check 2026-12-08: the "more of my blog posts" list of OTHER titles is cut before labelling
_ex = "看看能跌多少\n\n更多我的博客文章>>>VGT今天卖在118.36下个星期设VGT 118.36止盈"
assert gs.clean_excerpt(_ex) == "看看能跌多少" and gs.clean_excerpt("普通内容") == "普通内容"
_it = gs._forum_item({"id": "z", "title": "今天vgt买在117.60", "excerpt": _ex})
assert "118.36" not in _it["text"] and _it["text"] == "今天vgt买在117.60\n看看能跌多少"
assert gs._forum_item({"id": "z", "title": "t", "excerpt": "更多我的博客文章>>>x"})["text"] == "t"
print("PASS shadow excerpt: related-post titles are cut before labelling")

# Owner 2026-12-09: understanding runs after the learning loop (21:45-08:00 UTC); outside it a run writes nothing
from datetime import datetime as _dt, timezone as _tz
import os as _os
assert gs.after_loop_window(_dt(2026, 12, 9, 23, 37, tzinfo=_tz.utc)) and gs.after_loop_window(_dt(2026, 12, 10, 7, 59, tzinfo=_tz.utc))
assert gs.after_loop_window(_dt(2026, 12, 9, 21, 45, tzinfo=_tz.utc))
assert not gs.after_loop_window(_dt(2026, 12, 9, 8, 7, tzinfo=_tz.utc)), "the old 08:07 dispatch is before the loop"
assert not gs.after_loop_window(_dt(2026, 12, 9, 16, 58, tzinfo=_tz.utc)) and not gs.after_loop_window(_dt(2026, 12, 9, 21, 44, tzinfo=_tz.utc))
_os.environ.pop("GEMINI_SHADOW_FORCE", None)
assert gs.deferred_for_loop(_dt(2026, 12, 9, 8, 7, tzinfo=_tz.utc)) is True
assert gs.deferred_for_loop(_dt(2026, 12, 9, 23, 37, tzinfo=_tz.utc)) is False
_os.environ["GEMINI_SHADOW_FORCE"] = "1"
assert gs.deferred_for_loop(_dt(2026, 12, 9, 8, 7, tzinfo=_tz.utc)) is False, "manual force runs anyway"
_os.environ.pop("GEMINI_SHADOW_FORCE", None)
_wf = (Path(__file__).resolve().parents[1] / ".github" / "workflows" / "gemini-shadow.yml").read_text(encoding="utf-8")
assert 'cron: "35 23 * * *"' in _wf and 'cron: "5 8 * * *"' not in _wf and _wf.count("GEMINI_SHADOW_FORCE") == 2
print("PASS understanding after the learning loop: 21:45-08:00 UTC window, late crons write nothing, force works")

# E-28 (2026-12-21): one label call can send up to four requests on a busy server; the ledger used to show only 1 and
# hid every 503 that a retry or the second model recovered (12/20 23:37Z: 13 calls recorded, 26 requests sent)
import os as _os28  # noqa: E402
import gemini_claims as _g28  # noqa: E402
import gemini_shadow as _s28  # noqa: E402
_os28.environ.setdefault("GEMINI_API_KEY", "k")
_waits28 = (_g28.PAUSE, _g28.RETRY_WAIT, _g28.RATE_WAIT, _g28.requests.post)
_g28.PAUSE = _g28.RETRY_WAIT = _g28.RATE_WAIT = 0


class _R28:
    def __init__(self, code):
        self.status_code = code

    def json(self):
        return {"outputs": [{"text": '{"labels": [], "ambiguous": false}'}]}


def _run28(codes):
    seq = iter(codes)

    def post(*a, **k):
        c = next(seq)
        if isinstance(c, Exception):
            raise c
        return _R28(c)
    _g28.requests.post = post
    recs = [{"id": f"h{i}", "intake_provenance": "owner_forward", "captured_at": "2026-12-20T00:00:00+00:00",
             "title": "FIXTURE", "excerpt": "FIXTURE"} for i in range(3)]
    return _s28.run(recs, set(), textpack=lambda x: None)[1]


# first post: primary model busy twice, second model answers; second post: a timeout, then the retry answers; third: ok
_d28 = _run28([503, 503, 200, _g28.requests.Timeout(), 200, 200])
assert _d28["calls"] == 3 and _d28["coverage"] == 1.0 and _d28["errors"] == {}, _d28
assert _d28["http"] == {"requests": 6, "failed": {"503": 2, "Timeout": 1}}, _d28["http"]
# every model busy: four requests for one call; then a repeated 429 stops the run and its requests are still counted
_d28 = _run28([503, 503, 503, 503, 429, 429])
assert _d28["quota_stop"] == "http_429" and _d28["calls"] == 1, _d28
assert _d28["http"] == {"requests": 6, "failed": {"503": 4, "429": 2}}, _d28["http"]
# the day cap still reads label calls, not requests (no quota rule changed here)
assert _s28.calls_today([dict(_d28, run_at="2026-12-21T00:00:00+00:00")],
                        _s28.datetime(2026, 12, 21, 1, tzinfo=_s28.timezone.utc)) == 1
_g28.PAUSE, _g28.RETRY_WAIT, _g28.RATE_WAIT, _g28.requests.post = _waits28
print("PASS shadow http accounting: requests really sent and recovered failures recorded, budget rule unchanged")
