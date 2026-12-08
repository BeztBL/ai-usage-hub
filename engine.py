#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import csv
import json
import math
import os
import re
import sqlite3
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from contextlib import closing
from datetime import datetime, timedelta
from html import escape

from compat import atomic_write_text, default_data_dir, file_lock, mask_email, open_zstd_text
from discovery import claude_homes, codex_homes, discover_sources, safe_provider
from gemini_usage import sync_gemini_entries

HOME = os.path.expanduser("~")
RES_DIR = os.path.dirname(os.path.abspath(__file__))
BASE_DIR = default_data_dir()
PRICING_PATH = os.path.join(BASE_DIR, "pricing.json")
DEFAULT_PRICING_PATH = os.path.join(RES_DIR, "pricing.default.json")
OR_CACHE_PATH = os.path.join(BASE_DIR, "openrouter_prices.json")
PRICE_HISTORY_PATH = os.path.join(BASE_DIR, "price_history.sqlite3")
LEDGER_V2_PATH = os.path.join(BASE_DIR, "usage_ledger_v2.json")
LEDGER_LOCK_PATH = os.path.join(BASE_DIR, ".usage-ledger.lock")
CODEX_PROFILE_PATH = os.path.join(BASE_DIR, "codex_profile_history.json")
XAI_USAGE_PATH = os.path.join(BASE_DIR, "xai_usage.sqlite3")
REPORT_HTML_PATH = os.path.join(BASE_DIR, "usage_report.html")
GEMINI_DIR = os.environ.get("GEMINI_HOME") or os.path.join(HOME, ".gemini")
BRAIN_DIR = os.path.join(GEMINI_DIR, "antigravity", "brain")
TASKS_DIR = os.path.join(GEMINI_DIR, "tasks")
CLAUDE_DIR = os.environ.get("CLAUDE_CONFIG_DIR") or ""
CODEX_ACCOUNT_META_VERSION = 2
DSH_PROJCACHE_DIR = os.environ.get("AI_USAGE_HUB_DSH_SESSIONS") or os.path.join(
    HOME, ".dsh", "storages", "session_projcache", "sessions"
)
OFFLINE = os.environ.get("AI_USAGE_HUB_OFFLINE") == "1"

APP_LABELS = {
    "agy": "Antigravity",
    "claude": "Claude Code",
    "codex": "Codex",
    "dsh": "DeepSeek",
    "xai": "xAI",
    "gemini": "Gemini CLI",
}

BUILTIN_FALLBACK_PRICES = {
    "google/gemini-4-carbon": {"name": "Gemini 4 Carbon", "in": 2.00, "cr": 0.10, "cw": 0.1875, "out": 10.00},
    "google/gemini-4-argon": {"name": "Gemini 4 Argon", "in": 2.00, "cr": 0.10, "cw": 0.1875, "out": 10.00},
    "google/gemini-4-neon": {"name": "Gemini 4 Neon", "in": 3.00, "cr": 0.15, "cw": 0.0833, "out": 15.00},
    "google/gemini-4-hydrogen": {"name": "Gemini 4 Hydrogen", "in": 1.50, "cr": 0.075, "cw": 0.0833, "out": 7.50},
    "anthropic/claude-opus-5.5": {"name": "Claude Opus 5.5", "in": 4.00, "cr": 0.20, "cw": 5.00, "out": 20.00},
    "anthropic/claude-sonnet-5.5": {"name": "Claude Sonnet 5.5", "in": 3.00, "cr": 0.30, "cw": 3.75, "out": 15.00},
    "deepseek/deepseek-v4.1-flash-1017": {"name": "DeepSeek V4.1 Flash", "in": 0.03, "cr": 0.001, "cw": 0.03, "out": 0.20},
    "~deepseek/deepseek-flash-latest": {"name": "DeepSeek Flash", "in": 0.03, "cr": 0.001, "cw": 0.03, "out": 0.20},
    "openai/gpt-6-astra": {"name": "GPT-6 Astra", "in": 10.00, "cr": 1.00, "cw": 12.50, "out": 50.00},
    "openai/gpt-6.1-sol": {"name": "GPT-6.1 Sol", "in": 2.00, "cr": 0.10, "cw": 2.50, "out": 10.00},
    "openai/gpt-6-sol": {"name": "GPT-6 Sol", "in": 2.00, "cr": 0.20, "cw": 2.50, "out": 10.00},
    "openai/gpt-5.6-sol": {"name": "GPT-5.6 Sol", "in": 4.00, "cr": 0.40, "cw": 5.00, "out": 20.00},
}

MODEL_ALIASES = {
    "deepseek-flash": "~deepseek/deepseek-flash-latest",
    "deepseek-pro": "~deepseek/deepseek-pro-latest",
    "codex-auto-review": "openai/gpt-6.1-terra",
}


PRICE_REFRESH_SECONDS = 15 * 60
PRICE_RETRY_SECONDS = 5 * 60
BASELINE_PRICE_DAY = "0000-00-00"


def now_local_time():
    return datetime.now().astimezone()


def write_price_cache(cache):
    # Preserve the last usable catalog if the process stops mid-write.
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=BASE_DIR, delete=False) as f:
            temp_path = f.name
            json.dump(cache, f, ensure_ascii=False, allow_nan=False)
        os.replace(temp_path, OR_CACHE_PATH)
    finally:
        if temp_path and os.path.exists(temp_path):
            os.unlink(temp_path)


def fetch_openrouter_prices():
    try:
        req = urllib.request.Request(
            "https://openrouter.ai/api/v1/models",
            headers={"User-Agent": "AntigravityUsageHub/2.0"},
        )
        with urllib.request.urlopen(req, timeout=6) as resp:
            raw = json.loads(resp.read().decode("utf-8")).get("data", [])

        models_map = {}
        for item in raw:
            mid = item.get("id", "")
            if not mid or ":batch" in mid:
                continue
            p = item.get("pricing") or {}
            if p.get("prompt") is None or p.get("completion") is None:
                continue
            p_in = float(p["prompt"]) * 1_000_000.0
            p_out = float(p.get("completion") or 0.0) * 1_000_000.0
            p_cr = (
                float(p["input_cache_read"]) * 1_000_000.0
                if p.get("input_cache_read") is not None
                else p_in * 0.1
            )
            p_cw = (
                float(p["input_cache_write"]) * 1_000_000.0
                if p.get("input_cache_write") is not None
                else p_in
            )
            alias_target = item.get("alias_target") or {}
            models_map[mid.lower()] = {
                "id": mid,
                "name": item.get("name") or mid,
                "in": round(p_in, 6),
                "cr": round(p_cr, 6),
                "cw": round(p_cw, 6),
                "out": round(p_out, 6),
            }
            if isinstance(alias_target, dict) and isinstance(alias_target.get("slug"), str):
                models_map[mid.lower()]["aliasTarget"] = alias_target["slug"]

        if not models_map:
            return None
        fetched_at = now_local_time()
        return {
            "syncedAt": fetched_at.strftime("%Y-%m-%d %H:%M"),
            "fetchedAt": fetched_at.timestamp(),
            "modelCount": len(models_map),
            "models": models_map,
        }
    except (OSError, ValueError, TypeError, AttributeError):
        return None


# OpenRouter API prices verified on 2026-11-26, used for the initial historical baseline.
IMAGINE_IMAGE = "x-ai/grok-imagine-image-2.0"
IMAGINE_VIDEO = "x-ai/grok-imagine-video-1.5"
IMAGINE_INITIAL_RATES = {
    IMAGINE_IMAGE: {"input": 0.01, "output": 0.08},
    IMAGINE_VIDEO: {"input": 0.01, "output": 0.14},
}


def openrouter_media_catalog(path):
    req = urllib.request.Request(
        "https://openrouter.ai/api/v1/" + path,
        headers={"User-Agent": "AntigravityUsageHub/2.0"},
    )
    with urllib.request.urlopen(req, timeout=3) as resp:
        return json.load(resp)


def refresh_imagine_rates(previous):
    rates = dict(previous)
    try:
        endpoints = openrouter_media_catalog(f"images/models/{IMAGINE_IMAGE}/endpoints")["endpoints"]
        endpoint = next(item for item in endpoints if item["provider_slug"] == "xai")
        prices = {
            (item["billable"], item.get("variant")): float(item["cost_usd"])
            for item in endpoint["pricing"] if item["unit"] == "image"
        }
        quote = {"input": prices["input_image", None], "output": prices["output_image", "medium_2k"]}
        if all(math.isfinite(value) and value >= 0 for value in quote.values()):
            rates[IMAGINE_IMAGE] = quote
    except (OSError, ValueError, KeyError, TypeError, StopIteration):
        pass
    try:
        models = openrouter_media_catalog("videos/models")["data"]
        model = next(item for item in models if item["id"] == IMAGINE_VIDEO)
        prices = model["pricing_skus"]
        quote = {
            "input": float(prices["cents_per_image_input"]) / 100,
            "output": float(prices["cents_per_video_output_second_720p"]) / 100,
        }
        if all(math.isfinite(value) and value >= 0 for value in quote.values()):
            rates[IMAGINE_VIDEO] = quote
    except (OSError, ValueError, KeyError, TypeError, StopIteration):
        pass
    return rates


def read_price_cache():
    try:
        with open(OR_CACHE_PATH, "r", encoding="utf-8") as f:
            cache = json.load(f)
        if isinstance(cache.get("models"), dict) and cache["models"]:
            return cache
    except (OSError, ValueError, AttributeError):
        pass
    return {"syncedAt": "", "modelCount": 0, "models": {}}


def load_local_overrides():
    if os.path.exists(PRICING_PATH):
        try:
            with open(PRICING_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"subscriptionName": "Google AI Pro", "subscriptionMonthlyUSD": 19.99, "models": [], "fallbackRate": {"input": 2.0, "cacheRead": 0.2, "output": 10.0}}


def clean_display_name(raw_model, or_entry=None):
    if or_entry and or_entry.get("name"):
        nm = or_entry["name"]
        if ":" in nm:
            nm = nm.split(":", 1)[1].strip()
        return nm
    s = (raw_model or "").strip()
    for suf in ("(Extra High)", "(High)", "(Medium)", "(Low)", "(Minimal)"):
        s = s.replace(suf, "")
    if "/" in s:
        s = s.split("/", 1)[1]
    return s.strip() or "未知模型"


def normalize_to_or_candidates(raw_model, aliases):
    s = (raw_model or "").strip()
    for suf in ("(Extra High)", "(High)", "(Medium)", "(Low)", "(Minimal)"):
        s = s.replace(suf, "")
    s_low = s.strip().lower()
    if not s_low:
        return []

    cands = [s_low]
    if s_low in aliases:
        cands.insert(0, aliases[s_low])

    slug = s_low.replace(" ", "-")
    if "/" not in slug:
        if "gemini" in slug:
            cands.append(f"google/{slug}")
        elif slug.startswith(("gpt-", "o1", "o3", "o4", "codex")):
            cands.append(f"openai/{slug}")
        elif "claude" in slug:
            cands.append(f"anthropic/{slug}")
        elif "deepseek" in slug:
            cands.append(f"deepseek/{slug}")
            cands.append(f"~deepseek/{slug}-latest")

    # Claude Code logs versions with hyphens (claude-opus-5-5, optionally with a
    # -YYYYMMDD snapshot suffix); the catalog uses dots (claude-opus-5.5).
    for c in list(cands):
        base = re.sub(r"-\d{8}$", "", c)
        dotted = re.sub(r"-(\d+)-(\d+)$", r"-\1.\2", base)
        for v in (base, dotted):
            if v not in cands:
                cands.append(v)
            if "claude" in v and "/" not in v and f"anthropic/{v}" not in cands:
                cands.append(f"anthropic/{v}")
    return cands


