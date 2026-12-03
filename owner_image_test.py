#!/usr/bin/env python3
"""Owner image understanding test (Owner 2026-12-02: ~20 images, fixed seed, Gemini labels, Claude checks).

The 20 images are fixed in research/understanding/image_test_2026-12_sample.json (seed 20261202, drawn from
state/owner_image_index.jsonl). Claude labelled every image blind, before any Gemini answer
(research/understanding/image_test_2026-12_gold.jsonl). This script sends each image, with the title of the post that
refers to it, to Gemini (free tier, one call per image, shared daily budget with gemini_claims) and scores the answer.

Image bytes are read at runtime from the PRIVATE textpack repo and never written anywhere. The report holds labels,
counts and model meta only. Shadow test: nothing here feeds Daily, judgments, alerts or the brief.

Score per image (all four must hold for the image to count as correct):
  has_info   investment information yes/no matches
  tickers    every required symbol found; no symbol outside required + optional
  actions    the author's own action (buy / sell / none) matches for every required symbol
  prices     every key price found (within 0.5%)

  python owner_image_test.py --out diagnostics/image_test_2026-12.json [--limit 3]
  python owner_image_test.py --score-only diagnostics/image_test_2026-12.json   # re-score a report, no calls
  python owner_image_test.py --resume prev/image_test_2026-12.json   # keep earlier answers, call only the rest

Resume (12/2: the first run answered 6/20 before the free tier stopped): answers of an earlier report are kept and only
images without an answer are sent, so the free-tier quota of several days adds up to one 20-image measurement.
Busy server (12/3: 4 of 6 calls answered 503): a 5xx or timeout is tried once per model, never twice on the same model,
so a busy image costs at most 2 calls instead of 4; the run then waits BUSY_WAIT before the next image and stops after
BUSY_STOP busy images in a row (the rest of the day's quota is kept for the next run).
Each image prints one log line (n, status, model, correct): numbers and labels only, never image content.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

import gemini_claims as gc

ROOT = Path(__file__).resolve().parent
SAMPLE = ROOT / "research" / "understanding" / "image_test_2026-12_sample.json"
GOLD = ROOT / "research" / "understanding" / "image_test_2026-12_gold.jsonl"
VERSION = "owner-image-test-0.1"
GATE = 0.90
BUSY_WAIT = float(os.getenv("IMAGE_TEST_BUSY_WAIT", "180"))     # seconds after a busy (5xx / timeout) image
BUSY_STOP = int(os.getenv("IMAGE_TEST_BUSY_STOP", "4"))         # busy images in a row before the run stops
MIME = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "webp": "image/webp", "gif": "image/gif"}
ACTIONS = {"buy", "sell", "none"}
ALIASES = {"SK HYNIX": "SKHYNIX", "SK-HYNIX": "SKHYNIX", "HXSCL": "SKHYNIX", "HXSCF": "SKHYNIX", "000660": "SKHYNIX",
           "000660.KS": "SKHYNIX", "^VIX": "VIX", "$VIX": "VIX", "BRK.B": "BRK-B"}

PROMPT = """You read ONE image posted in a Chinese investment forum. The post title is context only: {title}

Return ONLY JSON:
{"has_investment_info": true|false,
 "tickers": [{"symbol": "...", "action": "buy|sell|none", "prices": [number, ...]}],
 "note": "one short sentence"}

Rules:
- has_investment_info = true only if the image itself shows market information: a price chart, quotes, an index or
  indicator, earnings numbers, a trade/order/position screen, or investment news naming a listed company.
  Photos, memes, food, landscapes and objects are false, even when a famous CEO or a logo appears.
- tickers: US exchange symbols (or the index name, e.g. VIX) of the instruments the image is about. Use the title
  only to name the instrument of an unlabeled chart. Use the company's own symbol (Broadcom = AVGO, Nebius = NBIS,
  SK hynix = SKHYNIX). Empty list when has_investment_info is false.
- action: the AUTHOR's own trade shown in the image: "buy" for a buy order / purchase history / marked buy points the
  title calls the author's buys, "sell" likewise, otherwise "none". News, analyst views and charts alone are "none".
