"""Owner image daily shadow: mocked network only."""
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ["DATA_DIR"] = tempfile.mkdtemp()
os.environ["GEMINI_API_KEY"] = "k"
import gemini_claims as gc  # noqa: E402
import owner_image_shadow as s  # noqa: E402
import owner_image_test as t  # noqa: E402

gc.PAUSE = gc.RETRY_WAIT = gc.RATE_WAIT = 0
s.BUSY_WAIT = 0


class R:
    def __init__(self, status, payload=None):
        self.status_code, self._p = status, payload

    def json(self):
        return self._p


def ok(*a, **kw):
    return R(200, {"outputs": [{"type": "text", "text": json.dumps(
        {"has_investment_info": True, "tickers": [{"symbol": "nvda", "action": "buy", "prices": ["156.2"]}], "note": "x"})}]})


def row(i, day="2026-12-0"):
    return {"sha256": f"{i:064x}", "ext": "png", "textpack": "stored", "textpack_path": f"p/{i}.png",
            "indexed_at": f"{day}{i % 9 + 1}T00:00:00+00:00",
            "referenced_in": [f"cfzh_topics/2026120{i % 9 + 1}_1_bogbog_t{i}.md"]}


index = [row(i) for i in range(1, 9)]
img = lambda it: b"img"  # noqa: E731

# budget is a hard cap on HTTP calls; newest first; production_use=false; ids/labels only
rows, daily = s.run(index, set(), set(), max_calls=3, post=ok, get_image=img)
assert len(rows) == 3 and daily["calls"] == 3 and daily["stop"] == "budget", daily
assert [r["sha256"] for r in rows] == [f"{i:064x}" for i in (8, 7, 6)]
assert all(r["production_use"] is False for r in rows) and daily["production_use"] is False
assert rows[0]["labels"]["tickers"] == [{"symbol": "NVDA", "action": "buy", "prices": [156.2]}]
assert "img" not in json.dumps(rows) and daily["remaining"] == 5

# done images and the 20 test images are skipped; images not in the textpack are skipped
done = {f"{i:064x}" for i in (8, 7)}
tests = {f"{6:064x}"}
index2 = index + [dict(row(9), textpack="missing")]
q = s.todo(index2, done, tests)
assert [r["sha256"] for r in q] == [f"{i:064x}" for i in (5, 4, 3, 2, 1)]
assert {it["sha256"] for it in t.load_sample()} and len(t.load_sample()) == 20

# busy server: each model tried once, stops after BUSY_STOP busy images and never exceeds the budget
n = {"c": 0}


def busy(*a, **kw):
    n["c"] += 1
    return R(503)


rows, daily = s.run(index, set(), set(), max_calls=5, post=busy, get_image=img)
assert rows == [] and daily["stop"] == "busy" and daily["busy"] == 2 and n["c"] == 4 <= 5, daily
rows, daily = s.run(index, set(), set(), max_calls=3, post=busy, get_image=img)
assert daily["calls"] == 3 and daily["stop"] == "budget", daily

# quota (429 twice) stops the run
rows, daily = s.run(index, set(), set(), max_calls=5, post=lambda *a, **k: R(429), get_image=img)
assert rows == [] and daily["stop"] == "quota" and daily["calls"] == 2, daily

# max_calls=0 is the one-setting rollback: no call at all
rows, daily = s.run(index, set(), set(), max_calls=0, post=ok, get_image=img)
assert rows == [] and daily["calls"] == 0 and daily["stop"] == "budget"

print("owner image shadow tests OK")

# Owner 2026-12-17: per-run cap 8 (was 5), never past the Pacific day's total minus the learning loop's reserve
assert s.MAX_CALLS == 8 and s.DAY_TOTAL == 20 and s.LOOP_RESERVE == 3
assert s.day_budget(8, 2) == 8          # backlog done: text shadow ~2 calls -> images get the full 8
assert s.day_budget(8, 10) == 7         # text backlog still running: 20 - 3 - 10
assert s.day_budget(8, 14) == 3 and s.day_budget(8, 17) == 0 and s.day_budget(8, 25) == 0
assert s.day_budget(0, 0) == 0          # IMAGE_SHADOW_MAX_CALLS=0 rollback still wins
print("PASS image shadow budget: 8 per run, capped by what is left of the Pacific quota day")
