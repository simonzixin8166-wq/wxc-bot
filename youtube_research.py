#!/usr/bin/env python3
"""YouTube research-source collector for MyAlpha.

Design:
- metadata/transcript only; never downloads video/audio;
- first run establishes a seen-video baseline and publishes diagnostics only;
- after baseline, new videos are discovered immediately but are admitted to
  research_feed only when enough learning text is available;
- content-insufficient videos remain in a persistent pending queue and are
  retried on later research runs; metadata-only never enters formal evidence;
- stores only a bounded excerpt, not full copyrighted transcripts.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
import os
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Any

import requests
import research_feed as rf
import transcript_router as tr

DATA_DIR=Path(os.getenv("DATA_DIR","state"))
SEEN_PATH=DATA_DIR/"seen_youtube.json"
STATUS_PATH=DATA_DIR/"youtube_source_status.json"
PENDING_PATH=DATA_DIR/"pending_youtube.json"
DISCOVERY_STATE_PATH=DATA_DIR/"youtube_discovery_state.json"
HISTORICAL_BACKLOG_PATH=DATA_DIR/"youtube_historical_backlog.json"
HISTORICAL_ARCHIVE_PATH=DATA_DIR/"youtube_learning_archive.json"
MAX_LIST_PER_CHANNEL=10
MAX_DISCOVERY_SCAN=int(os.getenv("YOUTUBE_MAX_DISCOVERY_SCAN","200"))
MAX_CONTENT_WORK_PER_RUN=max(1,int(os.getenv("YOUTUBE_CONTENT_WORK_PER_RUN","6")))
MAX_TRANSCRIPT_CHARS=12000
MAX_EXCERPT=360

CHANNELS=[
    {"handle":"@RhinoFinance","author":"RhinoFinance / 视野环球财经","role":"rule_supply"},
    {"handle":"@老李玩钱","author":"老李玩钱","role":"rule_supply"},
    {"handle":"@AndreiJikh","author":"Andrei Jikh","role":"market_context"},
]

RECENT_DAYS=int(os.getenv("YOUTUBE_RECENT_DAYS","7"))
# Owner 2026-12-02 (option A): while Gemini video calls are paused, a pending video whose transcript has failed
# RETRY_CAP times stops being re-requested from the third-party transcript site. The record stays in pending
# (nothing deleted); it becomes eligible again as soon as GEMINI_VIDEO_RUN_CAP > 0.
RETRY_CAP=int(os.getenv("YOUTUBE_PENDING_RETRY_CAP","10"))


def _retry_capped(prior:dict|None, video_run_cap:int|None=None)->bool:
    if not prior:
        return False
    cap=int(os.getenv("GEMINI_VIDEO_RUN_CAP","2")) if video_run_cap is None else video_run_cap
    return (cap<=0 and int(prior.get("retry_count") or 0)>=RETRY_CAP
            and str(prior.get("last_quality") or "Q5").upper() in {"Q5",""})


def _is_recent(published:str, now:datetime|None=None)->bool:
    """Published within RECENT_DAYS: these get the Gemini budget first; undated/older videos are backlog."""
    try:
        d=datetime.fromisoformat(str(published)[:10]).replace(tzinfo=timezone.utc)
    except ValueError:
        return False
    now=now or datetime.now(timezone.utc)
    return 0<=(now-d).days<=RECENT_DAYS


def _now():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00","Z")

def _read(path:Path,default):
    try:return json.loads(path.read_text(encoding="utf-8"))
    except Exception:return default

def _write(path:Path,value):
    path.parent.mkdir(parents=True,exist_ok=True)
    path.write_text(json.dumps(value,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")

def _video_id(entry:dict)->str:
    return str(entry.get("id") or entry.get("url") or "").strip()

def _canonical_video_url(video_id:str)->str:
    return f"https://www.youtube.com/watch?v={video_id}"

def _date(upload_date)->str:
    if isinstance(upload_date,(int,float)):
        try:
            return datetime.fromtimestamp(upload_date,timezone.utc).date().isoformat()
        except Exception:
            return ""
    s=str(upload_date or "")
    return f"{s[:4]}-{s[4:6]}-{s[6:8]}" if len(s)>=8 and s[:8].isdigit() else ""

def _entry_published(entry:dict)->str:
    return (
        str(entry.get("rss_published_at") or "")[:10]
        or _date(entry.get("upload_date"))
        or _date(entry.get("timestamp"))
        or _date(entry.get("release_timestamp"))
    )

def _entry_metadata(entry:dict)->dict:
    vid=_video_id(entry)
    return {
        "id":vid,
        "title":entry.get("title") or "",
        "webpage_url":entry.get("webpage_url") or _canonical_video_url(vid),
        "rss_published_at":entry.get("rss_published_at"),
        "upload_date":entry.get("upload_date"),
        "timestamp":entry.get("timestamp"),
        "release_timestamp":entry.get("release_timestamp"),
    }

RSS_STATUS:dict[str,str]={}
DATE_HOLD_HOURS=int(os.getenv("YOUTUBE_DATE_HOLD_HOURS","48"))
DATES_PATH=DATA_DIR/"youtube_published_dates.jsonl"


def _rss_entries(channel_id:str, get=None, attempts:int=2)->dict[str,dict]:
    """Channel RSS (publication dates). Failures are recorded in RSS_STATUS (SRC-01), never silent."""
    if not channel_id:
        return {}
    get=get or requests.get
    last="error"
    for i in range(max(1,attempts)):
        try:
            out=_rss_parse(get(
                f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}",
                timeout=15,
                headers={"User-Agent":"MyAlphaView/YouTubeResearch"},
            ))
            RSS_STATUS[channel_id]="ok" if out else "empty"
            return out
        except Exception as exc:
            last=f"error:{type(exc).__name__}"
            if i+1<attempts:
                time.sleep(2)
    RSS_STATUS[channel_id]=last
    print(f"::warning title=YouTube RSS::channel={channel_id} {last} (publication dates unavailable this run)")
    return {}


def _rss_parse(r)->dict[str,dict]:
    r.raise_for_status()
    root=ET.fromstring(r.text)
    ns={"atom":"http://www.w3.org/2005/Atom","yt":"http://www.youtube.com/xml/schemas/2015"}
    out={}
    for e in root.findall("atom:entry",ns):
        vid=e.findtext("yt:videoId",default="",namespaces=ns)
        if not vid:continue
        out[vid]={
            "rss_published_at":e.findtext("atom:published",default="",namespaces=ns),
            "rss_updated_at":e.findtext("atom:updated",default="",namespaces=ns),
            "rss_title":e.findtext("atom:title",default="",namespaces=ns),
        }
    return out

def default_list_channel(channel_url:str, limit:int=MAX_LIST_PER_CHANNEL)->list[dict]:
    import yt_dlp
    opts={
        "quiet":True,"no_warnings":True,"skip_download":True,
        "extract_flat":"in_playlist","playlistend":max(1,int(limit)),
        "ignoreerrors":True,"socket_timeout":15,"retries":1,"extractor_retries":1,
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        info=ydl.extract_info(channel_url,download=False) or {}
    channel_id=str(info.get("channel_id") or info.get("uploader_id") or "")
    rss=_rss_entries(channel_id)
    rows=[]
    for x in (info.get("entries") or []):
        if not isinstance(x,dict):continue
        row=dict(x)
        if channel_id and not row.get("channel_id"):row["channel_id"]=channel_id
        rid=_video_id(row)
        if rid in rss:row.update(rss[rid])
        row["rss_status"]=RSS_STATUS.get(channel_id,"no_channel_id")
        rows.append(row)
    return rows

def _call_list_channel(fetcher, url:str, limit:int)->list[dict]:
    try:
        return list(fetcher(url,limit) or [])
    except TypeError:
        return list(fetcher(url) or [])

def default_video_metadata(video_url:str)->dict:
    import yt_dlp
    opts={"quiet":True,"no_warnings":True,"skip_download":True,"ignoreerrors":False}
    with yt_dlp.YoutubeDL(opts) as ydl:
        return ydl.extract_info(video_url,download=False) or {}

def youtube_official_transcript(video_id:str)->tuple[str,str]:
    try:
        from youtube_transcript_api import YouTubeTranscriptApi
        api=YouTubeTranscriptApi()
        fetched=api.fetch(video_id,languages=["zh-Hans","zh-Hant","zh","en"])
        parts=[]
        for item in fetched:
            text=getattr(item,"text",None)
            if text:parts.append(str(text))
        joined=" ".join(parts).strip()
        return joined[:MAX_TRANSCRIPT_CHARS],"youtube_transcript_api"
    except Exception as exc:
        return "",f"unavailable:{type(exc).__name__}"

def default_transcript(video_id:str,title:str="",author:str="")->dict:
    return tr.acquire(video_id,title,author,official_fetcher=youtube_official_transcript,allow_gemini=True)

def _owner_acquisition(sub:dict)->dict:
    """Acquisition built from an Owner /yt submission (no network, no Gemini call)."""
    lines=["[Owner 提交摘要 · 未核实] "+str(sub.get("excerpt") or "").strip()]
    for c in sub.get("claims") or []:
        tag=c.get("symbol") or c.get("context_symbol")
        lines.append(f"- [{tag}] {c.get('claim')}" if tag else f"- {c.get('claim')}")
    return {"text":"\n".join(lines),"status":"available","quality":"Q3","provider":"owner_telegram_summary",
            "provider_url":"","content_origin":"owner_supplied_summary","timestamp_evidence":False,
            "rule_candidate_allowed":False,"structured":sub}


def _owner_summaries()->dict:
    try:
        import owner_summary
        return owner_summary.by_video()
    except Exception:
        return {}


def _within_date_hold(prior:dict|None, now:datetime|None=None)->bool:
    """True while a video first discovered less than DATE_HOLD_HOURS ago is still waiting for its date."""
    first=str((prior or {}).get("first_discovered_at") or "")
    if not first:
        return True  # discovered in this very run
    try:
        t=datetime.fromisoformat(first.replace("Z","+00:00"))
    except ValueError:
        return False
    now=now or datetime.now(timezone.utc)
    return (now-t).total_seconds()<DATE_HOLD_HOURS*3600


def resolve_feed_dates(current_entries:dict, feed_records:list, path:Path|None=None, now:str|None=None)->list[dict]:
    """SRC-01: feed rows admitted without a publication date get an append-only date resolution record once a
    later RSS listing shows the date. The feed row itself is never rewritten and stays non-forward."""
    path=path or DATES_PATH
    have=set()
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:have.add(json.loads(line).get("video_id"))
            except ValueError:pass
    undated={}
    for row in feed_records:
        if row.get("source")!="youtube" or str(row.get("published_at") or "").strip():continue
        url=str(row.get("url") or "")
        vid=url.split("v=")[-1].split("&")[0] if "v=" in url else ""
        if vid:undated[vid]=row
    out=[]
    for vid,(ch,entry) in sorted(current_entries.items()):
        d=str(entry.get("rss_published_at") or "")
        if vid in undated and vid not in have and d[:10]:
            out.append({"video_id":vid,"published_at":d,"source":"youtube_rss","resolved_at":now or _now(),
                        "feed_row_id":undated[vid].get("id"),"author":ch.get("author"),
                        "forward_evidence_eligible":False,
                        "note":"date found after admission; the feed row stays timestamp-unknown backfill"})
    if out:
        path.parent.mkdir(parents=True,exist_ok=True)
        with path.open("a",encoding="utf-8") as fh:
            fh.writelines(json.dumps(x,ensure_ascii=False,sort_keys=True)+"\n" for x in out)
    return out


def _gemini_priority(kind:str):
    """Gemini budget priority for one acquisition (no-op if the module is unavailable)."""
    try:
        import gemini_video
        return gemini_video.priority(kind)
    except Exception:
        import contextlib
        return contextlib.nullcontext()


def _acq(fetcher,video_id,title,author):
    """Normalize injected legacy tuple fetchers and router dict results."""
    try:
        value=fetcher(video_id,title,author)
    except TypeError:
        value=fetcher(video_id)
    if isinstance(value,dict):
        out=dict(value)
        out.setdefault("text","")
        out.setdefault("status","metadata_only")
        out.setdefault("quality","Q5")
        out.setdefault("provider","metadata_only")
        out.setdefault("content_origin","metadata_only")
        out.setdefault("rule_candidate_allowed",False)
        out.setdefault("timestamp_evidence",False)
        out.setdefault("provider_url","")
        out.setdefault("chars",len(out.get("text") or ""))
        return out
    text,status=value if isinstance(value,tuple) and len(value)>=2 else ("","metadata_only")
    return {
        "text":text or "","status":status or "metadata_only",
        "quality":"Q1" if text else "Q5",
        "provider":"injected_test" if text else "metadata_only",
        "provider_url":"","content_origin":"test_transcript" if text else "metadata_only",
        "rule_candidate_allowed":bool(text),"timestamp_evidence":False,
        "chars":len(text or ""),
    }

def _key(author:str,url:str,published:str,title:str)->str:
    raw="|".join([author,url,published,title])
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:20]

def _content_ready(channel:dict, acquisition:dict)->bool:
    """Gate first admission by role and content quality.

    Rule-supply sources need Q1/Q2 text that is eligible for proposition/rule
    extraction. Market-context sources may enter with Q1-Q4 text, but Q3/Q4
    remain explicitly non-rule-eligible downstream.
    """
    quality=str(acquisition.get("quality") or "Q5").upper()
    has_text=bool((acquisition.get("text") or "").strip())
    if not has_text:
        return False
    if acquisition.get("content_origin")=="owner_supplied_summary":
        # Owner-pasted second-hand summary (NotebookLM etc.): learning-only Q3, claims unverified.
        return quality=="Q3" and bool(acquisition.get("structured"))
    if acquisition.get("content_origin")=="gemini_video_understanding":
        # YT-01 (Owner 10/22): admitted for learning as an experimental Q3 record for any role; it never
        # becomes rule-eligible here and its claims wait for the Owner's spot check.
        return quality=="Q3" and bool(acquisition.get("structured"))
    if channel.get("role")=="rule_supply":
        return quality in {"Q1","Q2"} and bool(acquisition.get("rule_candidate_allowed"))
    if channel.get("role")=="market_context":
        return quality in {"Q1","Q2","Q3","Q4"}
    return quality in {"Q1","Q2"}

def _date_only(value):
    s=str(value or "")
    return s[:10] if len(s)>=10 and s[4:5]=="-" and s[7:8]=="-" else ""

def _pending_is_historical(row:dict)->bool:
    """A video first discovered after its publication day is backfill, not Forward.

    It must leave the forward-pending queue and be learned through the explicit
    non-gating historical backlog. Unknown publication dates remain pending so
    we do not fabricate chronology.
    """
    published=_date_only(row.get("published_at"))
    discovered=_date_only(row.get("first_discovered_at"))
    return bool(published and discovered and published < discovered)

def _pending_record(channel:dict, meta:dict, acquisition:dict, prior:dict|None=None, error:str|None=None)->dict:
    prior=prior or {}
    now=_now()
    return {
        "video_id":str(meta.get("id") or prior.get("video_id") or ""),
        "handle":channel.get("handle") or prior.get("handle"),
        "author":channel.get("author") or prior.get("author"),
        "role":channel.get("role") or prior.get("role"),
        "title":str(meta.get("title") or prior.get("title") or ""),
        "url":str(meta.get("webpage_url") or prior.get("url") or ""),
        "published_at":_entry_published(meta) or prior.get("published_at") or "",
        "first_discovered_at":prior.get("first_discovered_at") or now,
        "last_checked_at":now,
        "retry_count":int(prior.get("retry_count") or 0)+1,
        "last_quality":acquisition.get("quality","Q5"),
        "last_provider":acquisition.get("provider","metadata_only"),
        "last_status":acquisition.get("status","metadata_only"),
        "last_error":error,
    }

def make_feed_row(channel:dict, meta:dict, acquisition:dict)->dict:
    vid=str(meta.get("id") or "")
    title=str(meta.get("title") or "").strip()
    url=str(meta.get("webpage_url") or _canonical_video_url(vid))
    published=_entry_published(meta)
    text=(acquisition.get("text") or "").strip()
    filtered_text,filter_meta=rf.filter_youtube_promotion_noise(text)
    joined=(title+"\n"+filtered_text).strip()
    if filtered_text and acquisition.get("rule_candidate_allowed"):
        learning=rf.extract_structured_learning(joined)
    else:
        # Q3/Q4/Q5 may still provide topic/symbol context, but must not fabricate
        # formal operations/rules from incomplete or secondary text.
        learning={
            "symbols":rf.detect_symbols(joined),
            "operations":[],
            "portfolio_rules":[],
            "lessons":[],
        }
    row={
        "id":hashlib.sha1(("youtube|"+channel["author"]+"|"+vid).encode("utf-8")).hexdigest()[:20],
        "source":"youtube",
        "source_kind":"video",
        "author":channel["author"],
        "published_at":published,
        "title":title,
        "url":url,
        "excerpt":text[:MAX_EXCERPT],
        "content_chars":len(text),
        "semantic_content_chars":len(filtered_text),
        "content_filtering":filter_meta,
        "images_count":0,
        "themes_hint":rf.detect_themes(joined),
        "symbols":learning["symbols"],
        "operations":learning["operations"],
        "portfolio_rules":learning["portfolio_rules"],
        "lessons":learning["lessons"],
        "method_signals":rf.extract_method_signals(joined),
        "captured_at":_now(),
        "source_role":channel["role"],
        "transcript_status":acquisition.get("status"),
        "content_quality":acquisition.get("quality","Q5"),
        "content_provider":acquisition.get("provider","metadata_only"),
        "content_provider_url":acquisition.get("provider_url",""),
        "content_origin":acquisition.get("content_origin","metadata_only"),
        "timestamp_evidence":bool(acquisition.get("timestamp_evidence")),
        "rule_candidate_allowed":bool(acquisition.get("rule_candidate_allowed")),
        "source_notice":"公开视频研究来源；仅保存短摘录与原视频链接。作者观点属于未验证假设，MyAlpha需独立验证后才可进入正式证据。",
    }
    st=acquisition.get("structured") or {}
    if acquisition.get("content_origin")=="owner_supplied_summary" and st:
        row["symbols"]=sorted(set(row["symbols"])|{c["symbol"] for c in st.get("claims") or [] if c.get("symbol")})
        row["claims"]=rf._claims(joined)
        row["claims_status"]="author_claim_unverified"
        row["video_claims"]=st.get("claims") or []
        row["owner_submission_ids"]=st.get("submission_ids") or []
        row["owner_summary_sha256"]=st.get("summary_sha256") or []
        row["evidence_mode"]="owner_supplied_summary"
        row["validation_status"]="pending_owner_spot_check"
        row["forward_evidence_eligible"]=False
        row["rule_candidate_allowed"]=False
        row["source_notice"]="Owner 通过 Telegram 提交的第三方摘要（如 NotebookLM），不是系统读取原片；观点未核实，抽查前不可作为规则或前向证据。"
    if acquisition.get("content_origin")=="gemini_video_understanding" and st:
        row["symbols"]=sorted(set(row["symbols"])|{s for s in (st.get("symbols") or []) if re.fullmatch(r"[A-Z][A-Z0-9.]{0,9}",str(s))})
        row["claims"]=rf._claims(joined)
        row["claims_status"]="experimental_unvalidated"
        row["video_claims"]=st.get("claims") or []
        row["video_claims_model"]=st.get("model")
        row["video_macro"]=st.get("macro") or []
        row["video_observed_title"]=str(st.get("observed_title") or "")[:200]
        row["validation_status"]="pending_owner_spot_check"
        row["forward_evidence_eligible"]=False
        row["source_notice"]="公开视频由 Gemini 读取原片（语音+画面）生成的结构化摘要；观点未验证、不可直接作为规则，等待 Owner 抽查原片核对。"
    return row

def _intake_health(pending_rows:list[dict], channel_status:list[dict])->dict:
    channel_errors=[x for x in channel_status if x.get("status")!="ok"]
    stuck_high_quality=[
        x for x in pending_rows
        if str(x.get("last_quality") or "").upper() in {"Q1","Q2"}
        and int(x.get("retry_count") or 0)>=2
    ]
    provider_waiting=[
        x for x in pending_rows
        if str(x.get("last_quality") or "").upper() in {"Q3","Q4","Q5",""}
    ]
    attention=bool(channel_errors or stuck_high_quality)
    return {
        "status":"attention" if attention else "ok",
        "channel_errors":len(channel_errors),
        "stuck_high_quality_pending":len(stuck_high_quality),
        "provider_waiting_pending":len(provider_waiting),
        "stuck_video_ids":[x.get("video_id") for x in stuck_high_quality if x.get("video_id")],
        "meaning":"Q1/Q2 text must not remain stuck in pending; Q3-Q5 may legitimately wait for better learning text.",
    }

def collect(
    list_channel:Callable[[str],list[dict]]=default_list_channel,
    video_metadata:Callable[[str],dict]=default_video_metadata,
    transcript_fetcher:Callable[[str],tuple[str,str]]=default_transcript,
)->dict:
    seen_doc=_read(SEEN_PATH,None)
    first_run=not isinstance(seen_doc,dict) or "video_ids" not in seen_doc
    seen=set((seen_doc or {}).get("video_ids") or [])
    discovery_state=_read(SEEN_PATH.parent/"youtube_discovery_state.json",{"version":1,"channels":{}})
    prior_channel_state=discovery_state.get("channels") or {}
    next_channel_state={}

    pending_doc=_read(PENDING_PATH,{"version":1,"records":[]})
    pending={
        str(x.get("video_id")):dict(x)
        for x in (pending_doc.get("records") or [])
        if x.get("video_id")
    }
    channels_by_handle={x["handle"]:x for x in CHANNELS}
    channels_by_author={x["author"]:x for x in CHANNELS}

    discovered=[]
    channel_status=[]
    current_entries={}
    for ch in CHANNELS:
        handle=ch["handle"]
        url=f"https://www.youtube.com/{handle}/videos"
        try:
            prior_state=prior_channel_state.get(handle) or {}
            prior_anchor=str(prior_state.get("anchor_video_id") or "")
            prior_complete=bool(prior_state.get("complete",True))
            prior_budget=int(prior_state.get("next_scan_limit") or MAX_LIST_PER_CHANNEL)
            # Legacy migration starts wider so the old global seen set can be
            # anchored without assuming latest-10 was complete.
            if not prior_state and not first_run:
                budget=min(MAX_DISCOVERY_SCAN,max(50,MAX_LIST_PER_CHANNEL))
            else:
                budget=MAX_LIST_PER_CHANNEL if prior_complete else min(MAX_DISCOVERY_SCAN,max(MAX_LIST_PER_CHANNEL,prior_budget))
            scan_attempts=[]
            while True:
                entries=_call_list_channel(list_channel,url,budget)
                ids=[_video_id(x) for x in entries if _video_id(x)]
                if not prior_anchor and not first_run:
                    prior_anchor=next((vid for vid in ids if vid in seen),"")
                anchor_found=bool(prior_anchor) and prior_anchor in set(ids)
                reached_end=len(entries)<budget
                # First-ever baseline may use channel end; every later scan
                # must prove continuity to the previous per-channel anchor.
                discovery_complete=bool(entries) and (
                    reached_end if first_run else anchor_found
                )
                scan_attempts.append({
                    "limit":budget,"listed":len(ids),
                    "anchor_found":anchor_found,"reached_end":reached_end,
                })
                if discovery_complete or budget>=MAX_DISCOVERY_SCAN:
                    break
                budget=min(MAX_DISCOVERY_SCAN,max(budget+1,budget*2))
            newest=entries[0] if entries else {}
            next_limit=MAX_LIST_PER_CHANNEL if discovery_complete else MAX_DISCOVERY_SCAN
            sample={
                "video_id":_video_id(newest) or None,
                "title":newest.get("title"),
                "url":_canonical_video_url(_video_id(newest)) if _video_id(newest) else None,
                "published_at":_entry_published(newest),
                "rss_status":newest.get("rss_status"),
                "flat_metadata_keys":sorted(
                    k for k in ("rss_published_at","upload_date","timestamp","release_timestamp","duration","channel_id")
                    if newest.get(k) is not None
                ),
            }
            # Discovery/status must stay lightweight. Transcript acquisition is
            # performed only for newly discovered or pending videos below.
            # Probing every channel latest here duplicated expensive provider
            # calls and could stall the whole post-close collection cycle.
            transcript_probe="deferred_to_worklist"
            sample["transcript_available"]=False
            sample["transcript_chars"]=0
            sample["content_quality"]="unknown_until_needed"
            sample["content_provider"]="not_probed"
            sample["rule_candidate_allowed"]=False

            channel_status.append({
                "handle":handle,"author":ch["author"],"role":ch["role"],
                "status":"ok" if discovery_complete else "partial",
                "listed_videos":len(ids),"scan_limit":budget,
                "scan_attempts":scan_attempts,
                "previous_anchor_video_id":prior_anchor or None,
                "anchor_found":anchor_found,"reached_end":reached_end,
                "discovery_complete":discovery_complete,
                "latest":sample,"transcript_probe":transcript_probe,
            })

            for e in entries:
                vid=_video_id(e)
                if vid:
                    current_entries[vid]=(ch,e)
                    if not first_run and vid not in seen:
                        discovered.append((ch,e))
            seen.update(ids)
            next_channel_state[handle]={
                "author":ch["author"],
                "anchor_video_id":(_video_id(newest) if discovery_complete and _video_id(newest) else prior_anchor or None),
                "previous_anchor_video_id":prior_anchor or None,
                "complete":discovery_complete,
                "last_scan_limit":budget,
                "scan_attempts":scan_attempts,
                "next_scan_limit":next_limit,
                "last_listed_count":len(ids),
                "updated_at":_now(),
            }
        except Exception as exc:
            prior_state=prior_channel_state.get(handle) or {}
            next_channel_state[handle]={
                **prior_state,
                "author":ch["author"],
                "complete":False,
                "next_scan_limit":min(MAX_DISCOVERY_SCAN,max(MAX_LIST_PER_CHANNEL,int(prior_state.get("next_scan_limit") or MAX_LIST_PER_CHANNEL)*2)),
                "updated_at":_now(),
                "last_error":f"{type(exc).__name__}: {exc}",
            }
            channel_status.append({
                "handle":handle,"author":ch["author"],"role":ch["role"],
                "status":"error","discovery_complete":False,
                "error":f"{type(exc).__name__}: {exc}",
            })

    # Persist discovery BEFORE any expensive per-video content acquisition.
    # If YouTube throttles transcript/metadata providers later in the run, the
    # discovered inventory and continuity proof still survive and every new
    # video is durably queued for a later bounded work batch.
    discovery_generated=_now()
    discovery_complete=all(
        bool(x.get("discovery_complete"))
        for x in channel_status if x.get("status")!="error"
    ) and not any(x.get("status")=="error" for x in channel_status)
    _write(SEEN_PATH.parent/"youtube_discovery_state.json",{
        "version":2,
        "updated_at":discovery_generated,
        "channels":next_channel_state,
        "complete":discovery_complete,
        "policy":"Discovery is persisted before content acquisition. Scan-until-prior-anchor proves continuity; content work is a persistent bounded backlog.",
    })
    _write(SEEN_PATH,{"version":1,"updated_at":discovery_generated,"video_ids":sorted(seen)})

    provisional_pending=dict(pending)
    for ch,entry in discovered:
        vid=_video_id(entry)
        if not vid or vid in provisional_pending:
            continue
        meta=_entry_metadata(entry)
        aq={"quality":"Q5","provider":"not_yet_probed","status":"discovered_pending","rule_candidate_allowed":False}
        provisional_pending[vid]=_pending_record(ch,meta,aq,None)
    historical_demoted=[]
    for vid,row in list(provisional_pending.items()):
        if _pending_is_historical(row):
            historical_demoted.append(vid)
            provisional_pending.pop(vid,None)
    pending=provisional_pending
    _write(PENDING_PATH,{
        "version":1,
        "updated_at":discovery_generated,
        "records":sorted(pending.values(),key=lambda x:(x.get("first_discovered_at") or "",x.get("video_id") or "")),
        "guardrail":"Every discovered video is durably queued before expensive content acquisition; batching never drops backlog.",
    })

    # Newly discovered videos plus unresolved pending videos form this run's
    # content-acquisition worklist. Pending rows are retried even after they
    # disappear from the latest channel window.
    work={}
    for vid,old in pending.items():
        fresh=current_entries.get(vid)
        ch=(fresh[0] if fresh else None) or channels_by_handle.get(old.get("handle")) or channels_by_author.get(old.get("author"))
        if not ch:
            continue
        if fresh:
            # Critical recovery path: a video may first be discovered before
            # yt-dlp/RSS exposes a publication timestamp. On later runs the
            # live channel listing can contain better metadata, so retry with
            # that fresh entry instead of the stale pending snapshot.
            entry=dict(fresh[1])
            entry.setdefault("id",vid)
            if not entry.get("title"):entry["title"]=old.get("title") or ""
            if not entry.get("webpage_url"):entry["webpage_url"]=old.get("url") or _canonical_video_url(vid)
            if not _entry_published(entry) and old.get("published_at"):
                entry["rss_published_at"]=old.get("published_at")
        else:
            entry={
                "id":vid,
                "title":old.get("title") or "",
                "webpage_url":old.get("url") or _canonical_video_url(vid),
                "rss_published_at":old.get("published_at") or "",
            }
        work[vid]=(ch,entry,old,True)
    for ch,entry in discovered:
        vid=_video_id(entry)
        work[vid]=(ch,entry,pending.get(vid),False)

    added=0
    appended=[]
    admitted_from_pending=0
    rows=[]
    next_pending=dict(pending)

    # Processing limit is only a per-run resource budget. The full queue was
    # already persisted above, so items beyond this batch remain durable.
    owner_subs=_owner_summaries()
    retry_capped=[vid for vid,(_,_,prior,_) in work.items() if vid not in owner_subs and _retry_capped(prior)]
    work_items=[kv for kv in work.items() if kv[0] not in set(retry_capped)]
    work_items.sort(key=lambda kv:(
        0 if kv[0] in owner_subs else 1,
        0 if kv[1][3] is False else 1,
        0 if _is_recent(_entry_published(kv[1][1])) else 1,
        int((kv[1][2] or {}).get("retry_count") or 0),
        str((kv[1][2] or {}).get("last_checked_at") or ""),
        str((kv[1][2] or {}).get("first_discovered_at") or ""),
        kv[0],
    ))
    attempted_work=work_items[:MAX_CONTENT_WORK_PER_RUN]

    if not first_run:
        for vid,(ch,entry,prior_pending,was_pending) in attempted_work:
            try:
                meta=_entry_metadata(entry)
                if not _entry_published(entry):
                    try:
                        full=video_metadata(_canonical_video_url(vid))
                        if full:
                            meta.update({k:v for k,v in full.items() if v is not None})
                    except Exception:
                        pass
                if not _entry_published(meta) and _within_date_hold(prior_pending):
                    # SRC-01: a just-discovered video without a publication date (e.g. one failed RSS fetch) waits
                    # for its date instead of being admitted as permanently non-forward; no content/Gemini call.
                    next_pending[vid]=_pending_record(ch,meta,{"quality":"Q5","provider":"date_hold",
                                                               "status":"awaiting_publication_date"},prior_pending)
                    appended.append({"author":ch["author"],"video_id":vid,"title":str(meta.get("title") or ""),
                                     "admission":"pending_content","was_pending":was_pending,
                                     "pending_reason":"awaiting_publication_date"})
                    continue
                if vid in owner_subs:
                    aq=_owner_acquisition(owner_subs[vid])
                else:
                    with _gemini_priority("new" if _is_recent(_entry_published(meta)) else "backlog"):
                        aq=_acq(transcript_fetcher,vid,str(meta.get("title") or ""),ch["author"])
                published=_entry_published(meta)
                content_ready=_content_ready(ch,aq)
                ready=content_ready and bool(published)
                learning_only=content_ready and not bool(published)
                if ready or learning_only:
                    row=make_feed_row(ch,meta,aq)
                    if learning_only:
                        # We have enough text to learn from, but publication time
                        # is not reproducible. Preserve the knowledge while
                        # permanently failing closed for Forward/Promotion.
                        row["intake_class_hint"]="backfill"
                        row["capture_mode"]="youtube_timestamp_unknown_learning"
                        row["timestamp_confidence"]="missing"
                        row["forward_evidence_eligible"]=False
                        row["source_notice"]="YouTube正文可用于非Forward语义学习；可靠发布时间缺失，因此强制按backfill处理，禁止计入Forward Evidence或Promotion。"
                    rows.append(row)
                    next_pending.pop(vid,None)
                    if was_pending:
                        admitted_from_pending+=1
                    appended.append({
                        "author":row["author"],"video_id":vid,"title":row["title"],
                        "published_at":row["published_at"],"transcript_status":row["transcript_status"],
                        "content_quality":row["content_quality"],"content_provider":row["content_provider"],
                        "rule_candidate_allowed":row["rule_candidate_allowed"],
                        "content_chars":row["content_chars"],"symbols":row["symbols"],
                        "operations":len(row["operations"]),
                        "admission":"research_feed_nonforward_timestamp_unknown" if learning_only else "research_feed",
                        "was_pending":was_pending,
                    })
                else:
                    next_pending[vid]=_pending_record(ch,meta,aq,prior_pending)
                    appended.append({
                        "author":ch["author"],"video_id":vid,
                        "title":str(meta.get("title") or ""),
                        "content_quality":aq.get("quality","Q5"),
                        "content_provider":aq.get("provider","metadata_only"),
                        "rule_candidate_allowed":bool(aq.get("rule_candidate_allowed")),
                        "admission":"pending_content","was_pending":was_pending,
                        "pending_reason":"missing_learning_text" if not content_ready else "missing_published_at",
                    })
            except Exception as exc:
                fallback_meta={
                    "id":vid,
                    "title":str(entry.get("title") or (prior_pending or {}).get("title") or ""),
                    "webpage_url":str(entry.get("webpage_url") or (prior_pending or {}).get("url") or _canonical_video_url(vid)),
                    "rss_published_at":_entry_published(entry) or (prior_pending or {}).get("published_at") or "",
                }
                aq={"quality":"Q5","provider":"metadata_only","status":"error"}
                next_pending[vid]=_pending_record(ch,fallback_meta,aq,prior_pending,error=f"{type(exc).__name__}: {exc}")
                appended.append({
                    "author":ch["author"],"video_id":vid,
                    "error":f"{type(exc).__name__}: {exc}",
                    "admission":"pending_content","was_pending":was_pending,
                })
        added=rf.append_records(rows)

    generated=_now()
    # Refresh the timestamp after bounded acquisition without changing the
    # already-proven discovery continuity state.
    _write(SEEN_PATH.parent/"youtube_discovery_state.json",{
        "version":2,
        "updated_at":generated,
        "channels":next_channel_state,
        "complete":discovery_complete,
        "policy":"Discovery is persisted before content acquisition. Scan-until-prior-anchor proves continuity; content work is a persistent bounded backlog.",
    })

    # Explicitly account for legacy seen videos that are not represented by
    # either formal forward research, pending acquisition, or historical learning.
    feed_doc=rf._read(rf.FEED_PATH,{"records":[]})
    dates_resolved=resolve_feed_dates(current_entries,feed_doc.get("records") or [],
                                      path=Path(rf.FEED_PATH).parent/"youtube_published_dates.jsonl")
    feed_video_ids={
        str((row.get("youtube") or {}).get("video_id") or row.get("video_id") or "")
        for row in (feed_doc.get("records") or [])
        if row.get("source")=="youtube"
    }
    # Current feed rows encode the canonical watch URL even when no video_id
    # top-level field is present.
    for row in (feed_doc.get("records") or []):
        if row.get("source")!="youtube":continue
        url=str(row.get("url") or "")
        if "v=" in url:feed_video_ids.add(url.split("v=")[-1].split("&")[0])
    hist_doc=_read(SEEN_PATH.parent/"youtube_learning_archive.json",{"records":[]})
    hist_ids={str(x.get("video_id") or "") for x in (hist_doc.get("records") or []) if x.get("video_id") and x.get("historical_learning_eligible") is True}
    pending_ids=set(next_pending)
    unresolved=sorted(x for x in seen if x and x not in feed_video_ids and x not in hist_ids and x not in pending_ids)
    inventory={}
    for vid,(ch,e) in current_entries.items():
        inventory[vid]={
            "video_id":vid,"handle":ch.get("handle"),"author":ch.get("author"),"role":ch.get("role"),
            "title":e.get("title") or "","url":e.get("webpage_url") or _canonical_video_url(vid),
            "published_at":_entry_published(e),
        }
    prior_backlog=_read(SEEN_PATH.parent/"youtube_historical_backlog.json",{"records":[]})
    prior_by_id={str(x.get("video_id")):x for x in prior_backlog.get("records") or [] if x.get("video_id")}
    backlog_rows=[]
    for vid in unresolved:
        row=dict(prior_by_id.get(vid) or {})
        row.update({k:v for k,v in (inventory.get(vid) or {"video_id":vid}).items() if v not in (None,"")})
        row["video_id"]=vid
        row["status"]="historical_learning_backlog"
        row["forward_evidence_eligible"]=False
        row["last_accounted_at"]=generated
        backlog_rows.append(row)
    _write(SEEN_PATH.parent/"youtube_historical_backlog.json",{
        "version":1,"updated_at":generated,"records":backlog_rows,
        "counts":{"seen":len(seen),"formal_feed":len(feed_video_ids),"historical_archive":len(hist_ids),"pending":len(pending_ids),"unresolved_backlog":len(backlog_rows)},
        "guardrail":"Seen is discovery state, not learning. Every seen video must be in formal feed, pending, historical archive, or this explicit non-forward backlog.",
    })

    pending_rows=sorted(next_pending.values(),key=lambda x:(x.get("first_discovered_at") or "",x.get("video_id") or ""))
    _write(PENDING_PATH,{
        "version":1,
        "updated_at":generated,
        "records":pending_rows,
        "guardrail":"Pending discovery state is outside Source Store/Rule Registry/EventScore. First formal admission occurs only after role-appropriate content quality is available.",
    })
    health=_intake_health(pending_rows,channel_status)
    status={
        "version":4,
        "generated_at":generated,
        "status":"baseline_established" if first_run else health["status"],
        "first_run":first_run,
        "channels":channel_status,
        "discovered_new_videos":0 if first_run else len(discovered),
        "pending_retried":0 if first_run else sum(1 for _,(_,_,_,was_pending) in attempted_work if was_pending),
        "content_attempted_this_run":0 if first_run else len(attempted_work),
        "content_work_budget":MAX_CONTENT_WORK_PER_RUN,
        "content_backlog_after_run":len(pending_rows),
        "pending_total":len(pending_rows),
        "pending_retry_capped":len(retry_capped),
        "historical_demoted_from_pending":len(historical_demoted),
        "admitted_from_pending":admitted_from_pending,
        "nonforward_timestamp_unknown_admitted":sum(1 for x in appended if x.get("admission")=="research_feed_nonforward_timestamp_unknown"),
        "feed_records_added":added,
        "publication_dates_resolved":len(dates_resolved),
        "rss_status":dict(sorted(RSS_STATUS.items())),
        "historical_backlog_total":len(backlog_rows),
        "discovery_complete":discovery_complete,
        "new_video_diagnostics":appended,
        "intake_health":health,
        "guardrails":[
            "Initial run only establishes a seen-video baseline; existing videos are not inserted into forward research feed.",
            "New videos with insufficient learning text remain pending; Q1/Q2 text with missing reliable published_at may enter backfill-only semantic learning but can never count as Forward/Promotion.",
            "Rule-supply sources require Q1/Q2 rule-eligible text for first research-feed admission.",
            "Market-context sources may enter with Q1-Q4 text; Q3/Q4 remain non-rule-eligible.",
            "Collector never downloads video/audio and stores only bounded transcript excerpts.",
            "After baseline, discovery completeness requires reaching the prior per-channel anchor in the same run; scan depth expands 10→20→40… up to the safety ceiling, otherwise status remains partial.",
            "Seen-but-not-learned videos are explicitly reconciled into historical backlog.",
            "Content acquisition is bounded per run only after every discovery is durably persisted; unprocessed items remain pending/backlog.",
            "Videos first discovered after their publication day are demoted from Forward pending into the explicit historical-learning backlog; chronology is never fabricated.",
            "Pending retries are ordered by retry_count/last_checked so inaccessible old videos cannot starve the rest of the queue.",
        ],
    }
    _write(SEEN_PATH,{"version":1,"updated_at":generated,"video_ids":sorted(seen)})
    _write(STATUS_PATH,status)
    return status

def main():
    out=collect()
    print(json.dumps({
        "status":out["status"],
        "channels":len(out["channels"]),
        "new":out["discovered_new_videos"],
        "added":out["feed_records_added"],
        "errors":sum(1 for x in out["channels"] if x.get("status")!="ok"),
        "intake_health":out.get("intake_health",{}).get("status"),
        "stuck_high_quality":out.get("intake_health",{}).get("stuck_high_quality_pending",0),
    },ensure_ascii=False))

if __name__=="__main__":
    main()
