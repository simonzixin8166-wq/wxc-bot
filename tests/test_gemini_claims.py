"""S2 Gemini challenger: mocked network only."""
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ["DATA_DIR"] = tempfile.mkdtemp()
os.environ["GEMINI_API_KEY"] = "k"
os.environ["GEMINI_CLAIMS_PAUSE"] = "0"
# 2026-12-12: the A/B arm (examples=v2) passes these to the whole job, so the Tests step saw them and the
# frozen-test-set case was refused. Tests start from production defaults and set them only where needed.
# 2026-12-26: a list of names missed GEMINI_CLAIMS_RULES (run 51931695332), so clear the whole prefix.
for _k in [k for k in os.environ if k.startswith("GEMINI_CLAIMS_") and k != "GEMINI_CLAIMS_PAUSE"]:
    os.environ.pop(_k)
import gemini_claims as gc  # noqa: E402

gc.PAUSE = 0
gc.RETRY_WAIT = 0
gc.RATE_WAIT = 0


class R:
    def __init__(self, status, payload=None):
        self.status_code, self._p = status, payload

    def json(self):
        return self._p


def reply(obj):
    return R(200, {"outputs": [{"type": "text", "text": "```json\n" + json.dumps(obj, ensure_ascii=False) + "\n```"}]})


sent = []


def post_ok(url, json=None, timeout=None, headers=None):
    sent.append(json)
    assert url == gc.ENDPOINT and headers["x-goog-api-key"] == "k"
    return reply({"labels": [{"symbol": "$nbis", "stance": "buy", "status": "conditional"},
                             {"symbol": "NBIS", "stance": "buy", "status": "conditional"},
                             {"symbol": "IREN", "stance": "moon", "status": "opinion"},
                             {"symbol": "谷歌", "stance": "buy", "status": "executed"}], "note": "free text"})


ans, meta = gc.label_post("标题", "NBIS 第一档 150", post=post_ok)
assert ans["labels"] == [{"symbol": "NBIS", "stance": "buy", "status": "conditional", "instrument": "stock",
                          "holder": "author", "ticker_source": "text"}], ans
assert ans["note"] is None and meta["dropped_labels"] == 2 and meta["status"] == 200
assert "NBIS 第一档 150" in sent[0]["input"][0]["text"]
print("PASS schema validation, dedupe, invalid labels dropped")

try:
    gc.label_post("t", "x", post=lambda *a, **k: R(429))
    raise AssertionError("429 must stop")
except RuntimeError as e:
    assert str(e) == "quota"
print("PASS 429 stops the run")

calls = []


def post_503_then_ok(url, json=None, timeout=None, headers=None):
    calls.append(json["model"])
    return R(503) if len(calls) == 1 else reply({"labels": [], "note": None})


ans, meta = gc.label_post("t", "x", post=post_503_then_ok)
assert calls == [gc.MODELS[0]] * 2 and ans["labels"] == [] and meta["model"] == gc.MODELS[0]
calls.clear()


def post_503_twice(url, json=None, timeout=None, headers=None):
    calls.append(json["model"])
    return R(503) if len(calls) <= 2 else reply({"labels": [], "note": None})


ans, meta = gc.label_post("t", "x", post=post_503_twice)
assert calls == [gc.MODELS[0], gc.MODELS[0], gc.MODELS[1]] and meta["model"] == gc.MODELS[1]
calls.clear()
ans, meta = gc.label_post("t", "x", post=lambda url, json=None, **k: calls.append(json["model"]) or R(400))
assert calls == gc.MODELS[:2] and meta == {"model": None, "status": 400,
        "http": {"requests": 2, "failed": {"400": 2}}}      # a client error is not retried
calls.clear()


def post_429_once(url, json=None, timeout=None, headers=None):
    calls.append(json["model"])
    return R(429) if len(calls) == 1 else reply({"labels": [], "note": None})