class PriceResolver:
    def __init__(self, or_cache, local_cfg, builtin=None, aliases=None):
        self.builtin = BUILTIN_FALLBACK_PRICES if builtin is None else builtin
        self.aliases = MODEL_ALIASES if aliases is None else aliases
        self.or_models = or_cache.get("models", {})
        self.local_cfg = local_cfg
        self.memo = {}

    def resolve(self, raw_model, local_date_str):
        key = (raw_model or "", local_date_str)
        if key in self.memo:
            return self.memo[key]

        # 1. Exact / normalized match against OpenRouter live catalog
        cands = normalize_to_or_candidates(raw_model, self.aliases)
        for c in cands:
            if c in self.or_models:
                e = self.or_models[c]
                res = (clean_display_name(raw_model, e), e["in"], e["cr"], e.get("cw", e["in"]), e["out"], False)
                self.memo[key] = res
                return res
        for c in cands:
            if c in self.builtin:
                e = self.builtin[c]
                res = (e["name"], e["in"], e["cr"], e.get("cw", e["in"]), e["out"], True)
                self.memo[key] = res
                return res

        # 2. Substring match against OpenRouter catalog
        for c in cands:
            slug = c.split("/")[-1]
            if len(slug) >= 5:
                for k, e in self.or_models.items():
                    if k.endswith("/" + slug) or slug in k:
                        res = (clean_display_name(raw_model, e), e["in"], e["cr"], e.get("cw", e["in"]), e["out"], True)
                        self.memo[key] = res
                        return res

        # 3. Local pricing.json rules (including date-scheduled changes)
        lower = (raw_model or "").lower()
        for rule in self.local_cfg.get("models", []):
            for kw in rule.get("match", []):
                if kw.lower() in lower:
                    rates = sorted(rule.get("rates", []), key=lambda r: r.get("effectiveFrom", "2000-01-01"))
                    chosen = rates[0] if rates else {"input": 2.0, "cacheRead": 0.2, "output": 10.0}
                    for r in rates:
                        if local_date_str >= r.get("effectiveFrom", "2000-01-01"):
                            chosen = r
                    in_r = float(chosen.get("input", 2.0))
                    res = (
                        rule.get("displayName") or clean_display_name(raw_model),
                        in_r,
                        float(chosen.get("cacheRead", 0.2)),
                        in_r,
                        float(chosen.get("output", 10.0)),
                        True,
                    )
                    self.memo[key] = res
                    return res

        fb = self.local_cfg.get("fallbackRate", {"input": 2.0, "cacheRead": 0.2, "output": 10.0})
        in_r = float(fb.get("input", 2.0))
        res = (
            clean_display_name(raw_model),
            in_r,
            float(fb.get("cacheRead", 0.2)),
            in_r,
            float(fb.get("output", 10.0)),
            True,
        )
        self.memo[key] = res
        return res


