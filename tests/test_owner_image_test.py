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

# the report never holds image bytes or base64
src = Path(t.__file__).read_text(encoding="utf-8")
assert "write_bytes" not in src
print("test_owner_image_test OK")