ans, meta = gc.label_post("t", "x", post=post_429_once)                       # per-minute limit: one wait, then on
assert calls == [gc.MODELS[0]] * 2 and meta["status"] == 200
calls.clear()
print("PASS busy model retried once after a wait, then the next model; one 429 wait")

def post_timeout(url, json=None, timeout=None, headers=None):
    raise gc.requests.exceptions.ReadTimeout("slow")


ans, meta = gc.label_post("t", "x", post=post_timeout)
assert ans["note"] == "unavailable" and meta == {
    "model": None, "status": "ReadTimeout", "http": {"requests": 4, "failed": {"ReadTimeout": 4}}}
calls.clear()


def post_timeout_then_ok(url, json=None, timeout=None, headers=None):
    calls.append(json["model"])
    if len(calls) == 1:
        raise gc.requests.exceptions.ConnectionError("reset")
    return reply({"labels": [], "note": None})


ans, meta = gc.label_post("t", "x", post=post_timeout_then_ok)
assert calls == [gc.MODELS[0]] * 2 and meta["model"] == gc.MODELS[0] and meta["status"] == 200
print("PASS timeout falls back, never kills the run")

assert gc._budget()["calls"] >= 4
s = gc.score({"a": {"labels": [{"symbol": "NBIS", "stance": "buy"}, {"symbol": "X", "stance": "sell"}]}},
             {"a": {"labels": [{"symbol": "NBIS", "stance": "add"}]}})
assert s == {"gold_pairs": 1, "pred_pairs": 2, "matched": 1, "precision": 0.5, "recall": 1.0, "direction_agree": 1}
print("PASS budget, scoring")

# W50 gap 2: dev runs list the missed / extra / opposite-polarity pairs by id and ticker (no text)
e = gc.score_errors({"a": {"labels": [{"symbol": "NBIS", "stance": "buy"}, {"symbol": "X", "stance": "sell"}]},
                     "b": {"labels": [{"symbol": "TSLA", "stance": "sell"}]}, "c": {"labels": []}},
                    {"a": {"labels": [{"symbol": "NBIS", "stance": "add"}]},
                     "b": {"labels": [{"symbol": "TSLA", "stance": "bullish"}]},
                     "c": {"labels": [{"symbol": "AMD", "stance": "buy"}]}})
assert e == {"missed": [["c", "AMD"]], "extra": [["a", "X"]], "direction_disagree": [["b", "TSLA", "pos", "neg"]]}, e
assert gc.DEV_SETS == ("dev", "forum_dev")
print("PASS dev error listing: ids, tickers and polarity only; frozen sets excluded")

# forum mode: several utterances per call, REPLYING TO passed as context, a skipped id becomes unavailable
sent.clear()


def post_batch(url, json=None, timeout=None, headers=None):
    sent.append(json)
    return reply({"answers": [{"id": "a1", "labels": [{"symbol": "AMD", "stance": "hold", "status": "opinion",
                                                       "instrument": "sell_put", "ticker_source": "context"}], "note": None},
                              {"id": "zz", "labels": [{"symbol": "X", "stance": "buy", "status": "executed"}]}]})


got, meta = gc.label_batch([{"id": "a1", "text": "That is my long hold", "context": "路人: AMD Jan 400 put 关吗？"},
                            {"id": "a2", "text": "哈哈", "context": None}], post=post_batch)
prompt = sent[0]["input"][0]["text"]
assert "REPLYING TO: 路人: AMD Jan 400 put" in prompt and "id: a2" in prompt
assert got["a1"]["labels"][0]["ticker_source"] == "context" and got["a2"]["note"] == "unavailable" and meta["missing"] == 1
assert "zz" not in got
print("PASS forum batch: context passed, ids matched, missing ids unavailable, foreign ids ignored")