def prepare_daily_prices(db, force=False):
    # The write lock serializes startup, polling, and manual sync across processes.
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS price_days (
            day TEXT PRIMARY KEY,
            snapshot TEXT NOT NULL
        )""")
        started = now_local_time()
        day = started.date().isoformat()
        latest = db.execute(
            "SELECT day, snapshot FROM price_days WHERE day > ? ORDER BY day DESC LIMIT 1",
            (BASELINE_PRICE_DAY,),
        ).fetchone()
        previous = json.loads(latest[1]) if latest else None
        if latest and latest[0] > day:
            # A clock rollback must not reopen an already closed local day.
            snapshot = db.execute(
                "SELECT snapshot FROM price_days WHERE day <= ? ORDER BY day DESC LIMIT 1", (day,)
            ).fetchone()
            return started, json.loads(snapshot[0])

        new_day = not latest or latest[0] != day
        last_attempt = 0 if new_day else previous["lastAttempt"]
        last_sync_failed = not previous or previous["syncFailed"]
        interval = PRICE_RETRY_SECONDS if last_sync_failed else PRICE_REFRESH_SECONDS
        should_fetch = not OFFLINE and (force or new_day or started.timestamp() - last_attempt >= interval)

        catalog = previous["catalog"] if previous else read_price_cache()
        imagine_rates = (previous or {}).get("imagineRates")
        if os.path.isfile(XAI_USAGE_PATH) and (should_fetch or imagine_rates is None):
            imagine_rates = imagine_rates or IMAGINE_INITIAL_RATES
            if not OFFLINE:
                imagine_rates = refresh_imagine_rates(imagine_rates)
        if should_fetch:
            fetched = fetch_openrouter_prices()
            last_attempt = started.timestamp()
            last_sync_failed = fetched is None
            if fetched is not None:
                catalog = fetched
                write_price_cache(catalog)

        # A fetch that finishes after midnight belongs to the day it was received.
        now = now_local_time()
        day = now.date().isoformat()
        local_cfg = load_local_overrides()
        snapshot = {
            "day": day,
            "catalog": catalog,
            "localConfig": local_cfg,
            "builtin": BUILTIN_FALLBACK_PRICES,
            "aliases": MODEL_ALIASES,
            "lastAttempt": last_attempt,
            "syncFailed": last_sync_failed,
        }
        if imagine_rates is not None:
            snapshot["imagineRates"] = imagine_rates
        if snapshot != previous:
            baseline = dict(snapshot)
            if imagine_rates is not None:
                baseline["imagineRates"] = IMAGINE_INITIAL_RATES
            db.execute(
                "INSERT OR IGNORE INTO price_days VALUES (?, ?)",
                (BASELINE_PRICE_DAY, json.dumps(baseline, ensure_ascii=False, allow_nan=False)),
            )
            if imagine_rates is not None and (previous or {}).get("imagineRates") is None:
                saved = json.loads(db.execute(
                    "SELECT snapshot FROM price_days WHERE day = ?", (BASELINE_PRICE_DAY,),
                ).fetchone()[0])
                if "imagineRates" not in saved:
                    saved["imagineRates"] = IMAGINE_INITIAL_RATES
                    db.execute(
                        "UPDATE price_days SET snapshot = ? WHERE day = ?",
                        (json.dumps(saved, ensure_ascii=False, allow_nan=False), BASELINE_PRICE_DAY),
                    )
            serialized = json.dumps(snapshot, ensure_ascii=False, allow_nan=False)
            db.execute(
                "INSERT INTO price_days VALUES (?, ?) ON CONFLICT(day) DO UPDATE SET snapshot = excluded.snapshot",
                (day, serialized),
            )
        return now, snapshot


class DailyPriceResolver:
    def __init__(self, db):
        self.db = db
        self.by_usage_day = {}
        self.by_snapshot_day = {}

    def snapshot_for(self, usage_day):
        if usage_day not in self.by_usage_day:
            day, serialized = self.db.execute(
                "SELECT day, snapshot FROM price_days WHERE day <= ? ORDER BY day DESC LIMIT 1",
                (usage_day,),
            ).fetchone()
            if day not in self.by_snapshot_day:
                saved = json.loads(serialized)
                resolver = PriceResolver(saved["catalog"], saved["localConfig"], saved["builtin"], saved["aliases"])
                resolver.imagine_rates = saved.get("imagineRates")
                self.by_snapshot_day[day] = (resolver, saved["day"], saved["catalog"].get("syncedAt", "")[:10])
            self.by_usage_day[usage_day] = self.by_snapshot_day[day]
        return self.by_usage_day[usage_day]

    def resolve(self, raw_model, usage_day):
        resolver, rate_day, _ = self.snapshot_for(usage_day)
        return resolver.resolve(raw_model, rate_day)

    def imagine_rates_for(self, usage_day):
        resolver, _, _ = self.snapshot_for(usage_day)
        if resolver.imagine_rates is None:
            resolver, _, _ = self.snapshot_for(BASELINE_PRICE_DAY)
        return resolver.imagine_rates or IMAGINE_INITIAL_RATES

    def deepseek_alias_name(self, alias, usage_day):
        resolver, _, catalog_day = self.snapshot_for(usage_day)
        if usage_day != catalog_day:
            return None
        target = resolver.or_models.get(alias, {}).get("aliasTarget", "")
        entry = resolver.or_models.get(target.lower())
        return clean_display_name(target, entry) if target.startswith("deepseek/") and entry else None


# MARK: - Source 1: Antigravity Parser

# Reparse surviving transcripts when model attribution changes.
AGY_PARSER_VERSION = 2
MODEL_SELECTION_CHANGE = re.compile(
    r"^The user changed setting `Model Selection` from [^\r\n]+? to "
    r"(?P<model>[\w][\w .:/()+-]{0,159}?)\.(?:[ \t]|$)",
    re.MULTILINE,
)


def agy_selected_model(obj):
    # Tool output and assistant code can quote settings notifications verbatim.
    if obj.get("type") != "USER_INPUT" or obj.get("source") != "USER_EXPLICIT":
        return None
    content = obj.get("content")
    if not isinstance(content, str):
        return None
    # User-authored text can also contain quoted notifications or source code.
    metadata = content.rsplit("</USER_REQUEST>", 1)[-1]
    selected = None
    for block in re.findall(r"<USER_SETTINGS_CHANGE>(.*?)</USER_SETTINGS_CHANGE>", metadata, re.DOTALL):
        for match in MODEL_SELECTION_CHANGE.finditer(block):
            selected = match.group("model").strip()
    return selected

def parse_agy_file(fpath, conv_id, fsize, mtime):
    current_model = "google/gemini-4-neon"
    first_prompt = ""
    steps = []
    with open(fpath, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            if '"input_tokens"' not in line and "Model Selection" not in line and (first_prompt or '"USER_INPUT"' not in line):
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue

            content = obj.get("content")
            if isinstance(content, str):
                selected_model = agy_selected_model(obj)
                if selected_model:
                    current_model = selected_model
                if not first_prompt and obj.get("type") == "USER_INPUT":
                    req = content.split("<USER_REQUEST>", 1)[1].split("</USER_REQUEST>", 1)[0] if "<USER_REQUEST>" in content else content
                    first_prompt = " ".join(req.strip().split())[:52]

            inp = int(obj.get("input_tokens") or 0)
            cr = int(obj.get("cache_read_tokens") or 0)
            out = int(obj.get("output_tokens") or 0)
            if inp > 0 or cr > 0 or out > 0:
                s_idx = str(obj.get("step_index") if obj.get("step_index") is not None else len(steps))
                epoch = mtime
                ts_str = obj.get("created_at")
                if isinstance(ts_str, str) and ts_str:
                    try:
                        epoch = datetime.fromisoformat(ts_str.replace("Z", "+00:00")).timestamp()
                    except Exception:
                        pass
                steps.append({"k": s_idx, "t": round(epoch, 3), "m": current_model, "in": inp, "cr": cr, "cw": 0, "out": out})

    return {"id": f"agy:{conv_id}", "parserVersion": AGY_PARSER_VERSION, "app": "agy", "title": first_prompt or f"AGY {conv_id[:8]}", "size": fsize, "mtime": round(mtime, 3), "steps": steps}


# MARK: - Source 2: Claude Code Parser

def parse_claude_file(fpath, conv_id, fsize, mtime):
    first_prompt = ""
    by_msg_id = {}
    order = []

    with open(fpath, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            if not first_prompt and '"type":"user"' in line.replace(" ", ""):
                try:
                    uo = json.loads(line)
                    if uo.get("type") == "user":
                        mc = (uo.get("message") or {}).get("content")
                        if isinstance(mc, str):
                            first_prompt = " ".join(mc.strip().split())[:52]
                        elif isinstance(mc, list):
                            for blk in mc:
                                if isinstance(blk, dict) and blk.get("type") == "text" and blk.get("text"):
                                    txt = blk["text"]
                                    if not txt.startswith("<"):
                                        first_prompt = " ".join(txt.strip().split())[:52]
                                        break
                except Exception:
                    pass

            if '"usage"' not in line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            if obj.get("type") != "assistant":
                continue
            msg = obj.get("message") or {}
            model = msg.get("model") or ""
            if not model or model == "<synthetic>":
                continue
            usage = msg.get("usage") or {}
            inp = int(usage.get("input_tokens") or 0)
            cr = int(usage.get("cache_read_input_tokens") or 0)
            cw = int(usage.get("cache_creation_input_tokens") or 0)
            out = int(usage.get("output_tokens") or 0)
            if inp == 0 and cr == 0 and cw == 0 and out == 0:
                continue

            mid = str(msg.get("id") or obj.get("uuid") or len(order))
            epoch = mtime
            ts_str = obj.get("timestamp")
            if isinstance(ts_str, str) and ts_str:
                try:
                    epoch = datetime.fromisoformat(ts_str.replace("Z", "+00:00")).timestamp()
                except Exception:
                    pass

            if mid not in by_msg_id:
                order.append(mid)
                by_msg_id[mid] = {"k": mid, "t": round(epoch, 3), "m": model, "in": inp, "cr": cr, "cw": cw, "out": out}
            else:
                prev = by_msg_id[mid]
                prev["in"] = max(prev["in"], inp)
                prev["cr"] = max(prev["cr"], cr)
                prev["cw"] = max(prev["cw"], cw)
                prev["out"] = max(prev["out"], out)
                prev["t"] = round(epoch, 3)

    steps = [by_msg_id[k] for k in order]
    return {"id": f"claude:{conv_id}", "app": "claude", "title": first_prompt or f"Claude {conv_id[:8]}", "size": fsize, "mtime": round(mtime, 3), "steps": steps}


# MARK: - Source 3: Codex rollout parser and SQLite fallback

def codex_attribution_key(entry, step):
    if entry.get("codexProfile"):
        return "profile"
    provider = safe_provider(step.get("codexProvider", entry.get("codexProvider")))
    if provider and provider != "openai":
        return f"api:{provider}"
    account = codex_account_id(entry.get("codexAccountId"))
    return f"acct:{account}" if account else "unknown"


def codex_attribution_label(key):
    if key == "profile":
        return {"key": key, "label": "官网补录", "labelEn": "OpenAI Profile", "kind": "profile"}
    kind, _, identifier = key.partition(":")
    if kind == "api":
        return {"key": key, "label": identifier.upper(), "kind": "api", "apiProvider": identifier}
    if kind == "acct":
        suffix = identifier[-8:]
        return {"key": key, "label": f"账号 …{suffix}", "labelEn": f"Account …{suffix}", "kind": "account"}
    return {"key": key, "label": "未归属", "labelEn": "Unattributed", "kind": "unknown"}


def _codex_switcher_dirs():
    candidates = [
        os.path.join(HOME, "Library", "Application Support", "Codex Account Switcher"),
        os.path.join(os.environ.get("APPDATA") or "", "Codex Account Switcher"),
        os.path.join(os.environ.get("LOCALAPPDATA") or "", "Codex Account Switcher"),
        os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.join(HOME, ".config"), "Codex Account Switcher"),
    ]
    return [p for p in candidates if p and os.path.isdir(p)]


def load_codex_switcher_metadata():
    """Load optional Codex Account Switcher quota/plan metadata with PII masked."""
    meta_by_key = {}
    for sdir in _codex_switcher_dirs():
        def _rj(fn):
            try:
                with open(os.path.join(sdir, fn), encoding="utf-8") as fh:
                    return json.load(fh)
            except Exception:
                return None

        usage_by_pid, plan_by_pid = {}, {}
        uc = _rj("usage-cache.json")
        if isinstance(uc, dict):
            for item in uc.get("entries") or []:
                pid, u = item.get("profileID"), item.get("usage")
                if pid and isinstance(u, dict):
                    usage_by_pid[pid] = {
                        "fiveHourRemaining": u.get("fiveHourRemainingPercent"),
                        "fiveHourResetsAt": u.get("fiveHourResetsAt"),
                        "weeklyRemaining": u.get("remainingPercent"),
                        "weeklyResetsAt": u.get("resetsAt"),
                    }
        sc = _rj("subscription-cache.json")
        if isinstance(sc, list):
            for item in sc:
                pid, val = item.get("profileID"), item.get("value")
                if pid and isinstance(val, dict):
                    plan_by_pid[pid] = str(val.get("planType") or "plus")
        acc = _rj("accounts.json")
        if isinstance(acc, dict):
            active_pid = acc.get("activeAccountID")
            for row in acc.get("accounts") or []:
                if not isinstance(row, dict):
                    continue
                pid = row.get("id") or ""
                aid = str(row.get("accountID") or "").strip().lower()
                api_p = safe_provider(row.get("apiProvider") or "")
                disp = str(row.get("displayName") or "").strip()
                masked = mask_email(row.get("email") or "")
                if "@" in disp:
                    disp = mask_email(disp)
                if api_p:
                    key = f"api:{api_p}"
                    meta_by_key[key] = {
                        "key": key,
                        "label": disp or api_p.upper(),
                        "kind": "api",
                        "apiProvider": api_p,
                        "isActive": bool(pid and pid == active_pid),
                    }
                elif aid:
                    key = f"acct:{aid}"
                    suffix = aid[-8:]
                    lbl = disp or masked or f"账号 …{suffix}"
                    lbl_en = disp or masked or f"Account …{suffix}"
                    meta_by_key[key] = {
                        "key": key,
                        "label": lbl,
                        "labelEn": lbl_en,
                        "kind": "account",
                        "planType": plan_by_pid.get(pid, "plus"),
                        "isActive": bool(pid and pid == active_pid),
                        "usage": usage_by_pid.get(pid),
                    }
    return meta_by_key


def parse_codex_rollout(path, model, mtime):
    open_rollout = open_zstd_text if path.endswith(".zst") else lambda p: open(p, "rt", encoding="utf-8", errors="replace")

    steps = []
    account_id = ""
    provider = ""
    previous_total = -1
    with open_rollout(path) as rollout:
        for line in rollout:
            if (
                "token_count" not in line
                and "turn_context" not in line
                and "session_meta" not in line
                and "thread_settings_applied" not in line
            ):
                continue
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            payload = event.get("payload") or {}
            if not isinstance(payload, dict):
                continue
            etype = event.get("type")
            if etype == "session_meta":
                account_id = account_id or codex_account_id(payload.get("creator_account_id"))
                provider = safe_provider(payload.get("model_provider")) or provider
                continue
            if etype == "event_msg" and payload.get("type") == "thread_settings_applied":
                ts = payload.get("thread_settings")
                if isinstance(ts, dict):
                    provider = safe_provider(ts.get("model_provider_id")) or provider
                continue
            if etype == "turn_context" and payload.get("model"):
                model = payload["model"]
                continue
            if payload.get("type") != "token_count":
                continue
            info = payload.get("info") or {}
            if not isinstance(info, dict):
                continue
            totals = info.get("total_token_usage")
            usage = info.get("last_token_usage")
            if not isinstance(totals, dict) or not isinstance(usage, dict):
                continue
            try:
                total = int(totals.get("total_tokens") or 0)
                if total <= 0 or total == previous_total:
                    continue
                all_input = int(usage.get("input_tokens") or 0)
                cache_read = int(usage.get("cached_input_tokens") or 0)
                cache_write = int(usage.get("cache_write_input_tokens") or 0)
                output = int(usage.get("output_tokens") or 0)
            except (TypeError, ValueError, OverflowError):
                continue
            previous_total = total
            epoch = mtime
            if event.get("timestamp"):
                try:
                    date = datetime.fromisoformat(event["timestamp"].replace("Z", "+00:00"))
                    epoch = date.replace(microsecond=(date.microsecond // 1000) * 1000).timestamp()
                except (AttributeError, ValueError, OSError, OverflowError):
                    pass
            steps.append({
                "k": str(len(steps)),
                "t": round(epoch, 3),
                "m": model,
                "in": max(0, all_input - cache_read - cache_write),
                "cr": cache_read,
                "cw": cache_write,
                "out": output,
                **({"codexProvider": provider} if provider else {}),
            })
    return steps, account_id


def codex_account_id(value):
    value = value.strip().lower() if isinstance(value, str) else ""
    if re.fullmatch(r"(?:[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}|acct[-_][a-z0-9_-]{1,64})", value):
        return value
    return ""


def codex_thread_metadata(home):
    candidates = []
    for db in home.glob("state_*.sqlite"):
        schema = db.stem.removeprefix("state_")
        if schema.isdecimal():
            candidates.append((int(schema), db))
    for _, db in sorted(candidates, reverse=True):
        try:
            with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=1)) as con:
                cols = {r[1] for r in con.execute("PRAGMA table_info(threads)")}
                if "id" not in cols:
                    continue
                names = ("created_at", "updated_at", "created_at_ms", "updated_at_ms",
                         "model_provider", "model", "tokens_used", "title", "creator_account_id")
                select = ", ".join(name if name in cols else "NULL" for name in names)
                rows = con.execute(f"SELECT id, {select} FROM threads").fetchall()
            break
        except sqlite3.Error:
            continue
    else:
        return {}

    metadata = {}
    for tid, created, updated, created_ms, updated_ms, provider, model, tokens, title, account in rows:
        try:
            epoch = float(updated_ms or 0) / 1000 or float(updated or 0)
            epoch = epoch or float(created_ms or 0) / 1000 or float(created or 0)
            if not math.isfinite(epoch):
                continue
            if epoch > 100_000_000_000:
                epoch /= 1000
            metadata[str(tid)] = {
                "updated": epoch,
                "provider": safe_provider(provider),
                "account_id": codex_account_id(account),
                "model": model or "openai/gpt-6.1-sol",
                "tokens": int(tokens or 0),
                "title": " ".join(str(title or "").split())[:52] or f"Codex {str(tid)[:8]}",
            }
        except (TypeError, ValueError, OverflowError):
            continue
    return metadata


def sync_codex_entries(ledger_convs, live_ids):
    changed = False
    rollouts = {}
    all_metadata = {}
    for home in codex_homes():
        metadata = codex_thread_metadata(home)
        for tid, meta in metadata.items():
            if tid not in all_metadata or meta["updated"] > all_metadata[tid]["updated"]:
                all_metadata[tid] = meta
        for sub in ("sessions", "archived_sessions"):
            for root, _, files in os.walk(home / sub):
                for filename in files:
                    if not filename.endswith((".jsonl", ".jsonl.zst")):
                        continue
                    path = os.path.join(root, filename)
                    try:
                        stat = os.stat(path)
                    except OSError:
                        continue
                    stem = filename.removesuffix(".zst").removesuffix(".jsonl")
                    match = re.search(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$", stem, re.IGNORECASE)
                    tid = match.group().lower() if match else stem
                    rank = (stat.st_mtime_ns, sub == "sessions", filename.endswith(".jsonl"), stat.st_size)
                    rollouts.setdefault(tid, []).append((rank, path, metadata.get(tid)))

    for tid, copies in rollouts.items():
        lid = f"codex:{tid}"
        live_ids.add(lid)
        prev = ledger_convs.get(lid) or {}
        for rank, path, local_meta in sorted(copies, key=lambda copy: copy[:2], reverse=True):
            fp_mtime = rank[0]
            mtime, size = fp_mtime / 1_000_000_000, rank[-1]
            tmeta = local_meta or all_metadata.get(tid) or {}
            unchanged = (
                prev.get("codexMetaVersion") == CODEX_ACCOUNT_META_VERSION
                and prev.get("sourcePath") == path
                and prev.get("sourceMTimeNs") == fp_mtime
                and prev.get("size") == size
            )
            if unchanged:
                steps = prev["steps"]
                rollout_account = prev.get("codexRolloutAccountId", "")
                has_step_providers = prev.get("codexHasStepProviders", False)
            else:
                try:
                    steps, rollout_account = parse_codex_rollout(path, tmeta.get("model", "openai/gpt-6.1-sol"), mtime)
                except (OSError, EOFError, ValueError, RuntimeError):
                    continue
                has_step_providers = any("codexProvider" in step for step in steps)
            if not steps and prev.get("steps"):
                # Preserve previously read totals while the session file is being written.
                continue
            record = {
                "id": lid,
                "app": "codex",
                "title": tmeta.get("title") or prev.get("title") or f"Codex {tid[:8]}",
                "size": size,
                "mtime": mtime,
                "sourcePath": path,
                "sourceMTimeNs": fp_mtime,
                "codexAccountId": rollout_account or tmeta.get("account_id") or "",
                "codexProvider": "" if has_step_providers else (tmeta.get("provider") or ""),
                "codexRolloutAccountId": rollout_account,
                "codexHasStepProviders": has_step_providers,
                "codexMetaVersion": CODEX_ACCOUNT_META_VERSION,
                "steps": steps,
            }
            if record != prev:
                ledger_convs[lid] = record
                changed = True
            if steps:
                break

    # When the transcript is missing, the thread DB may still retain a total.
    for tid, tmeta in all_metadata.items():
        if tmeta["tokens"] <= 0:
            continue
        lid = f"codex:{tid}"
        live_ids.add(lid)
        prev = ledger_convs.get(lid) or {}
        previous_steps = prev.get("steps") or []
        if previous_steps and previous_steps[0].get("k") != "sqlite":
            continue
        total = tmeta["tokens"]
        cached, uncached = total * 85 // 100, total * 13 // 100
        epoch = tmeta["updated"]
        record = {
            "id": lid,
            "app": "codex",
            "title": tmeta["title"],
            "size": total,
            "mtime": epoch,
            "codexAccountId": tmeta["account_id"],
            "codexProvider": tmeta["provider"],
            "codexMetaVersion": CODEX_ACCOUNT_META_VERSION,
            "steps": [{"k": "sqlite", "t": epoch, "m": tmeta["model"],
                       "in": uncached, "cr": cached, "cw": 0, "out": total - cached - uncached}],
        }
        if record != prev:
            ledger_convs[lid] = record
            changed = True
    return changed


# Display names describe the logged model. Price aliases remain in PriceResolver.
DEEPSEEK_MODEL_LABELS = {
    "deepseek-v4-flash": "DeepSeek V4 Flash",
    "deepseek-v4-pro": "DeepSeek V4 Pro",
    "deepseek-v4-pro-0813": "DeepSeek V4 Pro 0813",
    "deepseek-v4-flash-0731": "DeepSeek V4 Flash 0731",
    "deepseek-v4-flash-vision-exp": "DeepSeek V4 Flash Vision Exp",
    "deepseek-v4.1-flash": "DeepSeek V4.1 Flash",
    "deepseek-v4.1-flash-1017": "DeepSeek V4.1 Flash 1017",
    "deepseek-v4.1-pro": "DeepSeek V4.1 Pro",
    "deepseek-flash": "DeepSeek Flash",
    "deepseek-flash-latest": "DeepSeek Flash",
    "deepseek-pro": "DeepSeek Pro",
    "deepseek-pro-latest": "DeepSeek Pro",
    "deepseek-v4-flash-latest": "DeepSeek V4 Flash",
}
DSH_MODEL_METADATA_VERSION = 1


def display_usage_model(step, day, priced_name, resolver):
    raw_model = (step.get("m") or "").strip().lower()
    slug = raw_model.rsplit("/", 1)[-1]
    if raw_model.startswith("deepseek/") and slug in ("deepseek-v4-pro", "deepseek-v4-flash"):
        # These exact OpenRouter IDs point to the April preview revisions.
        return DEEPSEEK_MODEL_LABELS[slug] + " 0423", False
    if step.get("modelProvider") == "deepseek-account" and slug in {
        "deepseek-flash", "deepseek-v4-flash", "deepseek-v4-flash-vision-exp",
    }:
        # The announcement provides dates, so leave the release days themselves unassigned.
        if "2026-10-18" <= day <= "2026-11-25":
            return "DeepSeek V4.1 Flash 1017", True
        if "2026-09-11" <= day < "2026-10-17":
            return "DeepSeek V4.1 Flash", True
        if day > "2026-11-25":
            name = resolver.deepseek_alias_name("~deepseek/deepseek-flash-latest", day)
            return (name, True) if name else ("DeepSeek Flash", False)
    if raw_model.startswith("~deepseek/") and slug in DEEPSEEK_MODEL_LABELS:
        name = resolver.deepseek_alias_name(raw_model, day)
        if name:
            return name, True
    return DEEPSEEK_MODEL_LABELS.get(slug, priced_name), False


# MARK: - Source 4: DeepSeek Harness (DSH) Parser

def sync_dsh_entries(ledger_convs, live_ids):
    changed = False
    if not os.path.isdir(DSH_PROJCACHE_DIR):
        return False

    for fn in os.listdir(DSH_PROJCACHE_DIR):
        if not fn.endswith(".json"):
            continue
        fp = os.path.join(DSH_PROJCACHE_DIR, fn)
        sid = fn[:-5]
        lid = f"dsh:{sid}"
        live_ids.add(lid)
        try:
            st = os.stat(fp)
            fsize, mtime = st.st_size, round(st.st_mtime, 3)
        except Exception:
            continue

        prev = ledger_convs.get(lid)
        if (prev and prev.get("modelMetadataVersion") == DSH_MODEL_METADATA_VERSION
                and prev.get("size") == fsize and abs(prev.get("mtime", 0) - mtime) < 0.01):
            continue

        try:
            with open(fp, "r", encoding="utf-8") as f:
                rec = (json.load(f).get("record") or {})
        except Exception:
            continue

        ident = rec.get("identity") or {}
        rows = rec.get("rows") or {}
        tu = ((rows.get("tokenUsage") or {}).get("val") or {}).get("totals") or {}
        inp = int(tu.get("uncachedInputTokens") or 0)
        cr = int(tu.get("cacheReadTokens") or 0)
        cw = int(tu.get("cacheWriteTokens") or 0)
        out = int(tu.get("outputTokens") or 0)
        if inp == 0 and cr == 0 and cw == 0 and out == 0:
            continue

        ms = ((rows.get("modelSelection") or {}).get("val") or {}).get("lastUsed") or {}
        logged_model = ms.get("model")
        model = logged_model or "deepseek-flash"
        model_provider = ms.get("provider") if logged_model else None
        title_val = (rows.get("title") or {}).get("val")
        title = " ".join(str(title_val).strip().split())[:52] if title_val else f"DeepSeek {sid[-8:]}"
        s_stats = (rows.get("sessionStats") or {}).get("val") or {}
        step_cnt = max(1, int(s_stats.get("steps") or 1))

        t_ctx = (rows.get("timeContext") or {}).get("val") or {}
        s_meta = (rows.get("sessionListMetadata") or {}).get("val") or {}
        ts_ms = t_ctx.get("lastMessageTime") or s_meta.get("lastPromptAt") or ident.get("createdAt")
        ep = round(float(ts_ms) / 1000.0, 3) if ts_ms else mtime

        # Track incremental deltas across refreshes so multi-day sessions credit new tokens to today!
        if prev and prev.get("steps"):
            prev_in = sum(x.get("in", 0) for x in prev["steps"])
            prev_cr = sum(x.get("cr", 0) for x in prev["steps"])
            prev_cw = sum(x.get("cw", 0) for x in prev["steps"])
            prev_out = sum(x.get("out", 0) for x in prev["steps"])
            d_in, d_cr, d_cw, d_out = inp - prev_in, cr - prev_cr, cw - prev_cw, out - prev_out
            steps = list(prev["steps"])
            if model_provider and not prev.get("modelMetadataVersion"):
                # Only supplement retained steps when the source still reports the same model.
                steps = [
                    dict(step, modelProvider=model_provider)
                    if step.get("m") == logged_model and not step.get("modelProvider") else step
                    for step in steps
                ]
            if d_in > 0 or d_cr > 0 or d_cw > 0 or d_out > 0:
                steps.append({
                    "k": f"d{len(steps)}",
                    "t": ep,
                    "m": model,
                    "modelProvider": model_provider,
                    "in": max(0, d_in),
                    "cr": max(0, d_cr),
                    "cw": max(0, d_cw),
                    "out": max(0, d_out),
                    "sc": 1,
                })
        else:
            steps = [{"k": "init", "t": ep, "m": model, "modelProvider": model_provider, "in": inp, "cr": cr, "cw": cw, "out": out, "sc": step_cnt}]

        ledger_convs[lid] = {
            "id": lid,
            "app": "dsh",
            "modelMetadataVersion": DSH_MODEL_METADATA_VERSION,
            "title": title,
            "size": fsize,
            "mtime": mtime,
            "steps": steps,
        }
        changed = True

    return changed


def sync_all_sources():
    os.makedirs(BASE_DIR, mode=0o700, exist_ok=True)
    with file_lock(LEDGER_LOCK_PATH):
        return sync_ledger()


def sync_ledger():
    ledger_convs = {}
    if os.path.exists(LEDGER_V2_PATH):
        try:
            with open(LEDGER_V2_PATH, "r", encoding="utf-8") as f:
                ledger_convs = json.load(f).get("conversations", {})
                if not isinstance(ledger_convs, dict):
                    ledger_convs = {}
        except Exception:
            ledger_convs = {}

    changed = False
    live_ids = set()

    # 1. Antigravity
    if os.path.isdir(BRAIN_DIR):
        for conv_id in os.listdir(BRAIN_DIR):
            if conv_id.startswith("."):
                continue
            tpath = os.path.join(BRAIN_DIR, conv_id, ".system_generated", "logs", "transcript.jsonl")
            if not os.path.isfile(tpath):
                continue
            lid = f"agy:{conv_id}"
            live_ids.add(lid)
            try:
                st = os.stat(tpath)
                fsize, mtime = st.st_size, round(st.st_mtime, 3)
            except Exception:
                continue
            prev = ledger_convs.get(lid)
            if (prev and prev.get("parserVersion") == AGY_PARSER_VERSION
                    and prev.get("size") == fsize and abs(prev.get("mtime", 0) - mtime) < 0.01):
                continue
            parsed = parse_agy_file(tpath, conv_id, fsize, mtime)
            if prev and len(prev.get("steps", [])) > len(parsed["steps"]):
                merged = {x["k"]: x for x in prev["steps"]}
                for x in parsed["steps"]:
                    merged[x["k"]] = x
                parsed["steps"] = list(merged.values())
            ledger_convs[lid] = parsed
            changed = True

    # 2. Claude Code (.jsonl transcripts + surviving ~/.claude.json project snapshots)
    claude_paths = {}
    claude_roots = (tuple([p for p in [os.path.expanduser(CLAUDE_DIR)] if os.path.isdir(p)])
                    if CLAUDE_DIR else claude_homes())
    for config_root in claude_roots:
        for root, _, fns in os.walk(os.path.join(str(config_root), "projects")):
            for fn in fns:
                if not fn.endswith(".jsonl"):
                    continue
                fp = os.path.join(root, fn)
                conv_id = fn[:-6]
                try:
                    st = os.stat(fp)
                except OSError:
                    continue
                found = claude_paths.get(conv_id)
                if not found or st.st_mtime_ns > found[1].st_mtime_ns:
                    claude_paths[conv_id] = fp, st

    for conv_id, (fp, st) in claude_paths.items():
        lid = f"claude:{conv_id}"
        live_ids.add(lid)
        fsize, mtime = st.st_size, round(st.st_mtime, 3)
        prev = ledger_convs.get(lid)
        if prev and prev.get("size") == fsize and abs(prev.get("mtime", 0) - mtime) < 0.01:
            continue
        try:
            ledger_convs[lid] = parse_claude_file(fp, conv_id, fsize, mtime)
        except (OSError, TypeError, ValueError, OverflowError):
            continue
        changed = True

    claude_snapshots = [os.path.join(HOME, ".claude.json"), *(p / ".claude.json" for p in claude_roots)]
    for claude_json_path in claude_snapshots:
        try:
            with open(claude_json_path, "r", encoding="utf-8") as f:
                cj = json.load(f)
            for proj_path, pval in (cj.get("projects") or {}).items():
                if not isinstance(pval, dict):
                    continue
                sid = pval.get("lastSessionId")
                lmu = pval.get("lastModelUsage")
                if not sid or sid in claude_paths or not isinstance(lmu, dict):
                    continue
                lid = f"claude:{sid}"
                if lid in ledger_convs:
                    continue
                ep = float(pval.get("lastStartTime") or 0) / 1000.0 or os.path.getmtime(claude_json_path)
                steps = []
                for mname, mu in lmu.items():
                    if not isinstance(mu, dict):
                        continue
                    clean_m = mname.split("[", 1)[0]
                    inp = int(mu.get("inputTokens") or 0)
                    cr = int(mu.get("cacheReadInputTokens") or 0)
                    cw = int(mu.get("cacheCreationInputTokens") or 0)
                    out = int(mu.get("outputTokens") or 0)
                    if inp or cr or cw or out:
                        steps.append({"k": clean_m, "t": ep, "m": clean_m, "in": inp, "cr": cr, "cw": cw, "out": out})
                if steps:
                    ledger_convs[lid] = {
                        "id": lid,
                        "app": "claude",
                        "title": f"残留快照 {os.path.basename(proj_path) or proj_path} ({sid[:8]})",
                        "size": 1,
                        "mtime": ep,
                        "steps": steps,
                    }
                    changed = True
        except Exception:
            pass

    # 3. Codex
    if sync_codex_entries(ledger_convs, live_ids):
        changed = True

    # 4. DeepSeek Harness
    if sync_dsh_entries(ledger_convs, live_ids):
        changed = True

    # 5. Gemini CLI
    if sync_gemini_entries(ledger_convs, live_ids):
        changed = True

    if changed or not os.path.exists(LEDGER_V2_PATH):
        temp_path = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=BASE_DIR, delete=False) as f:
                temp_path = f.name
                json.dump(
                    {"version": 2, "updatedAt": now_local_time().isoformat(), "conversations": ledger_convs},
                    f,
                    ensure_ascii=False,
                )
            os.replace(temp_path, LEDGER_V2_PATH)
        finally:
            if temp_path and os.path.exists(temp_path):
                os.unlink(temp_path)

    return ledger_convs, live_ids


# Imported billing events live separately from the local session ledger.
XAI_TOKEN_METERS = {
    "prompt-text-tokens": "in",
    "cached-prompt-text-tokens": "cr",
    "cache-write-text-tokens": "cw",
    "completion-text-tokens": "out",
}
XAI_MEDIA_METERS = {
    "generated-image": "images",
    "image-edit-input-images": "imageInputs",
    "generated-video": "videoSeconds",
    "video-generation-input-images": "videoInputs",
}
IMAGINE_MODELS = (
    ("images", "imageInputs", IMAGINE_IMAGE, "Grok Imagine Image 2.0 · 2K"),
    ("videoSeconds", "videoInputs", IMAGINE_VIDEO, "Grok Imagine Video 1.5 · 720p"),
)
XAI_EXPORT_COLUMNS = {"Billing Item ID", "Event Time", "Product", "Charge Category", "Usage", "Model"}
XAI_FIELDS = ("id", "event_time", "source_time", "product", "model", "input", "cache_read", "cache_write", "output")
XAI_MODEL_RATES = {
    "grok-bot-default": "x-ai/grok-4.7",
    "grok-bot-automation": "x-ai/grok-4.7",
    "grok-bot-cua": "x-ai/grok-4.7",
    "grok-4.7-high": "x-ai/grok-4.7",
    "cursor-grok-4.5-high": "x-ai/grok-4.5",
}

GROK_FAST_RATE_MODEL = "grok-4.7-fast"
# https://docs.x.ai/developers/pricing#grok-4-7-fast-pricing-cursor-and-grok-build-only
# Initial official quote fills earlier usage. Append dated changes to preserve past prices.
GROK_FAST_PRICES = (
    (BASELINE_PRICE_DAY, 200_000, (4.0, 1.0, 12.0), (6.0, 1.5, 18.0)),
)


def parse_xai_billing_row(row):
    billing_id = row["Billing Item ID"].strip()
    if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,160}", billing_id):
        raise ValueError("invalid billing item ID")
    source_time = row["Event Time"].strip()
    when = datetime.fromisoformat(source_time.replace("Z", "+00:00"))
    if when.tzinfo is None:
        raise ValueError("event time has no timezone")
    product = row["Product"].strip().lower()
    if not re.fullmatch(r"[a-z0-9_.-]{1,72}", product):
        raise ValueError("invalid product name")
    meters = json.loads(row["Usage"])
    if not isinstance(meters, dict):
        raise ValueError("Usage must be an object")
    meter_names = XAI_TOKEN_METERS
    if product == "grok-imagine":
        meter_names = {**XAI_TOKEN_METERS, **XAI_MEDIA_METERS}
    counts = {}
    for name, value in meters.items():
        key = meter_names.get(re.sub(r"[\s_-]+", "-", name.strip().lower()))
        if key:
            if key in counts or isinstance(value, bool) or not re.fullmatch(r"[0-9]{1,16}", str(value)):
                raise ValueError("invalid or repeated usage meter")
            counts[key] = int(value)
    if not counts:
        return None
    model = row["Model"].strip()
    if model and not re.fullmatch(r"[A-Za-z0-9_.:/+()~@ -]{1,160}", model):
        raise ValueError("invalid model name")
    media = {key: counts[key] for key in XAI_MEDIA_METERS.values() if counts.get(key)}
    return (billing_id, when.timestamp(), source_time, product, model, counts.get("in", 0),
            counts.get("cr", 0), counts.get("cw", 0), counts.get("out", 0),
            json.dumps(media, separators=(",", ":")))


def import_xai_csv(path):
    if os.path.getsize(path) > 100 * 1024 * 1024:
        raise ValueError("CSV is too large (maximum 100 MB)")
    rows = {}
    other = non_token = duplicate = 0
    with open(path, encoding="utf-8-sig", newline="") as file:
        reader = csv.DictReader(file, strict=True)
        headers = reader.fieldnames or []
        if not XAI_EXPORT_COLUMNS.issubset(headers) or len(set(headers)) != len(headers):
            raise ValueError("Expected the xAI unified usage CSV with Billing Item ID and Usage columns")
        for row in reader:
            if None in row or any(row[k] is None for k in XAI_EXPORT_COLUMNS):
                raise ValueError(f"CSV row {reader.line_num}: incorrect number of columns")
            if row["Charge Category"].strip().lower() != "usage":
                other += 1
                continue
            try:
                entry = parse_xai_billing_row(row)
            except (ValueError, TypeError, OverflowError) as error:
                raise ValueError(f"CSV row {reader.line_num}: {error}") from error
            if entry is None:
                non_token += 1
                continue
            if entry[0] in rows:
                if rows[entry[0]] != entry:
                    raise ValueError(f"CSV row {reader.line_num}: conflicting billing item")
                duplicate += 1
            else:
                rows[entry[0]] = entry

    inserted = 0
    if rows:
        os.makedirs(BASE_DIR, exist_ok=True)
        with closing(sqlite3.connect(XAI_USAGE_PATH, timeout=15)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("""CREATE TABLE IF NOT EXISTS xai_billing (
                id TEXT PRIMARY KEY, event_time REAL NOT NULL, source_time TEXT NOT NULL, product TEXT NOT NULL,
                model TEXT NOT NULL, input INTEGER NOT NULL, cache_read INTEGER NOT NULL,
                cache_write INTEGER NOT NULL, output INTEGER NOT NULL, media TEXT NOT NULL DEFAULT '{}'
            )""")
            if not any(col[1] == "media" for col in conn.execute("PRAGMA table_info(xai_billing)")):
                conn.execute("ALTER TABLE xai_billing ADD COLUMN media TEXT NOT NULL DEFAULT '{}'")
            conn.execute("CREATE INDEX IF NOT EXISTS xai_event_time ON xai_billing(event_time)")
            columns = ", ".join((*XAI_FIELDS, "media"))
            for entry in rows.values():
                result = conn.execute(
                    f"INSERT INTO xai_billing ({columns}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(id) DO NOTHING", entry,
                )
                if result.rowcount:
                    inserted += 1
                else:
                    stored = conn.execute(
                        f"SELECT {columns} FROM xai_billing WHERE id = ?", (entry[0],),
                    ).fetchone()
                    if stored[:-1] == entry[:-1] and stored[-1] == "{}" and entry[-1] != "{}":
                        conn.execute("UPDATE xai_billing SET media = ? WHERE id = ?", (entry[-1], entry[0]))
                        continue
                    if stored != entry:
                        raise ValueError("A billing item differs from the previously imported copy")
                    duplicate += 1
    return {"imported": inserted, "duplicate": duplicate, "other": other, "nonToken": non_token}


def read_xai_billing(local_tz):
    if not os.path.isfile(XAI_USAGE_PATH):
        return {}
    groups = {}
    uri = "file:" + urllib.parse.quote(XAI_USAGE_PATH, safe="/") + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=8)) as conn:
        has_table = conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'xai_billing'").fetchone()
        if not has_table:
            return {}
        media_column = "media" if any(
            col[1] == "media" for col in conn.execute("PRAGMA table_info(xai_billing)")
        ) else "'{}'"
        columns = ", ".join((*XAI_FIELDS, media_column))
        records = conn.execute(f"SELECT {columns} FROM xai_billing ORDER BY event_time, id")
        for bill_id, epoch, source_time, product, model, inp, cr, cw, out, media in records:
            day = datetime.fromtimestamp(epoch, tz=local_tz).date().isoformat()
            key = f"xai:{day}:{product}"
            entry = groups.setdefault(key, {"app": "xai", "title": f"xAI CSV · {product} · {day}", "steps": []})
            entry["steps"].append({
                "k": bill_id, "t": epoch, "m": model, "in": inp, "cr": cr, "cw": cw, "out": out,
                "xaiProduct": product, "xaiSourceTime": source_time, "xaiMedia": json.loads(media),
            })
    return groups


def xai_openrouter_rates(resolver, model, day):
    if not model:
        return None
    res, _, _ = resolver.snapshot_for(day)
    raw = model.strip().lower()
    candidates = normalize_to_or_candidates(raw, res.aliases)
    if raw.startswith("grok-"):
        candidates.append("x-ai/" + raw)
    for candidate in candidates:
        if candidate in res.or_models:
            price = res.or_models[candidate]
            return price["in"], price["cr"], price.get("cw", price["in"]), price["out"], None
    base_model = XAI_MODEL_RATES.get(raw)
    if base_model in res.or_models:
        price = res.or_models[base_model]
        return price["in"], price["cr"], price.get("cw", price["in"]), price["out"], base_model
    return None


def xai_token_rates(resolver, model, day, prompt_tokens):
    if model.lower() in ("grok-4.7-high-fast", GROK_FAST_RATE_MODEL):
        for effective_day, threshold, standard, long_context in reversed(GROK_FAST_PRICES):
            if effective_day <= day:
                input_rate, cache_read_rate, output_rate = (
                    long_context if prompt_tokens >= threshold else standard
                )
                # Only inputs served from cache get the discounted rate.
                return input_rate, cache_read_rate, input_rate, output_rate, GROK_FAST_RATE_MODEL
    return xai_openrouter_rates(resolver, model, day)


def price_xai_media(resolver, media, raw_model, day):
    catalog = resolver.imagine_rates_for(day)
    total = 0.0
    missing = False
    names = []
    for output, inputs, model, name in IMAGINE_MODELS:
        if not (media.get(output) or media.get(inputs)):
            continue
        rate = catalog.get(model)
        if rate is None or raw_model.lower() not in ("", model, model.split("/", 1)[1]):
            missing = True
            continue
        total += media.get(output, 0) * rate["output"] + media.get(inputs, 0) * rate["input"]
        names.append(name)
    return " / ".join(names), total, missing


def empty_period_builder():
    return {
        "steps": 0,
        "inputTokens": 0,
        "cacheReadTokens": 0,
        "cacheWriteTokens": 0,
        "outputTokens": 0,
        "actualUSD": 0.0,
        "uncachedUSD": 0.0,
        "convs": set(),
        "unpricedSteps": 0,
        "models": {},
        "apps": {},
    }


def finalize_builder(b):
    tot_tok = b["inputTokens"] + b["cacheReadTokens"] + b["cacheWriteTokens"] + b["outputTokens"]
    saved_pct = 0
    if b["uncachedUSD"] > 0.0001:
        saved_pct = int(round(max(0.0, min(0.99, (b["uncachedUSD"] - b["actualUSD"]) / b["uncachedUSD"])) * 100))
    mlist = sorted(b["models"].values(), key=lambda x: x["actualUSD"], reverse=True)
    for m in mlist:
        m["totalTokens"] = m["inputTokens"] + m["cacheReadTokens"] + m["cacheWriteTokens"] + m["outputTokens"]
        m["actualUSD"] = round(m["actualUSD"], 4)
        m["uncachedUSD"] = round(m["uncachedUSD"], 4)
    alist = sorted(b["apps"].values(), key=lambda x: x["actualUSD"], reverse=True)
    for a in alist:
        a["actualUSD"] = round(a["actualUSD"], 4)
    return {
        "steps": b["steps"],
        "conversationCount": len(b["convs"]),
        "inputTokens": b["inputTokens"],
        "cacheReadTokens": b["cacheReadTokens"] + b["cacheWriteTokens"],
        "outputTokens": b["outputTokens"],
        "totalTokens": tot_tok,
        "actualUSD": round(b["actualUSD"], 4),
        "uncachedUSD": round(b["uncachedUSD"], 4),
        "savedPercent": saved_pct,
        "unpricedSteps": b["unpricedSteps"],
        **({"profileDays": b["profileDays"], "profileTokens": b["profileTokens"],
            "profileUSD": round(b["profileUSD"], 4)} if "profileDays" in b else {}),
        "models": mlist,
        "apps": alist,
    }


CODEX_PROFILE_MODEL = "openai/gpt-6.1-sol"
CODEX_PROFILE_METERS = ("in", "cr", "cw", "out")


def split_codex_profile_tokens(total, weights):
    denominator = sum(weights)
    portions = [divmod(total * weight, denominator) for weight in weights]
    buckets = [whole for whole, _ in portions]
    remaining = total - sum(buckets)
    largest = sorted(range(len(portions)), key=lambda index: portions[index][1], reverse=True)
    for index in largest[:remaining]:
        buckets[index] += 1
    return dict(zip(CODEX_PROFILE_METERS, buckets))


def apply_codex_profile_days(ledger_convs, now_local):
    """Fill only the part of each official day missing from the local Codex logs."""
    try:
        with open(CODEX_PROFILE_PATH, encoding="utf-8") as handle:
            profile = json.load(handle)
        if not isinstance(profile, dict) or profile.get("source") != "chatgpt_codex_profile":
            return {}
        days, weights = profile["days"], profile["weights"]
        if (not isinstance(days, dict) or not isinstance(weights, list) or len(weights) != len(CODEX_PROFILE_METERS)
                or any(type(weight) is not int or weight < 0 for weight in weights) or not sum(weights)):
            return {}
    except (OSError, ValueError, KeyError):
        return {}

    tz = now_local.tzinfo
    local_by_day = {}
    for key, conversation in ledger_convs.items():
        if conversation.get("app", key.split(":", 1)[0]) != "codex":
            continue
        for step in conversation.get("steps") or ():
            day = datetime.fromtimestamp(float(step.get("t") or 0), tz=tz).date().isoformat()
            if day in days:
                local_by_day[day] = local_by_day.get(day, 0) + sum(
                    int(step.get(meter) or 0) for meter in CODEX_PROFILE_METERS
                )

    additions = {}
    for day, record in days.items():
        try:
            local_day = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=tz)
            if local_day.date() >= now_local.date() or local_day.date().isoformat() != day:
                continue
            total = record["tokens"]
            if type(total) is not int or not 0 < total <= 10 ** 15:
                continue
            price = record["rates"]
            rates = {meter: float(price[meter]) for meter in CODEX_PROFILE_METERS}
            if any(not math.isfinite(rate) or rate < 0 for rate in rates.values()):
                continue
        except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
            continue
        local = local_by_day.get(day, 0)
        extra = max(0, total - local)
        if not extra:
            continue
        key = f"codex-profile:{day}"
        additions[key] = {
            "app": "codex",
            "title": f"Codex 官网活动 · {day}",
            "codexProfile": {"day": day, "official": total, "local": local,
                             **({"displayed": record["displayed"]} if isinstance(record.get("displayed"), str) else {})},
            "steps": [{
                "t": local_day.timestamp(),
                "m": CODEX_PROFILE_MODEL,
                "profileRates": rates,
                **split_codex_profile_tokens(extra, weights),
            }],
        }
    return additions


def compute_payload(force_or_sync=False, include_xai_events=False, include_conversations=False):
    os.makedirs(BASE_DIR, mode=0o700, exist_ok=True)
    with closing(sqlite3.connect(PRICE_HISTORY_PATH, timeout=20)) as db:
        now_local, snapshot = prepare_daily_prices(db, force_or_sync)
        ledger_convs, live_ids = sync_all_sources()
        xai_entries = read_xai_billing(now_local.tzinfo)
        official_entries = apply_codex_profile_days(ledger_convs, now_local)
        ledger_convs.update(official_entries)
        live_ids.update(official_entries)
        ledger_convs.update(xai_entries)
        live_ids.update(xai_entries)
        return build_payload(DailyPriceResolver(db), snapshot, now_local, ledger_convs, live_ids,
                             include_xai_events=include_xai_events, include_conversations=include_conversations)


def build_payload(resolver, price_snapshot, now_local, ledger_convs, live_ids,
                  include_xai_events=False, include_conversations=False):
    or_cache = price_snapshot["catalog"]
    local_cfg = price_snapshot["localConfig"]
    local_tz = now_local.tzinfo
    now_epoch = now_local.timestamp()

    today_midnight = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
    range_defs = {
        "today": today_midnight.timestamp(),
        "24h": now_epoch - 86400.0,
        "7d": (today_midnight - timedelta(days=6)).timestamp(),
        "month": now_local.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp(),
        "all": 0.0,
    }

    detected_sources = discover_sources()
    switcher_meta = load_codex_switcher_metadata()
    codex_accounts = dict(switcher_meta)
    codex_step_keys = {}
    for lid, entry in ledger_convs.items():
        if (entry.get("app") or lid.split(":", 1)[0]) != "codex":
            continue
        keys = [codex_attribution_key(entry, step) for step in entry.get("steps") or []]
        codex_step_keys[lid] = keys
        for key in dict.fromkeys(keys):
            if key not in codex_accounts:
                codex_accounts[key] = codex_attribution_label(key)

    scopes = ["all", *APP_LABELS]
    codex_sub_scopes = [f"codex::{ak}" for ak in codex_accounts]
    all_scopes = scopes + codex_sub_scopes
    builders = {sc: {rk: empty_period_builder() for rk in range_defs} for sc in all_scopes}
    recent_events = {sc: [] for sc in all_scopes}
    seven_days_ago_ep = (today_midnight - timedelta(days=7)).timestamp()

    # Determine earliest date in ledger (cap up to 120 days back, minimum month start)
    min_ep = now_epoch
    for entry in ledger_convs.values():
        for s in entry.get("steps") or []:
            ep = float(s.get("t") or 0)
            if ep > 946684800 and ep < min_ep:
                min_ep = ep
    earliest_dt = datetime.fromtimestamp(min_ep, tz=local_tz).replace(hour=0, minute=0, second=0, microsecond=0)
    month_start_dt = now_local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    start_series_dt = min(earliest_dt, month_start_dt, today_midnight - timedelta(days=6))
    max_lookback = today_midnight - timedelta(days=120)
    if start_series_dt < max_lookback:
        start_series_dt = max_lookback

    total_days = int(round((today_midnight - start_series_dt).total_seconds() / 86400.0)) + 1
    daily_keys = []
    daily_by_scope = {sc: {} for sc in all_scopes}
    for idx in range(total_days):
        d = start_series_dt + timedelta(days=idx)
        dk = d.strftime("%Y-%m-%d")
        daily_keys.append(dk)
        for sc in all_scopes:
            daily_by_scope[sc][dk] = {
                "date": dk,
                "label": d.strftime("%m/%d"),
                "uncached": 0,
                "cached": 0,
                "output": 0,
                "totalTokens": 0,
                "actualUSD": 0.0,
                "uncachedUSD": 0.0,
            }

    conv_rows = []
    xai_events = []
    counts_by_app = {k: 0 for k in APP_LABELS}
    archived_count = 0

    for lid, entry in ledger_convs.items():
        steps = entry.get("steps") or []
        if not steps:
            continue
        app = entry.get("app") or lid.split(":", 1)[0]
        if app not in APP_LABELS:
            continue
        is_xai = app == "xai"
        profile = entry.get("codexProfile")
        account_keys = codex_step_keys.get(lid)
        if not profile:
            counts_by_app[app] += len(steps) if is_xai else 1
        is_archived = lid not in live_ids
        if is_archived:
            archived_count += 1

        c_in = c_cr = c_cw = c_out = c_steps = 0
        c_act = c_unc = 0.0
        c_unpriced = 0
        c_models = []
        max_epoch = float(entry.get("mtime") or 0)

        for index, s in enumerate(steps):
            entry_targets = ("all", app)
            if account_keys:
                entry_targets += (f"codex::{account_keys[index]}",)
            ep = float(s.get("t") or 0)
            if ep > max_epoch:
                max_epoch = ep
            dt_loc = datetime.fromtimestamp(ep, tz=local_tz)
            day_str = dt_loc.strftime("%Y-%m-%d")
            raw_model = s.get("m", "")
            inp = int(s.get("in") or 0)
            cr = int(s.get("cr") or 0)
            cw = int(s.get("cw") or 0)
            out = int(s.get("out") or 0)
            sc_cnt = 0 if profile else int(s.get("sc") or 1)

            rate_model = None
            media = s.get("xaiMedia", {})
            if is_xai:
                product = s["xaiProduct"]
                disp = raw_model or f"Unknown model ({product})"
                pricing_model = raw_model
                if product == "grok-imagine" and not raw_model and (inp or cr or cw or out):
                    disp = "Grok 4.7 · Imagine"
                    pricing_model = "x-ai/grok-4.7"
                model_inferred = False
                rates = xai_token_rates(resolver, pricing_model, day_str, inp + cr + cw)
                is_unpriced = rates is None
                r_in, r_cr, r_cw, r_out, rate_model = rates or (0, 0, 0, 0, None)
                if rates and pricing_model != raw_model:
                    rate_model = pricing_model
                is_fb = False
            elif profile:
                r_in, r_cr, r_cw, r_out = (s["profileRates"][meter] for meter in CODEX_PROFILE_METERS)
                disp = "GPT-6.1 Sol"
                is_unpriced = model_inferred = is_fb = False
            else:
                is_unpriced = False
                priced_name, r_in, r_cr, r_cw, r_out, is_fb = resolver.resolve(raw_model, day_str)
                disp, model_inferred = display_usage_model(s, day_str, priced_name, resolver)

            act = (inp * r_in + cr * r_cr + cw * r_cw + out * r_out) / 1_000_000.0
            unc = ((inp + cr + cw) * r_in + out * r_out) / 1_000_000.0
            if media:
                media_name, media_cost, media_unpriced = price_xai_media(resolver, media, raw_model, day_str)
                disp = media_name or disp
                act += media_cost
                unc += media_cost
                is_unpriced = media_unpriced or (is_unpriced and bool(inp or cr or cw or out))
            if is_xai and include_xai_events:
                xai_events.append((ep, dt_loc.isoformat(sep=" ", timespec="milliseconds"), s["xaiSourceTime"],
                                   s["xaiProduct"], disp, inp, cr, cw, out,
                                   None if is_unpriced and not act else round(act, 8), rate_model, media))

            c_in += inp
            c_cr += cr
            c_cw += cw
            c_out += out
            c_steps += sc_cnt
            c_unpriced += sc_cnt if is_unpriced else 0
            c_act += act
            c_unc += unc
            if disp not in c_models:
                c_models.append(disp)

            if is_xai and not media:
                model_slug = raw_model.lower()
                if model_slug in ("grok-4.7", "x-ai/grok-4.7"):
                    disp = "Grok 4.7"
                elif model_slug in ("grok-4.7-high", "x-ai/grok-4.7-high") and rates:
                    base_rates = xai_openrouter_rates(resolver, "x-ai/grok-4.7", day_str)
                    if base_rates and rates[:4] == base_rates[:4]:
                        disp = "Grok 4.7"
                        rate_model = None

            for target_sc in entry_targets:
                if not profile and ep >= seven_days_ago_ep:
                    recent_events[target_sc].append((ep, inp, cr + cw, out, act, unc))
                if day_str in daily_by_scope[target_sc]:
                    db = daily_by_scope[target_sc][day_str]
                    db["uncached"] += inp
                    db["cached"] += cr + cw
                    db["output"] += out
                    db["totalTokens"] += inp + cr + cw + out
                    db["actualUSD"] += act
                    db["uncachedUSD"] += unc

                for rk, threshold in range_defs.items():
                    if ep >= threshold and not (profile and rk == "24h"):
                        b = builders[target_sc][rk]
                        b["steps"] += sc_cnt
                        b["inputTokens"] += inp
                        b["cacheReadTokens"] += cr
                        b["cacheWriteTokens"] += cw
                        b["outputTokens"] += out
                        b["actualUSD"] += act
                        b["uncachedUSD"] += unc
                        if not is_xai and not profile:
                            b["convs"].add(lid)
                        if profile:
                            b["profileDays"] = b.get("profileDays", 0) + 1
                            b["profileTokens"] = b.get("profileTokens", 0) + inp + cr + cw + out
                            b["profileUSD"] = b.get("profileUSD", 0.0) + act
                        if is_unpriced:
                            b["unpricedSteps"] += sc_cnt

                        mrec = b["models"].setdefault(
                            disp,
                            {
                                "name": disp,
                                "steps": 0,
                                "inputTokens": 0,
                                "cacheReadTokens": 0,
                                "cacheWriteTokens": 0,
                                "outputTokens": 0,
                                "actualUSD": 0.0,
                                "uncachedUSD": 0.0,
                                "isFallback": False,
                                "modelInferred": False,
                                "unpricedSteps": 0,
                                "rateModel": None,
                            },
                        )
                        mrec["steps"] += sc_cnt
                        mrec["inputTokens"] += inp
                        mrec["cacheReadTokens"] += cr
                        mrec["cacheWriteTokens"] += cw
                        mrec["outputTokens"] += out
                        mrec["actualUSD"] += act
                        mrec["uncachedUSD"] += unc
                        mrec["isFallback"] |= is_fb
                        mrec["modelInferred"] |= model_inferred
                        if media:
                            totals = mrec.setdefault("media", {})
                            for meter, count in media.items():
                                totals[meter] = totals.get(meter, 0) + count
                        if rate_model:
                            mrec["rateModel"] = rate_model
                        if is_unpriced:
                            mrec["unpricedSteps"] += sc_cnt

                        arec = b["apps"].setdefault(
                            app,
                            {"app": app, "label": APP_LABELS[app], "steps": 0, "totalTokens": 0, "actualUSD": 0.0, "convs": 0, "unpricedSteps": 0},
                        )
                        arec["steps"] += sc_cnt
                        arec["totalTokens"] += inp + cr + cw + out
                        arec["actualUSD"] += act
                        if is_unpriced:
                            arec["unpricedSteps"] += sc_cnt

        distinct_accounts = set(account_keys or [])
        single_account = codex_accounts[next(iter(distinct_accounts))] if len(distinct_accounts) == 1 else None
        conv_rows.append(
            {
                "id": lid,
                "app": app,
                "appLabel": APP_LABELS[app],
                "title": entry.get("title", lid[:10]),
                "lastTime": profile["day"] if profile else datetime.fromtimestamp(max_epoch, tz=local_tz).strftime("%Y-%m-%d %H:%M"),
                "lastEpoch": max_epoch,
                "models": " + ".join(c_models[:3]),
                "steps": c_steps,
                "inputTokens": c_in,
                "cacheReadTokens": c_cr + c_cw,
                "outputTokens": c_out,
                "actualUSD": round(c_act, 4),
                "uncachedUSD": round(c_unc, 4),
                "unpricedSteps": c_unpriced,
                "archived": is_archived,
                **({"codexProfile": profile} if profile else {}),
                **({"codexAccountKey": single_account["key"], "codexAccountLabel": single_account["label"]} if single_account else {}),
            }
        )

    conv_rows.sort(key=lambda r: r["lastEpoch"], reverse=True)

    def build_subday_series(ev_list, start_ep, step_sec, count, mode):
        buckets = [
            {"uncached": 0, "cached": 0, "output": 0, "totalTokens": 0, "actualUSD": 0.0, "uncachedUSD": 0.0}
            for _ in range(count)
        ]
        end_ep = start_ep + count * step_sec
        for ep, inp, cc, out, act, unc in ev_list:
            if start_ep <= ep < end_ep:
                idx = int((ep - start_ep) // step_sec)
                if 0 <= idx < count:
                    b = buckets[idx]
                    b["uncached"] += inp
                    b["cached"] += cc
                    b["output"] += out
                    b["totalTokens"] += inp + cc + out
                    b["actualUSD"] += act
                    b["uncachedUSD"] += unc
        out_arr = []
        cum = 0
        for i, b in enumerate(buckets):
            cum += b["totalTokens"]
            t0 = datetime.fromtimestamp(start_ep + i * step_sec, tz=local_tz)
            t1 = datetime.fromtimestamp(start_ep + (i + 1) * step_sec, tz=local_tz)
            if mode == "today":
                lbl = t0.strftime("%H:%M")
                dt_txt = f"{t0.strftime('%H:%M')}–{t1.strftime('%H:%M')}"
            elif mode == "24h":
                lbl = t0.strftime("%H:%M")
                dt_txt = f"{t0.strftime('%m/%d %H:%M')}–{t1.strftime('%H:%M')}"
            else:
                lbl = t0.strftime("%m/%d")
                dt_txt = f"{t0.strftime('%m/%d %H:%M')}–{t1.strftime('%H:%M')}"
            out_arr.append({
                "date": dt_txt,
                "label": lbl,
                "uncached": b["uncached"],
                "cached": b["cached"],
                "output": b["output"],
                "totalTokens": b["totalTokens"],
                "cumTokens": cum,
                "actualUSD": round(b["actualUSD"], 4),
                "uncachedUSD": round(b["uncachedUSD"], 4),
            })
        return out_arr

    def rewindow_daily(day_slice):
        res = []
        cum = 0
        for d in day_slice:
            cum += d["totalTokens"]
            cp = dict(d)
            cp["cumTokens"] = cum
            res.append(cp)
        return res

    # Align sub-day grid endpoints cleanly to clock boundaries
    slot_5m_end = (int(now_epoch // 300) + 1) * 300
    slot_15m_end = (int(now_epoch // 900) + 1) * 900
    slot_1h_end = (int(now_epoch // 3600) + 1) * 3600
    today_start_ep = today_midnight.timestamp()
    today_15m_cnt = max(12, int((slot_15m_end - today_start_ep) // 900))
    today_1h_cnt = max(6, int((slot_1h_end - today_start_ep) // 3600))
    month_prefix = now_local.strftime("%Y-%m-")

    scopes_out = {}
    codex_account_scopes = {}
    for sc in all_scopes:
        all_b = builders[sc]["all"]
        grand_tot = all_b["inputTokens"] + all_b["cacheReadTokens"] + all_b["cacheWriteTokens"] + all_b["outputTokens"]
        series_tot = sum(daily_by_scope[sc][dk]["totalTokens"] for dk in daily_keys)
        running_cum = max(0, grand_tot - series_tot)
        series = []
        for dk in daily_keys:
            ditem = daily_by_scope[sc][dk]
            running_cum += ditem["totalTokens"]
            series.append(
                {
                    "date": ditem["date"],
                    "label": ditem["label"],
                    "uncached": ditem["uncached"],
                    "cached": ditem["cached"],
                    "output": ditem["output"],
                    "totalTokens": ditem["totalTokens"],
                    "cumTokens": running_cum,
                    "actualUSD": round(ditem["actualUSD"], 4),
                    "uncachedUSD": round(ditem["uncachedUSD"], 4),
                }
            )
        evs = recent_events[sc]
        month_slice = [x for x in series if x["date"].startswith(month_prefix)]
        built_scope = {
            "ranges": {rk: finalize_builder(builders[sc][rk]) for rk in range_defs},
            "dailySeries": series,
            "chart7d": rewindow_daily(series[-7:]),
            "charts": {
                "today_5m": build_subday_series(evs, slot_5m_end - 36 * 300, 300, 36, "today"),
                "today_15m": build_subday_series(evs, today_start_ep, 900, today_15m_cnt, "today"),
                "today_1h": build_subday_series(evs, today_start_ep, 3600, today_1h_cnt, "today"),
                "h24_15m": build_subday_series(evs, slot_15m_end - 96 * 900, 900, 96, "24h"),
                "h24_1h": build_subday_series(evs, slot_1h_end - 24 * 3600, 3600, 24, "24h"),
                "d7_6h": build_subday_series(evs, (today_midnight - timedelta(days=6)).timestamp(), 21600, 28, "7d"),
                "d7_1d": rewindow_daily(series[-7:]),
                "month_1d": rewindow_daily(month_slice),
                "all_30d": rewindow_daily(series[-30:]),
                "all_1d": series,
            },
        }
        if sc.startswith("codex::"):
            codex_account_scopes[sc.split("::", 1)[1]] = built_scope
        else:
            scopes_out[sc] = built_scope

    codex_fee = local_cfg.get("codexSubscriptionMonthlyUSD", 20.0)
    if not isinstance(codex_fee, (int, float)) or not 0 < codex_fee < float("inf"):
        codex_fee = 20.0

    task_count = 0
    if os.path.isdir(TASKS_DIR):
        try:
            task_count = len([x for x in os.listdir(TASKS_DIR) if not x.startswith(".")])
        except Exception:
            pass

    for row in detected_sources:
        account = row.pop("accountId", "")
        if account:
            row["accountSuffix"] = account[-8:]

    return {
        "updatedAt": now_local.strftime("%H:%M:%S"),
        "orSyncedAt": or_cache.get("syncedAt", ""),
        "orModelCount": or_cache.get("modelCount", 0),
        "pricingDay": price_snapshot["day"],
        "subscriptionName": local_cfg.get("subscriptionName", "Google AI Pro"),
        "subscriptionMonthlyUSD": float(local_cfg.get("subscriptionMonthlyUSD", 19.99)),
        "codexSubscriptionMonthlyUSD": codex_fee,
        "countsByApp": counts_by_app,
        "totalConversations": sum(counts_by_app.values()) - counts_by_app["xai"],
        "archivedConversations": archived_count,
        "geminiTaskWorkspaces": task_count,
        "launchAtLogin": os.environ.get("AI_USAGE_HUB_LAUNCH_AT_LOGIN") == "1",
        "privacyMode": bool(os.environ.get("AI_USAGE_HUB_PRIVACY") == "1" or local_cfg.get("privacyMode")),
        "scopes": scopes_out,
        "codexAccounts": list(codex_accounts.values()),
        "codexAccountScopes": codex_account_scopes,
        "detectedSources": detected_sources,
        "ranges": scopes_out["all"]["ranges"],
        **({"conversations": conv_rows} if include_conversations else {}),
        **({"xaiEvents": sorted(xai_events, key=lambda row: row[0], reverse=True)} if include_xai_events else {}),
    }


def xai_event_section(events):
    if not events:
        return ""
    names = sorted({row[4] for row in events}, key=str.casefold)
    options = "".join(f"<option>{escape(name)}</option>" for name in names)
    event_json = json.dumps([row[1:] for row in events], ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
    return f"""<section id="xai-events">
  <h2>{APP_LABELS['xai']} 逐条用量</h2>
  <p class="meta">按时间倒序。时间为本机时区，悬停可查看 CSV 原时间。Grok 4.7 Fast 按 xAI 官方费率折算，其余已匹配用量采用当日 OpenRouter 报价。</p>
  <p class="meta">Imagine 参考规格为 Image 2.0（Medium / 2K）与 Video 1.5（720p）。CSV 未标注实际规格，视频用量按秒解读。</p>
  <div class="event-tools">
    <label>模型 <select id="xai-model"><option value="">全部模型</option>{options}</select></label>
    <label>日期 <input type="date" id="xai-date"></label>
    <button id="xai-prev">上一页</button><button id="xai-next">下一页</button>
    <span id="xai-count" aria-live="polite"></span>
  </div>
  <table>
    <thead><tr><th>时间</th><th>产品</th><th>模型</th><th class="num">输入</th>
      <th class="num">缓存读</th><th class="num">缓存写</th><th class="num">输出</th>
      <th class="num">图片 / 视频用量</th><th class="num">等效金额</th></tr></thead>
    <tbody id="xai-events-body"></tbody>
  </table>
  <script type="application/json" id="xai-events-data">{event_json}</script>
  <script>
    (() => {{
      const data = JSON.parse(document.getElementById('xai-events-data').textContent);
      const model = document.getElementById('xai-model');
      const date = document.getElementById('xai-date');
      const prev = document.getElementById('xai-prev');
      const next = document.getElementById('xai-next');
      const body = document.getElementById('xai-events-body');
      const pageSize = 100;
      let page = 0;
      function render() {{
        const filtered = data.filter(row => (!model.value || row[3] === model.value) &&
          (!date.value || row[0].startsWith(date.value)));
        const pages = Math.max(1, Math.ceil(filtered.length / pageSize));
        page = Math.max(0, Math.min(page, pages - 1));
        const rows = filtered.slice(page * pageSize, (page + 1) * pageSize).map(row => {{
          const [time, rawTime, product, name, input, read, write, output, equivalent, rateModel, media] = row;
          const units = [
            media.images && `生成 ${{media.images}} 张`,
            media.imageInputs && `编辑输入 ${{media.imageInputs}} 张`,
            media.videoSeconds && `视频 ${{media.videoSeconds}} 秒`,
            media.videoInputs && `视频输入 ${{media.videoInputs}} 张`,
          ].filter(Boolean).join(' · ');
          const tr = document.createElement('tr');
          const values = [time, product, name, input, read, write, output, units || '—',
            equivalent === null ? '—' : '$' + equivalent.toFixed(4)];
          values.forEach((value, i) => {{
            const td = tr.insertCell();
            td.textContent = typeof value === 'number' ? value.toLocaleString('en-US') : value;
            if (i >= 3) td.className = 'num';
            if (i === 0) td.title = rawTime;
            if (i === 8 && rateModel) {{
              td.title = rateModel === '{GROK_FAST_RATE_MODEL}' ? 'xAI 官方报价 · Grok 4.7 Fast' : 'OpenRouter: ' + rateModel;
            }}
          }});
          return tr;
        }});
        body.replaceChildren(...rows);
        prev.disabled = page === 0;
        next.disabled = page === pages - 1;
        document.getElementById('xai-count').textContent =
          filtered.length.toLocaleString('en-US') + ' 条 · ' + (page + 1) + '/' + pages + ' 页';
      }}
      [model, date].forEach(el => el.addEventListener('change', () => {{ page = 0; render(); }}));
      prev.addEventListener('click', () => {{ --page; render(); }});
      next.addEventListener('click', () => {{ ++page; render(); }});
      render();
    }})();
  </script>