- prices: the instrument's price numbers shown in the image (last/current price, marked trade prices). Not EPS,
  revenue, percentages, volume, indicator values or axis ticks.
"""


def load_sample() -> list[dict]:
    return json.loads(SAMPLE.read_text(encoding="utf-8"))["items"]


def load_gold() -> dict[int, dict]:
    return {g["n"]: g for g in (json.loads(x) for x in GOLD.read_text(encoding="utf-8").splitlines() if x.strip())}


def title_of(item: dict) -> str:
    name = item["referenced_in"][0].rsplit("/", 1)[-1].removesuffix(".md")
    parts = name.split("_", 2)                       # 20261123_126484_<authors>_<title> -> "<authors> <title>"
    return (parts[2] if len(parts) == 3 else name).replace("_", " ")


def image_bytes(item: dict, get=None) -> bytes | None:
    """From the private textpack at runtime (never written to disk or to the report)."""
    token, repo = os.getenv("TEXTPACK_TOKEN", ""), os.getenv("TEXTPACK_REPO", "")
    local = os.getenv("TEXTPACK_DIR")                 # optional local checkout, for a run outside Actions
    if local:
        p = Path(local) / item["textpack_path"]
        return p.read_bytes() if p.exists() else None
    if not token or not repo:
        return None
    get = get or requests.get
    r = get(f"https://api.github.com/repos/{repo}/contents/{item['textpack_path']}",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github.raw+json"}, timeout=60)
    return r.content if r.status_code == 200 else None


def norm_symbol(s) -> str:
    s = str(s or "").strip().upper().lstrip("$")
    return ALIASES.get(s, s)


def clean(parsed) -> dict:
    """Schema check; anything unusable becomes an empty, explicit answer."""
    if not isinstance(parsed, dict):
        return {"has_investment_info": None, "tickers": [], "note": "unparsable"}
    out = []
    for t in parsed.get("tickers") or []:
        if not isinstance(t, dict) or not t.get("symbol"):
            continue
        act = str(t.get("action") or "none").lower()
        prices = []
        for p in t.get("prices") or []:
            try:
                prices.append(float(str(p).replace("$", "").replace(",", "")))
            except ValueError:
                pass
        out.append({"symbol": norm_symbol(t["symbol"]), "action": act if act in ACTIONS else "none", "prices": prices})
    hi = parsed.get("has_investment_info")
    return {"has_investment_info": hi if isinstance(hi, bool) else None, "tickers": out,
            "note": str(parsed.get("note") or "")[:200]}


def call(img: bytes, mime: str, title: str, post=None):
    """One image, each model in turn; a busy answer retried once; a repeated 429 raises RuntimeError('quota')."""
    post = post or requests.post
    headers = {"x-goog-api-key": os.environ["GEMINI_API_KEY"].strip(), "Content-Type": "application/json",
               "User-Agent": "MyAlphaView-image-test/0.1"}
    body_input = [{"type": "image", "data": base64.b64encode(img).decode(), "mime_type": mime},
                  {"type": "text", "text": PROMPT.replace("{title}", title)}]
    last, rate_waited = None, False
    for i, model in enumerate(gc.MODELS):
        if i:
            time.sleep(gc.PAUSE)
        attempt = 0
        while attempt < 2:
            gc._budget(1)
            try:
                r = post(gc.ENDPOINT, json={"model": model, "input": body_input}, timeout=gc.TIMEOUT, headers=headers)
            except requests.RequestException as e:
                last = type(e).__name__
            else:
                last = r.status_code
                if r.status_code == 200:
                    raw = r.json()
                    return clean(gc._extract_json(raw)), {"model": model, "status": 200, "usage": gc.usage(raw)}
                if r.status_code == 429:
                    if rate_waited:
                        raise RuntimeError("quota")
                    rate_waited = True
                    time.sleep(gc.RATE_WAIT)
                    continue
                if r.status_code < 500:
                    break
            break                                   # 5xx / timeout: next model, no second try on this one
    return None, {"model": None, "status": last, "busy": not isinstance(last, int) or last >= 500}


def _price_hit(want: float, got: list[float]) -> bool:
    return any(abs(g - want) <= 0.005 * want for g in got)


def score_one(ans: dict | None, g: dict) -> dict:
    if not ans:
        return {"answered": False, "correct": False}
    req = {norm_symbol(k): v for k, v in g["tickers"].items()}
    allowed = set(req) | {norm_symbol(s) for s in g.get("optional", [])}
    got = {}
    for t in ans["tickers"]:
        got.setdefault(norm_symbol(t["symbol"]), t)
    prices = [p for t in ans["tickers"] for p in t["prices"]]
    f = {
        "has_info": ans["has_investment_info"] is g["has_info"],
        "tickers": set(req) <= set(got) and set(got) <= allowed,
        "actions": all(s in got and got[s]["action"] == a for s, a in req.items()),
        "prices": all(_price_hit(p, prices) for p in g["key_prices"]),
    }
    return {"answered": True, **f, "correct": all(f.values()),
            "missing": sorted(set(req) - set(got)), "extra": sorted(set(got) - allowed)}


def score(answers: dict, gold: dict[int, dict]) -> dict:
    rows = {n: score_one(answers.get(str(n)), g) for n, g in sorted(gold.items())}
    ans = [r for r in rows.values() if r["answered"]]
    out = {"images": len(gold), "answered": len(ans), "correct": sum(r["correct"] for r in ans)}
    for k in ("has_info", "tickers", "actions", "prices"):
        out[k] = f"{sum(r[k] for r in ans)}/{len(ans)}"
    out["accuracy"] = round(out["correct"] / len(gold), 4) if gold else 0.0
    out["gate"] = GATE
    out["gate_pass"] = len(ans) == len(gold) and out["accuracy"] >= GATE
    return {"summary": out, "per_image": rows}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="diagnostics/image_test_2026-12.json")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--score-only", default="")
    ap.add_argument("--resume", default="", help="earlier report: keep its answers, call only the missing images")
    a = ap.parse_args(argv)
    gold = load_gold()
    if a.score_only:
        rep = json.loads(Path(a.score_only).read_text(encoding="utf-8"))
        rep.update(score(rep["answers"], gold))
        Path(a.score_only).write_text(json.dumps(rep, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        print(json.dumps(rep["summary"], ensure_ascii=False))
        return 0
    answers, meta, runs = {}, {}, []
    if a.resume and Path(a.resume).exists():
        prev = json.loads(Path(a.resume).read_text(encoding="utf-8"))
        answers = dict(prev.get("answers") or {})
        meta = {n: m for n, m in (prev.get("meta") or {}).items() if n in answers}
        runs = list(prev.get("runs") or [prev.get("run_at")])
        print(f"resume: {len(answers)} answers kept from {a.resume}")
    items = [it for it in load_sample() if str(it["n"]) not in answers][: a.limit or None]
    busy_run = 0
    for it in items:
        img = image_bytes(it)
        if img is None:
            meta[str(it["n"])] = {"status": "image_unavailable"}
            continue
        try:
            ans, m = call(img, MIME.get(it["ext"], "image/png"), title_of(it))
        except RuntimeError:
            meta[str(it["n"])] = {"status": "quota"}
            print(f"image {it['n']}: quota stop")
            break
        meta[str(it["n"])] = m
        if ans is not None:
            answers[str(it["n"])] = ans
        ok = score_one(ans, gold[it["n"]])["correct"] if ans is not None else None
        print(f"image {it['n']}: status={m.get('status')} model={m.get('model')} correct={ok}")
        if m.get("busy"):
            busy_run += 1
            if busy_run >= BUSY_STOP:
                print(f"busy stop: {busy_run} busy images in a row, quota kept for the next run")
                break
            time.sleep(BUSY_WAIT)
            continue
        busy_run = 0
        time.sleep(gc.PAUSE)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    rep = {"version": VERSION, "run_at": now, "runs": [r for r in runs if r] + [now],
           "production_use": False, "models": gc.MODELS, "answers": answers, "meta": meta}
    rep.update(score(answers, gold))
    rep["summary"]["pending"] = sorted(n for n in gold if str(n) not in answers)
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    Path(a.out).write_text(json.dumps(rep, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(json.dumps(rep["summary"], ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
