"""Owner image test: mocked network only."""
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ["DATA_DIR"] = tempfile.mkdtemp()
os.environ["GEMINI_API_KEY"] = "k"
import gemini_claims as gc  # noqa: E402
import owner_image_test as t  # noqa: E402

gc.PAUSE = gc.RETRY_WAIT = gc.RATE_WAIT = 0

items, gold = t.load_sample(), t.load_gold()
assert len(items) == 20 and len(gold) == 20 and {i["n"] for i in items} == set(gold)
assert json.loads(t.SAMPLE.read_text())["seed"] == 20261202
assert all(g["blind_to_gemini"] for g in gold.values())
assert t.title_of({"referenced_in": ["cfzh_topics/20261123_126484_bogbog_图显NVDA的两次买入：.md"]}) == "bogbog 图显NVDA的两次买入："


class R:
    def __init__(self, status, payload=None):
        self.status_code, self._p = status, payload

    def json(self):
        return self._p


def reply(obj):
    return R(200, {"outputs": [{"type": "text", "text": "```json\n" + json.dumps(obj) + "\n```"}]})


sent = []


def post(url, json=None, timeout=None, headers=None):
    sent.append(json)
    return reply({"has_investment_info": True, "tickers": [{"symbol": "$nvda", "action": "BUY", "prices": ["$156.20", "128.88"]}]})


ans, meta = t.call(b"\x89PNG", "image/png", "图显NVDA的两次买入", post=post)
assert meta["status"] == 200 and ans["tickers"][0] == {"symbol": "NVDA", "action": "buy", "prices": [156.2, 128.88]}
assert sent[0]["input"][0]["type"] == "image" and sent[0]["input"][0]["mime_type"] == "image/png"

# scoring: image 8 (NVDA buy at 156.2 / 128.88) correct; a missing price or wrong action is not
g8 = gold[8]
assert t.score_one(ans, g8)["correct"]
assert not t.score_one({**ans, "tickers": [{"symbol": "NVDA", "action": "none", "prices": [156.2, 128.88]}]}, g8)["correct"]
assert not t.score_one({**ans, "tickers": [{"symbol": "NVDA", "action": "buy", "prices": [156.2]}]}, g8)["correct"]
# a non-investment image: optional symbols tolerated, others are extra
no = {"has_investment_info": False, "tickers": [], "note": ""}
assert t.score_one(no, gold[5])["correct"] and t.score_one({**no, "tickers": [{"symbol": "NVDA", "action": "none", "prices": []}]}, gold[1])["correct"]
assert not t.score_one({**no, "tickers": [{"symbol": "AAPL", "action": "none", "prices": []}]}, gold[5])["correct"]
# alias + 0.5% price tolerance
assert t.score_one({"has_investment_info": True, "tickers": [{"symbol": "SK hynix", "action": "buy", "prices": []},
                    {"symbol": "AVGO", "action": "buy", "prices": []}]}, gold[2])["correct"]
assert t._price_hit(131.11, [131.5]) and not t._price_hit(131.11, [133.0])

# gate needs every image answered
s = t.score({"8": ans}, gold)["summary"]
assert s["answered"] == 1 and s["correct"] == 1 and not s["gate_pass"]

# a repeated 429 stops the run
try:
    t.call(b"x", "image/png", "", post=lambda *a, **k: R(429))
    raise AssertionError("expected quota")
except RuntimeError as e:
    assert str(e) == "quota"

# a busy server: one call per model (2 in all), never a second try on the same model
busy = []
ans_b, meta_b = t.call(b"x", "image/png", "", post=lambda *a, **k: busy.append(k["json"]["model"]) or R(503))
assert ans_b is None and meta_b["busy"] and len(busy) == len(gc.MODELS) and len(set(busy)) == len(busy)

# resume: earlier answers are kept, only the missing images are sent
d = Path(tempfile.mkdtemp())
(d / "prev.json").write_text(json.dumps({"run_at": "r1", "answers": {"5": no}, "meta": {"5": {"status": 200}, "6": {"status": "quota"}}}))
calls = []
t.image_bytes = lambda it, get=None: b"\x89PNG"
t.call = lambda img, mime, title, post=None: (calls.append(title) or (no, {"model": "m", "status": 200}))
assert t.main(["--resume", str(d / "prev.json"), "--out", str(d / "out.json"), "--limit", "2"]) == 0
rep = json.loads((d / "out.json").read_text())
assert len(calls) == 2 and set(rep["answers"]) == {"1", "2", "5"} and rep["runs"][0] == "r1"
assert rep["summary"]["answered"] == 3 and 5 not in rep["summary"]["pending"] and 6 in rep["summary"]["pending"]

# BUSY_STOP busy images in a row end the run
t.BUSY_WAIT, t.BUSY_STOP = 0, 2
seen = []
t.call = lambda img, mime, title, post=None: (seen.append(1) or (None, {"model": None, "status": 503, "busy": True}))
assert t.main(["--out", str(d / "busy.json")]) == 0 and len(seen) == 2
assert json.loads((d / "busy.json").read_text())["summary"]["answered"] == 0

# the report never holds image bytes or base64
src = Path(t.__file__).read_text(encoding="utf-8")
assert "write_bytes" not in src
print("test_owner_image_test OK")