# W50 gap 2: optional author price per label (A/B arm only). Off: no rule in the prompt, price ignored.
def post_price(url, json=None, timeout=None, headers=None):
    sent.append(json)
    return reply({"answers": [
        {"id": "p1", "labels": [{"symbol": "NVDA", "stance": "buy", "status": "conditional", "price": "182.5",
                                 "price_kind": "entry"},
                                {"symbol": "TSLA", "stance": "sell", "status": "conditional", "price": 300, "price_kind": "target"}]},
        {"id": "p2", "labels": [{"symbol": "AMD", "stance": "bullish", "status": "executed", "instrument": "sell_put",
                                 "price": "400", "price_kind": "strike"}]},
        {"id": "p3", "labels": [{"symbol": "MU", "stance": "buy", "status": "executed", "price": "1,250", "price_kind": "entry"},
                                {"symbol": "QQQ", "stance": "bullish", "status": "opinion", "price": "600", "price_kind": "guess"}]}]})


items = [{"id": "p1", "text": "NVDA 182.5 接，TSLA 到 280 就卖"},
         {"id": "p2", "text": "卖了 put", "context": "路人: AMD Jan 400 put 关吗？"},
         {"id": "p3", "text": "MU 1250 进了，QQQ 600 应该会到"}]
sent.clear()
got, meta = gc.label_batch(items, post=post_price)
assert "price (optional)" not in sent[0]["input"][0]["text"] and "dropped_prices" not in meta
assert all("price" not in l for a in got.values() for l in a["labels"]), got
os.environ["GEMINI_CLAIMS_PRICE"] = "1"
try:
    sent.clear()
    got, meta = gc.label_batch(items, post=post_price)
    assert "price (optional)" in sent[0]["input"][0]["text"]
    p1 = {l["symbol"]: l for l in got["p1"]["labels"]}
    assert p1["NVDA"]["price"] == 182.5 and p1["NVDA"]["price_kind"] == "entry"
    assert "price" not in p1["TSLA"] and p1["TSLA"]["stance"] == "sell"       # 300 is not in the text: dropped, label kept
    assert "price" not in got["p2"]["labels"][0]                               # 400 only in REPLYING TO: not the author's
    p3 = {l["symbol"]: l for l in got["p3"]["labels"]}
    assert p3["MU"]["price"] == 1250 and "price" not in p3["QQQ"]             # "1,250" vs 1250 matched; bad kind ignored
    assert meta["dropped_prices"] == 2, meta
    assert gc.main(["--set", "forum_test", "--out", os.path.join(tempfile.mkdtemp(), "r.json")]) == 2   # frozen: refused
finally:
    os.environ.pop("GEMINI_CLAIMS_PRICE", None)
_wf = (Path(__file__).resolve().parents[1] / ".github/workflows/gemini-claims.yml").read_text(encoding="utf-8")
assert "GEMINI_CLAIMS_PRICE: ${{ inputs.price == '1' && '1' || '' }}" in _wf and "-price" in _wf
print("PASS price field: off by default; on -> only prices found in the author's own text, frozen sets refused")

# resume: answered posts are kept, 'unavailable' ones retried, a different set or version is ignored
assert gc.MODELS[0] == "gemini-3.5-flash"
d = tempfile.mkdtemp()
gc.load_set = lambda which: [{"item_id": i, "source": "A", "title": "t", "text": "x"} for i in ("p1", "p2", "p3")]
called = []
gc.label_post = lambda title, text: (called.append(1) or ({"labels": [], "ambiguous": False, "note": None, "reply_role": None},
                                                         {"model": "gemini-3.5-flash", "dropped_labels": 0}))
prev = Path(d) / "prev.json"
prev.write_text(json.dumps({"version": gc.VERSION, "set": "test", "answers": {
    "p1": {"labels": [{"symbol": "NBIS", "stance": "buy"}], "note": None},
    "p2": {"labels": [], "note": "unavailable"}}}))