</section>"""


def write_html_report(payload):
    all_s = payload["scopes"]["all"]["ranges"]["all"]
    mon_s = payload["scopes"]["all"]["ranges"]["month"]

    def fmt_compact(n):
        if n >= 1_000_000_000:
            return f"{n / 1_000_000_000:.2f}B"
        if n >= 1_000_000:
            return f"{n / 1_000_000:.2f}M"
        if n >= 1_000:
            return f"{n / 1_000:.1f}K"
        return str(n)

    def api_amount(value, steps, unpriced):
        if steps and steps == unpriced:
            return "—"
        return f"${value:.2f}" + (" †" if unpriced else "")

    app_cards = []
    for ak, alabel in APP_LABELS.items():
        ar = payload["scopes"][ak]["ranges"]["all"]
        row_unit = "条账单记录" if ak == "xai" else "会话"
        app_cards.append(
            f"""<div class="card">
              <div class="k">{alabel} 累计等效 API</div>
              <div class="v">{api_amount(ar['actualUSD'], ar['steps'], ar['unpricedSteps'])}</div>
              <div class="s">{payload['countsByApp'][ak]} {row_unit} · {fmt_compact(ar['totalTokens'])} Tokens</div>
            </div>"""
        )

    trs = []
    privacy_on = bool(payload.get("privacyMode") or os.environ.get("AI_USAGE_HUB_PRIVACY") == "1")
    for idx, r in enumerate(payload.get("conversations", []), 1):
        raw_title = f"{r['appLabel']} Session #{idx}" if privacy_on and not r.get("codexProfile") else r["title"]
        safe_title = raw_title.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        arch_tag = ' <span class="arch">防删归档 / Archived</span>' if r["archived"] else ""
        trs.append(
            f"""<tr>
              <td><span class="app-pill app-{r['app']}">{r['appLabel']}</span></td>
              <td><div class="title">{safe_title}{arch_tag}</div><div class="sub">{r['lastTime']}</div></td>
              <td><span class="badge">{escape(r['models'])}</span></td>
              <td class="num">{'—' if r.get('codexProfile') else r['steps']}</td>
              <td class="num">{r['inputTokens']:,}</td>
              <td class="num">{r['cacheReadTokens']:,}</td>
              <td class="num">{r['outputTokens']:,}</td>
              <td class="num highlight">{api_amount(r['actualUSD'], r['steps'], r['unpricedSteps'])}</td>
              <td class="num muted">{api_amount(r['uncachedUSD'], r['steps'], r['unpricedSteps'])}</td>
            </tr>"""
        )

    profile_rows = [row for row in payload.get("conversations", []) if row.get("codexProfile")]
    profile_html = ""
    if profile_rows:
        entries = "".join(
            f"<tr><td>{row['lastTime']}</td><td class='num'>{escape(row['codexProfile'].get('displayed') or format(row['codexProfile']['official'], ','))}</td>"
            f"<td class='num'>{row['codexProfile']['local']:,}</td><td class='num'>"
            f"{row['inputTokens'] + row['cacheReadTokens'] + row['outputTokens']:,}</td>"
            f"<td class='num'>${row['actualUSD']:.2f}</td></tr>"
            for row in profile_rows
        )
        profile_html = ("<h2>Codex 官网活动 · 逐日补录</h2>"
            "<p class='meta'>官网用量按网页悬停提示的显示精度抄录。补录同日本机日志未覆盖的部分。Token 细分按本机同类任务的实测用量加权估算，金额按 GPT-6.1 Sol 的 OpenRouter 报价折算。</p>"
            "<table><thead><tr><th>日期</th><th class='num'>官网 Token</th><th class='num'>本机日志 Token</th>"
            "<th class='num'>补入 Token</th><th class='num'>等效金额</th></tr></thead><tbody>" + entries + "</tbody></table>")

    html = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<title>全平台 AI 编程工具本地 Token 总账本</title>
<style>
  :root {{ color-scheme: dark; }}
  body {{ font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", sans-serif; max-width: 1180px; margin: 34px auto; padding: 0 20px; background: #0d1017; color: #e6e9f2; }}
  h1 {{ font-size: 22px; margin-bottom: 6px; }}
  h2 {{ font-size: 18px; margin: 22px 0 8px; }}
  .event-tools {{ display:flex; align-items:center; gap:10px; flex-wrap:wrap; font-size:12px; }}
  .event-tools :is(select,input,button) {{ font:inherit; color:inherit; background:#1b2130; border:1px solid #334057; border-radius:6px; padding:5px 7px; }}
  .event-tools button:disabled {{ opacity:.5; }}
  .meta {{ color: #8c95aa; font-size: 13px; margin-bottom: 20px; }}
  .cards {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(165px, 1fr)); gap: 12px; margin-bottom: 16px; }}
  .card {{ background: #161b26; border: 1px solid #252c3d; border-radius: 12px; padding: 15px; }}
  .card .k {{ color: #8c95aa; font-size: 12px; margin-bottom: 6px; }}
  .card .v {{ font-size: 23px; font-weight: 700; font-variant-numeric: tabular-nums; }}
  .card .s {{ color: #6ee7b7; font-size: 12px; margin-top: 4px; }}
  table {{ width: 100%; border-collapse: collapse; background: #161b26; border-radius: 12px; overflow: hidden; border: 1px solid #252c3d; margin-top: 10px; }}
  th, td {{ padding: 11px 13px; border-bottom: 1px solid #202636; font-size: 12.5px; text-align: left; }}
  th {{ background: #1b2130; color: #9aa3b8; font-weight: 600; }}
  td.num, th.num {{ text-align: right; font-variant-numeric: tabular-nums; }}
  .title {{ font-weight: 500; color: #f1f4fb; }}
  .sub {{ font-size: 11px; color: #7a8399; margin-top: 2px; }}
  .badge {{ background: #232c42; color: #93c5fd; padding: 3px 7px; border-radius: 6px; font-size: 11px; }}
  .app-pill {{ padding: 3px 8px; border-radius: 6px; font-size: 11px; font-weight: 600; display: inline-block; }}
  .app-agy {{ background: rgba(59,130,246,0.2); color: #60a5fa; }}
  .app-claude {{ background: rgba(249,115,22,0.2); color: #fb923c; }}
  .app-codex {{ background: rgba(16,185,129,0.2); color: #34d399; }}
  .app-xai {{ background: rgba(20,184,166,0.2); color: #5eead4; }}
  .app-dsh {{ background: rgba(139,92,246,0.2); color: #a78bfa; }}
  .arch {{ background: #3b2f1e; color: #fbbf24; padding: 2px 6px; border-radius: 4px; font-size: 10px; margin-left: 6px; }}
  .highlight {{ color: #6ee7b7; font-weight: 600; }}
  .muted {{ color: #8c95aa; }}
</style>
</head>
<body>
  <h1>⚡ 全平台 AI 编程工具本地 Token 总账本</h1>
  <div class="meta">生成时间：{datetime.now().strftime("%Y-%m-%d %H:%M:%S")} · OpenRouter 价格表：{payload['orSyncedAt'] or "离线估算"} ({payload['orModelCount']} 个模型) · 历史按日锁价 · 全平台累计等效 API 价值：<b>${all_s['actualUSD']:.2f}</b>（本月 ${mon_s['actualUSD']:.2f}，无缓存原始标价 ${all_s['uncachedUSD']:.2f}）</div>
  <div class="cards">{''.join(app_cards)}</div>
  {"<p class='meta'>† 等效金额汇总已匹配报价的记录。未标型号的 Grok Bot 和 Imagine 文本按 Grok 4.7 折算。</p>" if payload.get("xaiEvents") else ""}
  {profile_html}
  {xai_event_section(payload.get("xaiEvents", []))}
  <h2>会话 / 账单摘要</h2>
  <table>
    <thead>
      <tr>
        <th>工具</th>
        <th>会话 / 账单摘要</th>
        <th>模型</th>
        <th class="num">步数 / 行数</th>
        <th class="num">新增输入</th>
        <th class="num">缓存命中/写入</th>
        <th class="num">输出/思考</th>
        <th class="num">等效 API 价值</th>
        <th class="num">无缓存标价</th>
      </tr>
    </thead>
    <tbody>{''.join(trs)}</tbody>
  </table>
</body>
</html>"""
    with open(REPORT_HTML_PATH, "w", encoding="utf-8") as f:
        f.write(html)
    return REPORT_HTML_PATH


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--import-xai-csv":
        try:
            if len(sys.argv) != 3:
                raise ValueError("Select one xAI unified usage CSV")
            result = import_xai_csv(sys.argv[2])
        except (OSError, ValueError, csv.Error, sqlite3.Error, UnicodeError) as error:
            print(json.dumps({"error": str(error)}, ensure_ascii=False))
            sys.exit(1)
        print(json.dumps(result))
        sys.exit(0)
    force_sync = "--sync-or" in sys.argv
    export_html = "--html" in sys.argv or "--export-html" in sys.argv
    payload = compute_payload(
        force_or_sync=force_sync,
        include_xai_events=export_html,
        include_conversations=export_html,
    )
    if export_html:
        print(write_html_report(payload))
    elif "--cli" in sys.argv:
        print(f"OpenRouter 定价库: {payload['orSyncedAt']} (共 {payload['orModelCount']} 模型)")
        for sc, name in [("all", "全平台总计"), *APP_LABELS.items()]:
            r_all = payload["scopes"][sc]["ranges"]["all"]
            r_mon = payload["scopes"][sc]["ranges"]["month"]
            print(f"[{name:16s}] 本月=${r_mon['actualUSD']:6.2f} | 累计=${r_all['actualUSD']:6.2f} (无缓存=${r_all['uncachedUSD']:7.2f}) | 总Token={r_all['totalTokens']:,}")
    else:
        print(json.dumps(payload, ensure_ascii=False))