out = Path(d) / "out.json"
assert gc.main(["--set", "test", "--resume", str(prev), "--out", str(out)]) == 0
r = json.loads(out.read_text())
assert len(called) == 2 and r["meta"]["resumed"] == 1 and r["answered"] == 3 and r["complete"], r
assert r["answers"]["p1"]["labels"][0]["symbol"] == "NBIS" and r["gold"] == "claims_gold_test_v5.jsonl"
called.clear()
prev.write_text(json.dumps({"version": "gemini-claims-0.1", "set": "test", "answers": {"p1": {"labels": [], "note": None}}}))
gc.main(["--set", "test", "--resume", str(prev), "--out", str(out)])
assert len(called) == 3, "an older version must not be resumed"
called.clear()
gc.main(["--set", "dev", "--resume", str(out), "--out", str(Path(d) / "dev.json")])
assert len(called) == 3, "a report of another set must not be resumed"
print("PASS resume keeps answered posts, retries unavailable, ignores other set/version")

# forum test v1 (frozen 2026-11-16): the loader rebuilds all 150 utterances from the public feed, the same text the
# three labellers saw; the gold carries labels and ids only and covers exactly the seeded sample
fg = [json.loads(x) for x in (gc.GOLD / gc.GOLD_FILES["forum_test"]).read_text(encoding="utf-8").splitlines() if x.strip()]
smp = json.loads((gc.ROOT / "research" / "forum" / "claims_gold_forum_test_v1_sample.json").read_text(encoding="utf-8"))
assert {g["post_id"] for g in fg} == {x["post_id"] for x in smp["items"]} and len(fg) == 150
assert all(set(g) <= {"post_id", "owner_subset", "labels", "ambiguous", "provenance", "adjudication", "set", "guideline"} for g in fg)
ft = gc.load_forum_dev("forum_test")
assert len(ft) == 150 and all(x["text"] for x in ft) and "forum_test" in gc.FORUM_SETS
print("PASS forum test v1: loader rebuilds 150 utterances from the feed; gold is labels and ids only")

# quota window (Owner 2026-11-16): claims label right after the 08:00 UTC free-tier reset; video calls pause 08-12 UTC
wfc = (gc.ROOT / ".github" / "workflows" / "gemini-claims.yml").read_text(encoding="utf-8")
wfy = (gc.ROOT / ".github" / "workflows" / "youtube-forward-intake.yml").read_text(encoding="utf-8")
wfs = (gc.ROOT / ".github" / "workflows" / "gemini-shadow.yml").read_text(encoding="utf-8")
assert 'cron: "35 23 * * *"' in wfs and 'cron:' not in wfc and "for s in test forum_test" in wfc and "gemini-claims-${{ env.SET }}" in wfc
assert '"$h" -ge 8 ] && [ "$h" -lt 12' in wfy and "GEMINI_VIDEO_RUN_CAP: ${{ env.VIDEO_RUN_CAP || vars.GEMINI_VIDEO_RUN_CAP || '0' }}" in wfy   # Owner 11/21: forum first
print("PASS quota window: claims scheduled 08:05 UTC on the first unfinished test set; video Gemini calls paused 08-12 UTC")
assert "per-source breakdown" in wfc and 'g.get("source") or kind.get(k)' in wfc
print("PASS summary prints per-source (v5 A/C) and per-kind (forum reply/post) scores")

# option B (Owner 2026-11-16): union of ce-4 and Gemini labels, scored from a finished report without a Gemini call
import gemini_claims_union as gu
uu = gu.union({"p1": {"labels": [{"symbol": "NVDA", "stance": "buy"}]}}, {"p1": {"labels": [{"symbol": "AMD", "stance": "sell"}]}, "p2": {"labels": []}})
assert sorted(l["symbol"] for l in uu["p1"]["labels"]) == ["AMD", "NVDA"] and uu["p2"]["labels"] == []
assert "gemini_claims_union.py" in wfc and "no Gemini call" in wfc
print("PASS option B union: labels merged per post, wired after the labelling step")

# a spot check with another batch size is for the forum dev set only (frozen sets are measured once, as frozen)
try:
    gc.main(["--set", "forum_test", "--batch", "20"])
    raise AssertionError("frozen set must refuse --batch")
except SystemExit as e:
    assert e.code == 2
wfc = (Path(__file__).resolve().parents[1] / ".github/workflows/gemini-claims.yml").read_text(encoding="utf-8")
assert "env.TAG == ''" in wfc and "gemini-claims-${{ env.SET }}${{ env.TAG }}" in wfc
print("PASS spot check: --batch/--limit only on forum_dev, fresh run, own artifact")
assert "GEMINI_CLAIMS_TIMEOUT: ${{ inputs.batch != '' && '300' || '120' }}" in wfc
print("PASS spot check uses the 300 s read timeout")
# the next spot-check slice: --offset skips utterances, refused on frozen sets, own artifact name
try:
    gc.main(["--set", "test", "--offset", "160"])
    raise AssertionError("frozen set must refuse --offset")
except SystemExit as e:
    assert e.code == 2
assert "--offset $OFFSET" in wfc and "format('-o{0}', inputs.offset)" in wfc
print("PASS spot check: --offset selects the next slice on forum_dev only")


# Hard-case / verified-example set v1 (2026-12-02): dev material for the December self-improvement loop.
# Never contains a frozen-test post, never stores text (ids + labels only), every row comes from an audited batch.
_HC = Path(__file__).resolve().parents[1] / "research" / "understanding" / "hard_cases_v1.jsonl"
_hc = [json.loads(x) for x in _HC.read_text(encoding="utf-8").splitlines() if x.strip()]
_frozen = {json.loads(x)["post_id"] for x in (_HC.parents[1] / "forum" / "claims_gold_forum_test_v1.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()}
assert _hc and not [r for r in _hc if r["source_entry_key"] in _frozen], "frozen test posts must never become examples"
assert len({r["record_id"] for r in _hc}) == len(_hc)
_allowed = {"record_id", "source_entry_key", "kind", "error_type", "model_labels", "gold_labels", "gold_scope", "hint",
            "audited_by", "audit_batch", "set"}
assert all(set(r) == _allowed and r["set"] == "dev_hard_cases_v1" and r["kind"] in ("hard_case", "verified_example") for r in _hc)
assert all(r["error_type"] and r["hint"] for r in _hc if r["kind"] == "hard_case")
print(f"PASS hard-case set v1: {sum(r['kind'] == 'hard_case' for r in _hc)} hard cases, "
      f"{sum(r['kind'] == 'verified_example' for r in _hc)} verified examples, no frozen-test post, no text")

# v2 (W49 weekly audit, 2026-12-06): v1 unchanged as its prefix, plus the new audited batch; same guards, and no
# forum-dev post either. understanding_examples still reads v1 (hc-v1) until a shadow A/B promotes v2.
_HC2 = _HC.with_name("hard_cases_v2.jsonl")
_v1_lines = [x for x in _HC.read_text(encoding="utf-8").splitlines() if x.strip()]
_v2_lines = [x for x in _HC2.read_text(encoding="utf-8").splitlines() if x.strip()]
assert _v2_lines[:len(_v1_lines)] == _v1_lines, "v2 keeps v1 byte-for-byte as its prefix"
_new = [json.loads(x) for x in _v2_lines[len(_v1_lines):]]
_dev = {json.loads(x)["post_id"] for x in (_HC.parents[1] / "forum" / "claims_gold_forum_dev_v1.claude_first.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()}
assert _new and all(set(r) == _allowed and r["set"] == "dev_hard_cases_v2" and r["audit_batch"] == "2026-W49" for r in _new)
assert not [r for r in _new if r["source_entry_key"] in _frozen | _dev], "frozen-test / dev posts never become examples"
assert len({json.loads(x)["record_id"] for x in _v2_lines}) == len(_v2_lines)
assert all(r["error_type"] and r["hint"] for r in _new if r["kind"] == "hard_case")
print(f"PASS hard-case set v2: +{sum(r['kind'] == 'hard_case' for r in _new)} hard cases, "
      f"+{sum(r['kind'] == 'verified_example' for r in _new)} verified examples (W49), v1 unchanged")

# v3 (W51 weekly audit + Owner rulings 2026-12-14): v2 unchanged except the one row the Owner re-ruled (R10 on
# 528bf308..., gold -> no label, supersedes 2026-12-07), plus the W50 R9 case and the W51 audited batch; same guards.
_HC3 = _HC.with_name("hard_cases_v3.jsonl")
_v3_lines = [x for x in _HC3.read_text(encoding="utf-8").splitlines() if x.strip()]
_RERULED = "528bf308a9422ea3b6ec"
_same = [(a, b) for a, b in zip(_v2_lines, _v3_lines[:len(_v2_lines)]) if json.loads(a)["record_id"] != _RERULED]
assert len(_same) == len(_v2_lines) - 1 and all(a == b for a, b in _same), "v3 keeps v2 except the re-ruled row"
_rr = [json.loads(x) for x in _v3_lines if json.loads(x)["record_id"] == _RERULED]
assert len(_rr) == 1 and _rr[0]["gold_labels"] == [] and _rr[0]["audited_by"] == "owner" and "R10" in _rr[0]["hint"]
_new3 = [json.loads(x) for x in _v3_lines[len(_v2_lines):]]
assert _new3 and all(set(r) == _allowed and r["set"] == "dev_hard_cases_v3" and r["audit_batch"] in ("2026-W50", "2026-W51")
                     for r in _new3)
assert not [r for r in _new3 if r["source_entry_key"] in _frozen | _dev], "frozen-test / dev posts never become examples"
assert len({json.loads(x)["record_id"] for x in _v3_lines}) == len(_v3_lines)
assert all(r["error_type"] and r["hint"] for r in _new3 if r["kind"] == "hard_case")
assert [r["record_id"] for r in _new3 if r["audit_batch"] == "2026-W50"] == ["dccb4a11bcf27bac0911"]
print(f"PASS hard-case set v3: +{sum(r['kind'] == 'hard_case' for r in _new3)} hard cases, "
      f"+{sum(r['kind'] == 'verified_example' for r in _new3)} verified examples (W50 R9, W51), one Owner re-ruling")

# v4 (W52 weekly audit, seed 202652): v3 unchanged as its prefix, plus the W52 audited batch; same guards
_HC4 = _HC.with_name("hard_cases_v4.jsonl")
_v4_lines = [x for x in _HC4.read_text(encoding="utf-8").splitlines() if x.strip()]
assert _v4_lines[:len(_v3_lines)] == _v3_lines, "v4 keeps v3 unchanged as its prefix"
_new4 = [json.loads(x) for x in _v4_lines[len(_v3_lines):]]
assert _new4 and all(set(r) == _allowed and r["set"] == "dev_hard_cases_v4" and r["audit_batch"] == "2026-W52" for r in _new4)
assert not [r for r in _new4 if r["source_entry_key"] in _frozen | _dev], "frozen-test / dev posts never become examples"
assert len({json.loads(x)["record_id"] for x in _v4_lines}) == len(_v4_lines)
assert all(r["error_type"] and r["hint"] for r in _new4 if r["kind"] == "hard_case")
assert all(r["gold_labels"] and r["gold_labels"][0] in r["model_labels"] for r in _new4 if r["kind"] == "verified_example")
print(f"PASS hard-case set v4: +{sum(r['kind'] == 'hard_case' for r in _new4)} hard case, "
      f"+{sum(r['kind'] == 'verified_example' for r in _new4)} verified examples (W52)")

# December self-correction loop (Owner 2026-12-04): audited in-context examples, off by default
import understanding_examples as ue  # noqa: E402
_block, _meta = ue.build()
assert _block.startswith("EXAMPLES") and _meta["hard"] >= 1 and _meta["good"] >= 1 and len(_block) <= ue.MAX_CHARS
assert ue.build() == (_block, _meta), "deterministic"
_banned = ue._ids(ue.FROZEN) | ue._ids(ue.DEV)
_texts = ue._texts()
assert not any(_texts.get(p) and f"- TEXT: {_texts[p][:300]}\n" in _block for p in _banned), "frozen/dev posts never become examples"
_first = _block.split("- TEXT: ", 2)[1].split("\n  ")[0]
_b2, _m2 = ue.build(exclude_texts=[t for t in _texts.values() if t[:300] == _first])
assert _first not in _b2 and _m2["dropped"]["in_batch"] >= 1, "an item being labelled is never its own example"
_seen = {}


class _R:
    status_code = 200

    def json(self):
        return {"outputs": [{"text": '{"answers": [{"id": "x1", "labels": []}]}'}]}


def _fake_post(url, json=None, timeout=None, headers=None):
    _seen["prompt"] = json["input"][0]["text"]
    return _R()


os.environ["GEMINI_API_KEY"] = os.environ.get("GEMINI_API_KEY") or "test-key"
os.environ.pop("GEMINI_CLAIMS_EXAMPLES", None)
_, _mm = gc.label_batch([{"id": "x1", "text": "FIXTURE 今天买了点 QQQ"}], post=_fake_post)
assert "EXAMPLES" not in _seen["prompt"] and _mm.get("examples") is None, "off by default"
os.environ["GEMINI_CLAIMS_EXAMPLES"] = "1"
_, _mm = gc.label_batch([{"id": "x1", "text": "FIXTURE 今天买了点 QQQ"}], post=_fake_post)
os.environ.pop("GEMINI_CLAIMS_EXAMPLES", None)
assert _seen["prompt"].index("EXAMPLES") < _seen["prompt"].index("ITEMS\n- id: x1") and _mm["examples"]["examples"] == "hc-v1"
print("PASS in-context examples hc-v1: off by default, no frozen/dev post, never its own example, deterministic")

# A/B arm (W49 gap 2): examples v2 by env, never on frozen sets; production default stays v1 / off
import importlib, os as _os
_os.environ["GEMINI_CLAIMS_EXAMPLES_FILE"] = "v2"
import understanding_examples as _ue
_ue = importlib.reload(_ue)
assert _ue.VERSION == "hc-v2" and _ue.HARD.name == "hard_cases_v2.jsonl" and _ue.HARD.exists()
_blk, _meta = _ue.build()
assert _blk and _meta, "v2 builds an examples block"
_os.environ.pop("GEMINI_CLAIMS_EXAMPLES_FILE")
_ue = importlib.reload(_ue)
assert _ue.VERSION == "hc-v1" and _ue.HARD.name == "hard_cases_v1.jsonl"
_os.environ["GEMINI_CLAIMS_EXAMPLES"] = "1"
assert gc.main(["--set", "forum_test"]) == 2 and gc.main(["--set", "test"]) == 2, "frozen sets refuse an A/B arm"
_os.environ.pop("GEMINI_CLAIMS_EXAMPLES")
_wfc = (Path(__file__).resolve().parents[1] / ".github" / "workflows" / "gemini-claims.yml").read_text(encoding="utf-8")
assert "format('-ex{0}', inputs.examples)" in _wfc and "GEMINI_CLAIMS_EXAMPLES_FILE: ${{ inputs.examples || 'v1' }}" in _wfc
print("PASS A/B arm: examples v1/v2 by input, own artifact tag, frozen sets refused, production unchanged")
# A/B arm (Owner rulings R6-R10, 2026-12-14): reading rules by input, off by default, never on frozen sets
os.environ.pop("GEMINI_CLAIMS_RULES", None)
_, _ = gc.label_batch([{"id": "x1", "text": "FIXTURE 今天买了点 QQQ"}], post=_fake_post)
assert "R9" not in _seen["prompt"] and not gc.rules_on(), "rules arm off by default: production prompt unchanged"
os.environ["GEMINI_CLAIMS_RULES"] = "r10"
_, _ = gc.label_batch([{"id": "x1", "text": "FIXTURE 今天买了点 QQQ"}], post=_fake_post)
assert _seen["prompt"].index("R6") < _seen["prompt"].index("R10") < _seen["prompt"].index("ITEMS\n- id: x1")
assert gc.main(["--set", "forum_test"]) == 2 and gc.main(["--set", "test"]) == 2, "frozen sets refuse the rules arm"
os.environ.pop("GEMINI_CLAIMS_RULES")
assert "rules:" in _wfc and "GEMINI_CLAIMS_RULES: ${{ inputs.rules == 'r10' && 'r10' || '' }}" in _wfc
assert "${{ inputs.rules == 'r10' && '-r10' || '' }}" in _wfc, "the rules arm keeps its own artifact tag"
os.environ["GEMINI_CLAIMS_EXAMPLES_FILE"] = "v3"
_ue = importlib.reload(_ue)
assert _ue.VERSION == "hc-v3" and _ue.HARD.exists() and _ue.build()[0], "examples v3 builds a block"
os.environ.pop("GEMINI_CLAIMS_EXAMPLES_FILE")
_ue = importlib.reload(_ue)
print("PASS A/B arm: R6-R10 rules by input, off by default, frozen sets refused; examples v3 available")
# A/B arm (Owner 2026-12-23): pinned model, no fallback to another model, frozen sets refused, served model + HTTP in report
assert gc.PIN == "" and gc.MODELS == ["gemini-3.5-flash", "gemini-3.8-flash"], "production order unchanged by default"
os.environ["GEMINI_CLAIMS_PIN_MODEL"] = "gemini-3.8-flash"
_gp = importlib.reload(gc)
_gp.PAUSE = _gp.RETRY_WAIT = _gp.RATE_WAIT = 0
_asked = []


class _R:
    def __init__(self, code):
        self.status_code = code

    def json(self):
        return {"model": "served-x", "outputs": [{"text": '{"answers": []}'}]}


def _busy_then_ok(url, json=None, timeout=None, headers=None):
    _asked.append(json["model"])
    return _R(503 if len(_asked) == 1 else 200)


_gp._budget = lambda n=0: {"calls": 0}
_h = {}
assert _gp._call(_busy_then_ok, {}, "p", _h)[1] == "gemini-3.8-flash" and _asked == ["gemini-3.8-flash"] * 2
assert _h == {"requests": 2, "failed": {"503": 1}}, _h
_asked.clear()
assert _gp._call(lambda *a, **k: (_asked.append(k["json"]["model"]), _R(503))[1], {}, "p")[0] is None
assert set(_asked) == {"gemini-3.8-flash"}, "all busy: unanswered, never another model"
assert _gp.main(["--set", "forum_test"]) == 2 and _gp.main(["--set", "test"]) == 2, "frozen sets refuse a pinned model"
_real_post = _gp.requests.post
_gp.requests.post = lambda url, **k: _R(200)
import tempfile as _tf
with _tf.TemporaryDirectory() as _d:
    assert _gp.main(["--set", "forum_dev", "--batch", "20", "--limit", "20", "--out", f"{_d}/r.json"]) == 0
    _rep = json.loads(Path(f"{_d}/r.json").read_text(encoding="utf-8"))
_gp.requests.post = _real_post
assert _rep["arm"] == {"model": "gemini-3.8-flash"} and _rep["meta"]["models_served"] == {"served-x": 1}, _rep["meta"]
assert _rep["meta"]["http"] == {"requests": 1, "failed": {}}, _rep["meta"]
os.environ.pop("GEMINI_CLAIMS_PIN_MODEL")
importlib.reload(gc)
assert "GEMINI_CLAIMS_PIN_MODEL: ${{ inputs.model }}" in _wfc and "format('-{0}', inputs.model)" in _wfc
print("PASS A/B arm: pinned model without fallback, frozen sets refused, served model and HTTP requests in the report")
