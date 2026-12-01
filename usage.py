"""Read the usage fields from Antigravity desktop 2.32 conversation databases."""

from bisect import bisect_right
from collections import defaultdict
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
import gzip
from hashlib import sha256
import json
import math
from pathlib import Path
import re
import sqlite3
from statistics import median
from tempfile import NamedTemporaryFile
from threading import Lock
import time
from urllib.error import URLError
from urllib.parse import unquote, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from pricing import DEFAULT_BOOK, current_at, load_book, model_id, title_key
from quota_history import estimate_quota, observed_cycle_start, read_history, record_quota, scope_for

ROOT = Path(__file__).resolve().parent
APP_DATA = Path.home() / ".gemini" / "antigravity"
TZ = timezone(timedelta(hours=8))
UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)
FX_CACHE = APP_DATA / "agy_usage_fx.json"
FX_CACHE_LOCK = Lock()
FALLBACK_FX = 7.10
DIRECT = build_opener(ProxyHandler({}))
MODEL_IDS = {
    1318: "gemini-3.8-flash", 1319: "gemini-3.8-flash", 1322: "gemini-3.8-flash",
    1418: "gemini-4-argon", 1419: "gemini-4-argon",
    1401: "claude-opus-5-5", 1035: "claude-sonnet-4-6",
}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *_):
        return None


LOOPBACK = build_opener(ProxyHandler({}), NoRedirect())


def varint(data, offset):
    value = 0
    for shift in range(0, 70, 7):
        if offset >= len(data):
            break
        byte = data[offset]
        offset += 1
        value |= (byte & 127) << shift
        if byte < 128:
            return value, offset
    raise ValueError("Invalid protobuf varint")


def wire_fields(data):
    offset = 0
    while offset < len(data):
        tag, offset = varint(data, offset)
        number, kind = divmod(tag, 8)
        if not number:
            raise ValueError("Invalid protobuf field")
        if kind == 0:
            value, offset = varint(data, offset)
        else:
            if kind == 2:
                size, offset = varint(data, offset)
            elif kind in (1, 5):
                size = 8 if kind == 1 else 4
            else:
                raise ValueError("Unsupported protobuf wire type")
            end = offset + size
            if end > len(data):
                raise ValueError("Truncated protobuf field")
            value, offset = data[offset:end], end
        yield number, value


def message(data, wanted):
    return {number: value for number, value in wire_fields(data or b"") if number in wanted}


def nested(fields, number, wanted):
    data = fields.get(number)
    return message(data, wanted) if isinstance(data, bytes) else {}


def read_number(fields, number):
    value = fields.get(number)
    return value if isinstance(value, int) and 0 <= value < 2**53 else None


def seconds(fields, number):
    value = nested(fields, number, (1, 2))
    if not value:
        return None
    return (read_number(value, 1) or 0) + (read_number(value, 2) or 0) / 1e9


def model_text(value):
    if not isinstance(value, bytes) or len(value) > 120:
        return ""
    return "".join(c for c in value.decode("utf-8", "replace") if c.isprintable())


@lru_cache(maxsize=512)
def model_label(value):
    cleaned = " ".join(re.sub(r"[()]", " ", value).casefold().split())
    return re.sub(r"\s+extra(?: high)?$", " xhigh", cleaned)


def model_family(value):
    return re.sub(r"\s+(?:low|medium|high|xhigh|thinking|fast|minimal)$", "", model_label(value))


def catalog_selection(catalog, label):
    """Match the desktop's visible label, including the selected thinking effort."""
    if not label:
        return {}
    if label in catalog:
        return {label: catalog[label]}
    normalized = model_label(label)
    exact = {key: entry for key, entry in catalog.items() if model_label(entry["label"]) == normalized}
    if exact:
        return exact
    if normalized.startswith("orchestrator "):
        planner = normalized.removeprefix("orchestrator ")
        exact = {key: entry for key, entry in catalog.items() if model_label(entry["label"]) == planner}
        if exact:
            return exact
    family = model_family(label)
    return {key: entry for key, entry in catalog.items()
            if family in entry.get("aliases", ()) or model_label(entry.get("group", {}).get("label", "")) == normalized}


def catalog_limit(entries):
    limits = {entry.get("limit") for entry in entries.values()}
    if len(limits) == 1:
        limit = next(iter(limits))
        if type(limit) is int and limit > 0:
            return limit
    return None


def model_runs(db):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='executor_metadata'").fetchone():
        return
    for (raw,) in db.execute("SELECT data FROM executor_metadata"):
        try:
            run = message(raw, (3, 9, 10))
            planner = nested(nested(run, 10, (1,)), 1, (1, 28, 60))
            executor = nested(planner, 60, (1,))
        except ValueError:
            continue
        planned, executing = read_number(planner, 1), read_number(executor, 1)
        yield run.get(9), read_number(run, 3), model_text(planner.get(28)), planned, executing


def executor_runs(db):
    return (run for run in model_runs(db) if run[3] and run[4] and run[3] != run[4])


def generation_details(db, model_runs_list):
    result = {}
    runs = {key: (planned, executing) for key, _, _, planned, executing in model_runs_list
            if key and planned and executing and planned != executing}
    for (raw,) in db.execute("SELECT data FROM gen_metadata"):
        indices = []
        chat_data = None
        planner_data = None
        execution = None
        for number, value in wire_fields(raw):
            if number == 1 and isinstance(value, bytes):
                chat_data = value
            elif number == 3 and isinstance(value, bytes):
                planner_data = value
            elif number == 4 and isinstance(value, bytes):
                execution = value
            elif number == 2:
                if isinstance(value, int):
                    indices.append(value)
                    continue
                offset = 0
                while offset < len(value):
                    index, offset = varint(value, offset)
                    indices.append(index)
        if not chat_data or not indices:
            continue
        chat = message(chat_data, (3, 4, 9, 11, 12, 19, 21, 22))
        planner = message(planner_data, (1, 60))
        actual_tag = read_number(chat, 3)
        executor_tag = read_number(nested(planner, 60, (1,)), 1)
        planner_tag = read_number(planner, 1)
        if (not executor_tag or not planner_tag) and execution in runs:
            planner_tag, executor_tag = runs[execution]
        phase = ("implementing" if actual_tag == executor_tag else "planning" if actual_tag == planner_tag else ""
                 ) if actual_tag and executor_tag and executor_tag != planner_tag else ""
        context = nested(nested(chat, 9, (10,)), 10, (1, 3, 4))
        breakdown = []
        for field, raw in wire_fields(context.get(3, b"")):
            if field != 1 or not isinstance(raw, bytes):
                continue
            group = message(raw, (1, 4))
            count = read_number(group, 4)
            if count is not None:
                breakdown.append({"name": model_text(group.get(1)), "tokens": count})
        response = model_text(chat.get(22)) or model_text(chat.get(19))
        details = (
            nested(chat, 4, (1, 7)),
            response,
            model_text(chat.get(21)),
            seconds(chat, 12),
            read_number(context, 1),
            read_number(context, 4),  # ContextWindowMetadata.max_context_tokens for this call.
            seconds(chat, 11),
            breakdown,
            actual_tag, phase,
        )
        for index in indices:
            result[index] = details
    return result


def readonly(path):
    return closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1))


def error_diagnostic(payload):
    """Read the diagnostic fields only. Never retain error bodies or headers."""
    try:
        error = nested(nested(message(payload, (24,)), 24, (3,)), 3, (2, 5, 9))
    except (ValueError, TypeError):
        return "", ""
    text = b" ".join(v for n in (2, 9) if isinstance(v := error.get(n), bytes)).decode("utf-8", "replace")
    codes = set(re.findall(r"No capacity available for model ([\w.-]+) on the server", text, re.I))
    try:
        body = json.loads(error[5]) if error.get(5) else {}
        for detail in body.get("error", {}).get("details", []):
            if detail.get("@type") == "type.googleapis.com/google.rpc.ErrorInfo":
                name = detail.get("metadata", {}).get("model")
                if isinstance(name, str) and re.fullmatch(r"[\w.-]{1,120}", name):
                    codes.add(name)
    except (ValueError, TypeError, AttributeError, UnicodeError):
        pass
    text = text.casefold()
    if "no capacity available" in text:
        reason = "服务端容量不足"
    elif "quota" in text and ("429" in text or "resource_exhausted" in text):
        reason = "额度受限"
    elif "deadline" in text or "timed out" in text:
        reason = "请求超时"
    elif "eof" in text or "stream was interrupted" in text or "connection reset" in text:
        reason = "连接或响应流中断"
    else:
        reason = ""
    return next(iter(codes)) if len(codes) == 1 else "", reason


def call_errors(db, details, runs):
    """Distinguish a model named in a failure from the target configured for its run."""
    errors = []
    matches = defaultdict(list)
    for index, detail in details.items():
        matches[id(detail)].append(index)
    assigned = set()
    targets = defaultdict(set)
    for key, _, name, planned, executing in runs:
        if key and name:
            targets[key].add((name, bool(planned and executing and planned != executing)))
    columns = {row[1] for row in db.execute("PRAGMA table_info(steps)")}
    payload_column = "step_payload" if "step_payload" in columns else "NULL"
    for index, raw, payload in db.execute(
        f"SELECT idx, metadata, {payload_column} FROM steps WHERE step_type=17 AND status=3 ORDER BY idx"
    ):
        try:
            metadata = message(raw, (1, 12))
            when = seconds(metadata, 1)
            moment = datetime.fromtimestamp(when, TZ) if when else None
        except (OSError, TypeError, ValueError, OverflowError):
            continue
        if not moment:
            continue
        detail = details.get(index)
        model = detail[1] if detail else ""
        marker = detail[0].get(7) if model else None
        key = id(detail) if model else None
        if key is not None and key in assigned:
            continue
        if key is not None:
            assigned.add(key)
        provider, reason = error_diagnostic(payload)
        source = "生成记录" if model else ""
        label = (detail[2] or model) if model else ""
        if provider:
            if provider != model:
                label = provider
            model, source = provider, "服务端错误"
        elif not model and len(candidates := targets.get(metadata.get(12), ())) == 1:
            model, composite = next(iter(candidates))
            label = model
            source = "编排目标 · 阶段未知" if composite else "请求目标"
            if composite and "orchestrator" not in model.casefold():
                label = "编排任务 · " + model
                model = "orchestration:" + model
        errors.append({
            "time": moment.isoformat(timespec="milliseconds"), "day": moment.date().isoformat(),
            "model": model, "label": label, "source": source, "reason": reason, "_message": marker,
            "_digest": sha256(str(index).encode("ascii") + b":" + raw).digest(),
            "_steps": matches[key] if key is not None else [],
        })
    return errors


def checkpoint_indexes(db):
    columns = {row[1] for row in db.execute("PRAGMA table_info(steps)")}
    payload = "step_payload" if "step_payload" in columns else "NULL"
    compacted = []
    for index, status, raw in db.execute(
        f"SELECT idx, status, {payload} FROM steps WHERE step_type=23 AND status IN (3,5) ORDER BY idx"
    ):
        try:
            summary = nested(message(raw, (30,)), 30, (5,))
        except ValueError:
            summary = {}
        # Cleared checkpoints retain their step but may have lost the old summary payload.
        if status == 5 or bool(summary.get(5)) or "step_payload" not in columns:
            compacted.append(index)
    return compacted


def conversation_rows(path, *, health=False, context=False):
    with readonly(path) as db:
        db.execute("BEGIN")
        runs = list(model_runs(db))
        details = generation_details(db, runs)
        rows = []
        snapshots = []
        checkpoints = set(checkpoint_indexes(db))
        # 15 = planner response, 23 = checkpoint (context compaction), 3 = completed.
        condition = "(status=3 OR step_type=15)" if context else "status=3"
        for index, step_type, status, raw in db.execute(
            f"SELECT idx, step_type, status, metadata FROM steps WHERE step_type IN (15, 23) AND {condition} ORDER BY idx"
        ):
            metadata = message(raw, (1, 8, 9))
            usage = nested(metadata, 9, (1, 2, 3, 4, 5, 7))
            when = seconds(metadata, 1)
            if not when:
                continue
            tag = read_number(usage, 1)
            uncached, output, written, cached = (read_number(usage, i) or 0 for i in (2, 3, 4, 5))
            marker, model, label, duration, used, limit, ttft, breakdown, actual_tag, phase = details.get(
                index, ({}, "", "", None, None, None, None, [], None, ""))
            if marker.get(7) and usage.get(7) and marker[7] != usage[7]:
                model, label, duration, used, limit = "", "", None, None, None
                ttft, breakdown = None, []
                actual_tag, phase = None, ""
            model_tag = actual_tag or tag
            model = model or MODEL_IDS.get(model_tag, f"model-{model_tag}" if model_tag else "unknown")
            moment = datetime.fromtimestamp(when, TZ)
            identity = {
                "time": moment.isoformat(timespec="milliseconds"),
                "day": moment.date().isoformat(), "step": index, "model": model, "label": label or model,
                "recorded_phase": ("compaction" if index in checkpoints else "checkpoint") if step_type == 23 else phase,
            }
            if context and step_type == 15 and (status == 3 or used is not None):
                snapshots.append({**identity, "context": used, "limit": limit, "breakdown": breakdown,
                                  "_model_tag": tag or read_number(marker, 1)})
            if status != 3 or not (uncached + cached + written + output):
                continue
            rows.append({
                **identity,
                "uncached": uncached, "cached": cached, "written": written, "output": output,
                "seconds": duration if duration and duration > 0 else None, "context": used,
                "limit": limit, "ttft": ttft, "breakdown": breakdown, "_message": usage.get(7),
                "_model_tag": actual_tag or tag, "_response_model": bool(details.get(index) and model == details[index][1]),
                "billed_time": datetime.fromtimestamp(seconds(metadata, 8) or when, TZ).isoformat(timespec="milliseconds"),
            })
        result = (rows, len(checkpoints), call_errors(db, details, runs)) if health else (rows, len(checkpoints))
        return (*result, snapshots) if context else result


def reference_cost(row, book=DEFAULT_BOOK):
    return cost_at_rate(row, book.rate(row))


def cost_at_rate(row, rate):
    if not rate:
        return None
    return (
        row["uncached"] * (rate.get("input") or 0) + row["cached"] * (rate.get("read") or 0)
        + row["written"] * (rate.get("write") or 0) + row["output"] * (rate.get("output") or 0)
    ) / 1_000_000


def savings_at_rate(row, rate):
    """Cached tokens are billed at the read rate instead of the input rate."""
    if not rate or rate.get("input") is None or rate.get("read") is None or rate["input"] <= rate["read"]:
        return None
    return row["cached"] * (rate["input"] - rate["read"]) / 1_000_000


def reference_total(rows, book=DEFAULT_BOOK):
    amounts = [amount for row in rows if (amount := reference_cost(row, book)) is not None]
    return math.fsum(amounts) if amounts else None


def read_fx_cache():
    try:
        data = json.loads(FX_CACHE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_fx_cache(**fields):
    try:
        with FX_CACHE_LOCK:
            data = read_fx_cache()
            data.update(fields)
            FX_CACHE.parent.mkdir(parents=True, exist_ok=True)
            FX_CACHE.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def latest_usd_cny():
    request = Request(
        "https://api.frankfurter.dev/v2/rate/USD/CNY",
        headers={"User-Agent": "Antigravity-Usage-Dashboard"},
    )
    try:
        with DIRECT.open(request, timeout=6) as response:
            quote = json.load(response)
        rate = quote["rate"]
        day = date.fromisoformat(quote["date"])
        if (quote["base"], quote["quote"]) == ("USD", "CNY") and type(rate) in (int, float) and 0 < rate < 100:
            write_fx_cache(latest={"rate": rate, "date": day.isoformat()})
            return {"rate": rate, "date": day.isoformat()}
    except (OSError, KeyError, ValueError, TypeError):
        pass
    cached = read_fx_cache().get("latest")
    if isinstance(cached, dict) and type(cached.get("rate")) in (int, float) and 0 < cached["rate"] < 100:
        return {"rate": cached["rate"], "date": str(cached.get("date") or ""), "cached": True}
    return None


def fetch_fx_history(bounds):
    start, last = bounds
    request = Request(
        f"https://api.frankfurter.dev/v1/{start}..{last}?base=USD&symbols=CNY",
        headers={"User-Agent": "Antigravity-Usage-Dashboard/1.0"},
    )
    try:
        with DIRECT.open(request, timeout=6) as response:
            rates = json.load(response)["rates"]
        result = {day: rate["CNY"] for day, rate in rates.items()
                  if isinstance(rate.get("CNY"), (int, float)) and 0 < rate["CNY"] < 100}
    except (OSError, URLError, AttributeError, KeyError, ValueError, TypeError):
        return {}
    if result:
        day, rate = max(result.items())
        write_fx_cache(range=list(bounds), rates=result, latest={"date": day, "rate": rate})
    return result


def cached_fx_history(bounds):
    cache = read_fx_cache()
    saved = cache.get("rates")
    latest = cache.get("latest")
    rate = latest.get("rate") if isinstance(latest, dict) else None
    fallback = rate if type(rate) in (int, float) and 0 < rate < 100 else FALLBACK_FX
    dates = day_keys(*bounds)
    rates = {}
    for day in dates:
        recorded = saved.get(day) if isinstance(saved, dict) else None
        if type(recorded) in (int, float) and 0 < recorded < 100:
            fallback = recorded
        rates[day] = fallback
    return rates


def count_tokens(row):
    return row["uncached"] + row["cached"] + row["written"] + row["output"]


def aggregate(rows):
    sums = {key: sum(row[key] for row in rows) for key in ("uncached", "cached", "written", "output")}
    total_input = sums["uncached"] + sums["cached"] + sums["written"]
    timed = [row for row in rows if row["seconds"]]
    priced = [row for row in rows if row["usd"] is not None]
    converted = [row for row in priced if row["cny"] is not None]
    saved = [amount for row in rows if (amount := row["_savings"]) is not None]
    return {
        **sums, "calls": len(rows), "total": total_input + sums["output"],
        "hit": sums["cached"] / total_input if total_input else None,
        "speed": sum(row["output"] for row in timed) / sum(row["seconds"] for row in timed) if timed else None,
        "timed": len(timed), "usd": math.fsum(row["usd"] for row in priced) if priced else None,
        "cny": math.fsum(row["cny"] for row in converted) if converted else None,
        "priced": len(priced), "converted": len(converted), "unpriced": len(rows) - len(priced),
        "priced_tokens": sum(count_tokens(row) for row in priced),
        "savings": math.fsum(saved) if saved else None,
    }


def heatmap_key(row, hourly):
    return row["time"][:13].replace("T", " ") + ":00" if hourly else row["day"]


def day_keys(first, last):
    begin, end = date.fromisoformat(first), date.fromisoformat(last)
    return [(begin + timedelta(days=offset)).isoformat() for offset in range((end - begin).days + 1)]


def health_period(now, window):
    if window == "24h":
        begin = now - timedelta(hours=24)
        first = begin.replace(minute=0, second=0, microsecond=0)
        size = int((now - first) // timedelta(hours=1)) + 1
        buckets = [(first + timedelta(hours=idx)).strftime("%Y-%m-%d %H:00") for idx in range(size)]
    else:
        begin = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        next_month = (begin + timedelta(days=31)).replace(day=1)
        buckets = [(begin + timedelta(days=idx)).date().isoformat() for idx in range((next_month - begin).days)]
    return begin.isoformat(timespec="seconds"), now.isoformat(timespec="seconds"), buckets


def dashboard_model_names(catalog, rows):
    """Use picker group names and order for the dashboard's presentation groups."""
    catalog = catalog or {}
    groups = {entry["label"]: entry["group"] for entry in catalog.values() if "group" in entry}
    by_id, by_label, order = {}, {}, {}
    for key, entry in catalog.items():
        label = entry["label"]
        group = groups.get(label)
        name = group["label"] if group else label
        if name == key:
            continue
        by_id[key] = name
        by_label[model_label(label)] = name
        by_label[model_label(name)] = name
        if group:
            by_id[group["id"]] = name
        order.setdefault(name, len(order))

    def picker_name(row):
        return (by_id.get(row["model"]) or by_label.get(model_label(row.get("label") or ""))
                or by_id.get(MODEL_IDS.get(row.get("_model_tag"))))

    observed = defaultdict(set)
    for row in rows:
        name = picker_name(row)
        if name:
            observed[row["model"]].add(name)
            if row.get("_model_tag") is not None:
                observed[f'model-{row["_model_tag"]}'].add(name)
    aliases = {key: next(iter(names)) for key, names in observed.items() if len(names) == 1}

    def name_of(row):
        model = row["model"]
        if not model:
            return ""
        return picker_name(row) or aliases.get(model) or row.get("label") or model

    return name_of, order


def attribute_missing_models(rows):
    observed = defaultdict(set)
    workers = defaultdict(set)
    for row in rows:
        if row.get("_response_model") and row.get("_model_tag"):
            key = row["day"], row["_model_tag"], row.get("recorded_phase")
            observed[key].add(row["model"])
            if row["label"].casefold().endswith(" (orchestrator)"):
                workers[(row["day"], row["_model_tag"], row["model"])].add(row["label"])
    for row in rows:
        if not row.get("_model_tag"):
            continue
        if not row.get("_response_model"):
            key = row["day"], row["_model_tag"], row.get("recorded_phase")
            matches = observed[key]
            if len(matches) == 1:
                row["model"] = next(iter(matches))
                if row["label"].startswith("model-") or row["label"] == "unknown":
                    row["label"] = row["model"]
        if row.get("recorded_phase") == "implementing" and "worker" in row["model"].casefold():
            labels = workers[(row["day"], row["_model_tag"], row["model"])]
            if len(labels) == 1:
                row["label"] = next(iter(labels))


def call_health(rows, errors, buckets, hourly, included, name_of, order):
    by_model = defaultdict(dict)
    identities = defaultdict(set)
    failures = [error for error in errors if error["model"]]
    # A generation can link a completed planner step and an error step together.
    # Count it once as an error in the heatmap while preserving logged usage.
    failed_steps = {(error["id"], step) for error in failures for step in error["_steps"]}
    failed_messages = {error["_message"] for error in failures if error["_message"]}

    def cell(row):
        model = name_of(row)
        if row["model"]:
            identities[model].add(row["model"])
        key = heatmap_key(row, hourly)
        return by_model[model].setdefault(key, {"done": 0, "errors": 0, "slow": 0, "ttft": []})

    for row in rows:
        if ((row["id"], row["step"]) in failed_steps
                or row.get("_health_message") in failed_messages):
            continue
        target = cell(row)
        target["done"] += 1
        first_token = row.get("ttft")
        if first_token is not None:
            target["ttft"].append(first_token)
            target["slow"] += first_token >= 10
    for error in errors:
        if included(error):
            point = cell(error)
            point["errors"] += 1
            if error.get("source") in ("请求目标", "编排目标 · 阶段未知"):
                point["target_only"] = point.get("target_only", 0) + 1

    models = []
    for label, cells in by_model.items():
        for point in cells.values():
            samples = sorted(point.pop("ttft"))
            middle = len(samples) // 2
            point["timed"] = len(samples)
            point["median_ttft"] = round((samples[middle] + samples[(len(samples) - 1) // 2]) / 2, 2) if samples else None
        models.append({"label": label, "ids": sorted(identities[label]), "cells": cells,
                       "count": sum(cell["done"] + cell["errors"] for cell in cells.values())})
    models.sort(key=lambda model: (not model["label"], order.get(model["label"], len(order)),
                                   -model["count"], model["label"]))
    used_buckets = {key for model in models for key in model["cells"]}
    columns = sorted(set(buckets) | used_buckets) if models else []
    return {"buckets": columns, "models": models}


def usage_heatmap(by_model, models, buckets, hourly, *, billed=False):
    cards = []
    for model in models:
        label = model["model"]
        groups = defaultdict(list)
        for row in by_model[label]:
            key = row.get("billed_time", row["time"])[:10] if billed else heatmap_key(row, hourly)
            groups[key].append(row)
        cells = {}
        for stamp, rows in groups.items():
            dollars = [row["usd"] for row in rows if row["usd"] is not None]
            yuan = [row["cny"] for row in rows if row["cny"] is not None]
            cells[stamp] = {
                "total": sum(map(count_tokens, rows)),
                "calls": len(rows),
                "usd": math.fsum(dollars) if dollars else None,
                "cny": math.fsum(yuan) if yuan else None,
                "unpriced": len(rows) - len(dollars),
            }
        cards.append({"label": label, "ids": model["ids"], "cells": cells})
    observed = {stamp for card in cards for stamp in card["cells"]}
    return {"buckets": sorted(set(buckets) | observed), "models": cards,
            "granularity": "hour" if hourly else "day"}


def conversation_projects(app_data):
    try:
        with readonly(app_data / "conversation_summaries.db") as db:
            records = db.execute("SELECT conversation_id, project_id, workspace_uris FROM conversation_summaries").fetchall()
            try:
                names = dict(db.execute("SELECT conversation_id, project FROM conversations_fts WHERE project <> ''"))
            except sqlite3.Error:
                names = {}
    except (OSError, sqlite3.Error):
        return {}, {}
    by_session, projects = {}, {}
    for session, project, workspaces in records:
        key = project or "unassigned"
        by_session[session] = key
        if session in names or key not in projects:
            uri = re.search(r"file://[^\s\"\],]+", workspaces or "")
            fallback = unquote(urlsplit(uri[0]).path).rstrip("/").rsplit("/", 1)[-1] if uri else ""
            projects[key] = (names.get(session) or fallback or key[:8]) if project else "未归属项目"
    return by_session, projects


def quota_period(snapshot, group_name, window, app_data=APP_DATA):
    group = next((item for item in (snapshot or {}).get("groups", []) if item["name"] == group_name), None)
    bucket = next((item for item in group["buckets"] if item["window"] == window), None) if group else None
    try:
        end = datetime.fromisoformat(bucket["reset"]).astimezone(TZ)
    except (KeyError, TypeError, ValueError):
        return None
    start = end - (timedelta(hours=5) if window == "5h" else timedelta(days=7))
    if not start <= datetime.now(TZ) < end:
        return None
    try:
        observed = observed_cycle_start(app_data / "plugin_data" / "agy-usage" / "quota-samples.json",
                                       (snapshot or {}).get("_sample_scope"), bucket.get("id"), bucket["reset"], start)
    except (TypeError, ValueError):
        observed = None
    if observed is not None:
        start = observed.astimezone(TZ)
    remaining = bucket["remaining"]
    return {"start": start.isoformat(timespec="milliseconds"), "end": end.isoformat(timespec="milliseconds"),
            "group": group_name, "window": window, "remaining": remaining, "used": 1 - remaining if remaining is not None else None,
            "bucket": bucket.get("id"), "reset": bucket["reset"],
            "boundary": "observed-reset" if observed else "reset-minus-duration"}


def gemini_comparison(catalog, rows, prices, day):
    routes = current_at(prices.routes, day) or {}
    options = {}
    for key, entry in (catalog or {}).items():
        if not entry.get("selectable"):
            continue
        label = entry["label"]
        group = entry.get("group", {})
        route = routes.get(title_key(label))
        if not (re.search(r"\bgemini\b", label, re.I) or key.startswith("gemini-")
                or route and any(name.startswith("gemini-") for name in route)):
            continue
        composite = bool(route or "orchestrator" in (key + " " + label).lower())
        ids = route if composite else [next((name for name in
            (key, group.get("id"), model_id(group.get("label") or label)) if name in prices.models), None)]
        phases = [{"model": name, "rates": current_at(prices.models.get(name, {}), day) or None}
                  for name in ids or []]
        options[key] = {"label": label, "effort": entry.get("effort", ""), "limit": entry.get("limit"),
                        "composite": composite, "phases": phases}

    samples = defaultdict(list)
    for row in rows:
        if row["model"] in options and row.get("recorded_phase") not in ("compaction", "checkpoint"):
            samples[row["model"]].append(row)
    for key, item in options.items():
        group = samples[key]
        timed = [r for r in group if r.get("seconds") and r["output"] > 0]
        ttft = [r["ttft"] for r in group if r.get("ttft") is not None and r["ttft"] > 0]
        item.update(calls=len(group), timed=len(timed), ttft_n=len(ttft),
                    speed=sum(r["output"] for r in timed) / sum(r["seconds"] for r in timed) if timed else None,
                    ttft=median(ttft) if ttft else None)
    return list(options.values())


def report_options(filters, snapshot, app_data=APP_DATA):
    window = filters.get("cycle", "")
    period = quota_period(snapshot, filters.get("quota_group", ""), window, app_data) if window in ("5h", "weekly") else None
    if window and period is None:
        raise ValueError("当前额度组尚无有效的重置时间，请切换日期范围")
    origin = filters.get("request_origin", "")
    bucket = filters.get("request_bucket", "")
    group = json.loads(filters.get("request_group") or "[]")
    if origin not in ("", "health", "usage") or (origin and (
        not re.fullmatch(r"\d{4}-\d{2}-\d{2}(?: \d{2}:00)?", bucket)
        or not isinstance(group, list) or len(group) > 200
        or not all(isinstance(name, str) and len(name) <= 200 for name in group)
    )):
        raise ValueError("调用明细的热力图筛选无效")
    return {"project": filters.get("project", ""), "period": period, "quota": snapshot,
            "comparison_view": filters.get("comparison_view") in (True, "1"),
            "sessions_view": filters.get("sessions_view") in (True, "1"),
            "request_view": filters.get("request_view") in (True, "1"),
            "request_model": filters.get("request_model", ""), "request_status": filters.get("request_status", ""),
            "request_page": int(filters.get("request_page") or 0),
            "request_origin": origin, "request_bucket": bucket, "request_group": group if origin else (),
            "quota_view": filters.get("quota_view") in (True, "1")}


def quota_dashboard(rows, snapshot, catalog, app_data):
    groups = (snapshot or {}).get("groups", [])
    matches = quotas_by_model(groups, {row["label"] for row in rows}, catalog)
    by_pool = defaultdict(list)
    for row in rows:
        if match := matches.get(row["label"]):
            by_pool[match["group"]].append(row)
    result = {}
    for group in groups:
        name = group["name"]
        for bucket in group["buckets"]:
            period = quota_period(snapshot, name, bucket["window"], app_data)
            if period is None:
                continue
            matching = [row for row in by_pool[name] if period["start"] <= row.get("billed_time", row["time"]) < period["end"]]
            detail = aggregate(matching)
            try:
                calibrated = estimate_quota(app_data / "plugin_data" / "agy-usage" / "quota-samples.json",
                                            snapshot.get("_sample_scope"), period, matching)
            except (TypeError, KeyError, ValueError):
                calibrated = None
            result.setdefault(name, {})[bucket["window"]] = {"start": period["start"], "boundary": period["boundary"],
                "total": detail["total"], "calls": detail["calls"], "usd": detail["usd"], "calibration": calibrated}
    return result


def request_diagnostics(rows, errors, prices, app_data, names, titles, model, status, page,
                        *, origin="", bucket="", group=(), billed=False):
    records, previous, checkpoints = [], {}, {}
    models = set()
    by_step = {(item["id"], step): index for index, item in enumerate(errors) for step in item["_steps"]}
    by_message = {item["_message"]: index for index, item in enumerate(errors) if item["_message"]}
    matched_errors = set()
    usage_drill = origin == "usage"
    hourly = len(bucket) > 10
    group = set(group)

    def accepts(row, name, kind):
        if bucket:
            row_bucket = row.get("billed_time", row["time"])[:10] if billed and usage_drill else heatmap_key(row, hourly)
            if row_bucket != bucket or (group and name not in group):
                return False
        models.add(name)
        if status and status != kind:
            return False
        return not model or model == name

    for row in rows:
        model_name = names(row)
        phase = prices.route_phase(row)
        key = row["id"], row["model"], phase
        prior = previous.get(key)
        error = by_message.get(row.get("_health_message"), by_step.get((row["id"], row["step"])))
        kind = "error" if error is not None else "success"
        if error is None:
            previous[key] = row
        else:
            previous.pop(key, None)
            if error in matched_errors and not usage_drill:
                continue
            matched_errors.add(error)
            if not usage_drill:
                model_name = names(errors[error]) or "模型未知"
        current = row["cached"] + row["uncached"] + row["written"]
        if kind == "success" and prior and prior["cached"] >= 4000:
            total = prior["cached"] + prior["uncached"] + prior["written"]
            gap = datetime.fromisoformat(row["time"]) - datetime.fromisoformat(prior["time"])
            if (0 <= gap.total_seconds() <= 180 and current >= max(4000, total * .6)
                    and prior["cached"] / total >= .5 and row["cached"] / current < .2
                    and row["cached"] < prior["cached"] * .5):
                if row["id"] not in checkpoints:
                    try:
                        with readonly(app_data / "conversations" / (row["id"] + ".db")) as db:
                            checkpoints[row["id"]] = checkpoint_indexes(db)
                    except (OSError, sqlite3.Error):
                        checkpoints[row["id"]] = None
                steps = checkpoints[row["id"]]
                if steps is not None and bisect_right(steps, prior["step"]) == bisect_right(steps, row["step"]):
                    kind = "cache"
        diagnostic = errors[error] if error is not None else {}
        record_source = diagnostic if diagnostic and not usage_drill else row
        if accepts(record_source, model_name, kind):
            record = {k: row[k] for k in ("id", "time", "label", "uncached", "cached", "written", "output", "seconds", "ttft", "usd", "cny")}
            label = (diagnostic.get("label") or model_name) if diagnostic and not usage_drill else record["label"]
            records.append(record | {"phase": phase, "status": kind, "model": model_name, "label": label,
                                     "time": record_source["time"], "id": record_source["id"],
                                     "source": diagnostic.get("source"), "reason": diagnostic.get("reason"),
                                     "recorded_model": row["model"],
                                     "billing_model": prices.model(row) if row["usd"] is not None else None})
    for index, item in enumerate(errors if not usage_drill else ()):
        name = names(item) or "模型未知"
        if index not in matched_errors and accepts(item, name, "error"):
            records.append({"id": item["id"], "time": item["time"], "label": item.get("label") or name,
                            "source": item.get("source"), "reason": item.get("reason"),
                            "status": "error", "model": name})
    contributors = []
    if usage_drill:
        sessions = defaultdict(list)
        for row in records:
            sessions[row["id"]].append(row)
        for cid, items in sessions.items():
            costs = [row["usd"] for row in items if row["usd"] is not None]
            contributors.append({"id": cid, "title": titles.get(cid) or cid[:8], "calls": len(items),
                                 "tokens": sum(map(count_tokens, items)), "usd": math.fsum(costs) if costs else None})
    records.sort(key=lambda row: row["time"], reverse=True)
    export_days = {}
    for row in records:
        stamp = bucket if bucket else row["time"][:10]
        entry = export_days.setdefault(stamp, {"day": stamp, "calls": 0, "errors": 0, "total": 0,
                                                "usd": None, "cny": None, "unpriced": 0})
        entry["calls"] += 1
        entry["errors"] += row["status"] == "error"
        if "uncached" in row:
            entry["total"] += count_tokens(row)
            entry["unpriced"] += row["usd"] is None
            for key in ("usd", "cny"):
                if row[key] is not None:
                    entry[key] = (entry[key] or 0) + row[key]
    offset = min(max(0, page) * 60, max(0, (len(records) - 1) // 60 * 60))
    result = records[offset:offset + 60]
    for row in result:
        row["session_title"] = titles.get(row["id"]) or row["id"][:8]
    return {"rows": result, "total": len(records), "page": offset // 60, "page_size": 60, "models": sorted(models),
            "contributors": contributors, "export_days": sorted(export_days.values(), key=lambda row: row["day"])}


def encode_history_bytes(value):
    if isinstance(value, bytes):
        return {"bytes": value.hex()}
    raise TypeError(f"Unexpected usage cache value: {type(value).__name__}")


def decode_history_bytes(value):
    return bytes.fromhex(value["bytes"]) if value.keys() == {"bytes"} else value


class Usage:
    def __init__(self, app_data=APP_DATA, *, persist_history=False, fx_executor=None):
        self.app_data = app_data
        self.cached = {}
        self.compactions = {}
        self.errors = {}
        self.contexts = {}
        # Increment the cache filename when the persisted row or fingerprint format changes.
        self.history_file = app_data / "agy_usage_history_v4.json.gz" if persist_history else None
        self.history_loaded = False
        self.history_dirty = False
        self.history_write_due = 0
        self.fx_range = None
        self.fx_rates = {}
        self.fx_checked = 0
        self.fx_fallback = False
        self.fx_executor = fx_executor
        self.fx_job = None

    def load_history(self):
        self.history_loaded = True
        try:
            with gzip.open(self.history_file, "rt", encoding="utf-8") as stream:
                records = json.load(stream, object_hook=decode_history_bytes)
            restored = {}
            for key, (version, rows, compactions, errors) in records.items():
                if not UUID.fullmatch(key):
                    continue
                if type(compactions) is not int or not isinstance(rows, list) or not isinstance(errors, list):
                    return
                path = self.app_data / "conversations" / (key + ".db")
                restored[path] = (tuple(version), rows, compactions, errors)
            for path, (version, rows, compactions, errors) in restored.items():
                self.cached[path] = (version, rows)
                self.compactions[path.stem] = compactions
                self.errors[path] = errors
        except (OSError, EOFError, ValueError, TypeError, AttributeError):
            pass

    def save_history(self):
        records = {path.stem: (version, rows, self.compactions[path.stem], self.errors[path])
                   for path, (version, rows) in self.cached.items()}
        target = None
        try:
            payload = json.dumps(records, ensure_ascii=False, separators=(",", ":"), default=encode_history_bytes)
            with NamedTemporaryFile(dir=self.history_file.parent, prefix=".agy-usage-history-", delete=False) as stream:
                target = Path(stream.name)
                stream.write(gzip.compress(payload.encode("utf-8"), compresslevel=1))
            target.replace(self.history_file)
            self.history_dirty = False
        except OSError:
            pass
        finally:
            if target is not None:
                try:
                    target.unlink(missing_ok=True)
                except OSError:
                    pass

    def read_conversation(self, path, *, context=False):
        stat = path.stat()
        wal = path.with_suffix(".db-wal")
        try:
            wal_stat = wal.stat()
        except FileNotFoundError:
            wal_stat = None
        version = (stat.st_ino, stat.st_mtime_ns, stat.st_size, wal_stat.st_ino if wal_stat else 0,
                   wal_stat.st_mtime_ns if wal_stat else 0, wal_stat.st_size if wal_stat else 0)
        if (path not in self.cached or version != self.cached[path][0] or context and path not in self.contexts):
            rows, compactions, errors, *snapshots = conversation_rows(path, health=True, context=context)
            self.cached[path] = (version, rows)
            self.compactions[path.stem] = compactions
            self.errors[path] = errors
            self.history_dirty = True
            if context:
                self.contexts[path] = snapshots[0]
            else:
                self.contexts.pop(path, None)
        return self.cached[path][1]

    def scan(self, *, health=False):
        titles = {}
        try:
            with readonly(self.app_data / "conversation_summaries.db") as db:
                titles = dict(db.execute("SELECT conversation_id, title FROM conversation_summaries"))
        except sqlite3.Error:
            pass
        paths = sorted(p for p in (self.app_data / "conversations").glob("*.db") if UUID.fullmatch(p.stem))
        if self.history_file and not self.history_loaded:
            self.load_history()
        rows, problems = [], 0
        seen = set()
        errors, seen_errors, seen_failed_messages = [], set(), set()
        for path in paths:
            try:
                entries = self.read_conversation(path)
            except (OSError, sqlite3.Error, ValueError, TypeError, OverflowError):
                problems += 1
                continue
            for entry in entries:
                marker = entry["_message"]
                if marker and marker in seen:
                    continue
                if marker:
                    seen.add(marker)
                row = entry.copy()
                row.pop("_message")
                row["id"] = path.stem
                if health:
                    row["_health_message"] = marker
                rows.append(row)
            if health:
                for error in self.errors.get(path, ()):
                    marker = error["_message"]
                    digest = error["_digest"]
                    if digest in seen_errors or marker and marker in seen_failed_messages:
                        continue
                    seen_errors.add(digest)
                    if marker:
                        seen_failed_messages.add(marker)
                    errors.append({**error, "id": path.stem})
        if self.history_file:
            for obsolete in self.cached.keys() - set(paths):
                self.cached.pop(obsolete)
                self.compactions.pop(obsolete.stem)
                self.errors.pop(obsolete)
                self.contexts.pop(obsolete, None)
                self.history_dirty = True
            if self.history_dirty and time.monotonic() >= self.history_write_due:
                self.history_write_due = time.monotonic() + 60
                self.save_history()
        rows.sort(key=lambda row: (row["time"], row["step"]))
        attribute_missing_models(rows)
        if not health:
            for row in rows:
                row.pop("_model_tag", None)
                row.pop("_response_model", None)
        result = rows, titles, len(paths), problems
        return (*result, errors) if health else result

    def week_reference_usd(self):
        today = datetime.now(TZ).date()
        first = (today - timedelta(days=6)).isoformat()
        last = today.isoformat()
        rows, _, _, problems = self.scan()
        in_range = [row for row in rows if first <= row["day"] <= last]
        if not in_range and not problems:
            return 0
        return reference_total(in_range, load_book(self.app_data))

    def load_rates(self, first, last):
        bounds = (date.fromisoformat(first) - timedelta(days=7)).isoformat(), last
        if bounds != self.fx_range:
            self.fx_range, self.fx_checked = bounds, 0
            self.fx_rates, self.fx_fallback = cached_fx_history(bounds), True
        if self.fx_job is not None and self.fx_job[1].done():
            requested, job = self.fx_job
            self.fx_job = None
            if requested == bounds:
                rates = job.result()
                self.fx_checked = time.monotonic()
                self.fx_rates, self.fx_fallback = (rates, False) if rates else (cached_fx_history(bounds), True)
        if self.fx_checked and time.monotonic() - self.fx_checked < (60 if self.fx_fallback else 1800):
            return
        if self.fx_executor is not None:
            if self.fx_job is None:
                self.fx_job = bounds, self.fx_executor.submit(fetch_fx_history, bounds)
            return
        rates = fetch_fx_history(bounds)
        self.fx_checked = time.monotonic()
        self.fx_rates, self.fx_fallback = (rates, False) if rates else (cached_fx_history(bounds), True)

    def report(self, start="", end="", conversation="", convert=False, only=False, catalog=None,
               hours=0, day=False, *, health=False, health_window="", project="", period=None, quota=None,
               request_view=False, request_model="", request_status="", request_page=0, quota_view=False,
               comparison_view=False, sessions_view=False, request_origin="", request_bucket="", request_group=()):
        start = date.fromisoformat(start).isoformat() if start else ""
        end = date.fromisoformat(end).isoformat() if end else ""
        if start and end and start > end:
            raise ValueError("开始日期晚于结束日期")
        if conversation and not UUID.fullmatch(conversation):
            raise ValueError("会话 ID 格式无效")
        hours = max(0, min(int(hours or 0), 168))
        moment_now = datetime.now(TZ)
        prices = load_book(self.app_data)
        if day:
            start = end = moment_now.strftime("%Y-%m-%d")
            cutoff = moment_now.strftime("%Y-%m-%dT00:00:00")
            hours = 24
        else:
            cutoff = ((moment_now - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%S")
                      if hours else "")
        rows, titles, scanned, problems, *error_data = self.scan(health=health)
        by_project_id, project_names = conversation_projects(self.app_data)
        if period:
            start, end = period["start"][:10], min(period["end"][:10], moment_now.date().isoformat())
        first, last = (rows[0]["day"], rows[-1]["day"]) if rows else ("", "")
        if convert and first:
            self.load_rates(first, last)
        fx_days = sorted(self.fx_rates) if convert else []
        by_session, daily, by_model = defaultdict(list), defaultdict(list), defaultdict(list)
        hourly = defaultdict(list)
        calendar = defaultdict(list)
        filtered = []
        project_rows = defaultdict(list)
        cycle_rows = []
        def matches_project(row):
            return not project or by_project_id.get(row["id"], "unassigned") == project

        selected = conversation or next((row["id"] for row in reversed(rows) if matches_project(row)), "")
        pool_map = {}
        if period:
            labels = {row["label"] for row in rows}
            if health:
                labels.update(error["label"] for error in error_data[0] if error["label"])
            pool_map = quotas_by_model((quota or {}).get("groups", []), labels, catalog)

        def in_cycle(row):
            return (period["start"] <= row.get("billed_time", row["time"]) < period["end"]
                    and pool_map.get(row.get("label"), {}).get("group") == period["group"])

        def included(row):
            if only and row["id"] != selected:
                return False
            if period:
                return in_cycle(row)
            return not ((start and row["day"] < start) or (end and row["day"] > end)
                        or (cutoff and row["time"][:19] < cutoff))

        if health:
            name_of, model_order = dashboard_model_names(catalog, rows)

        for row in rows:
            price = prices.rate(row)
            amount = cost_at_rate(row, price)
            pos = bisect_right(fx_days, row["day"])
            fx_day = fx_days[pos - 1] if pos else None
            if fx_day and (date.fromisoformat(row["day"]) - date.fromisoformat(fx_day)).days > 7:
                fx_day = None
            rate = self.fx_rates[fx_day] if fx_day else None
            row.update(usd=amount, cny=amount * rate if amount is not None and rate else None,
                       _savings=savings_at_rate(row, price),
                       fx_date=fx_day, fx_rate=rate)
            by_session[row["id"]].append(row)
            calendar[row["day"]].append(row)
            if period and in_cycle(row):
                cycle_rows.append(row)
            if not included(row):
                continue
            project_rows[by_project_id.get(row["id"], "unassigned")].append(row)
            if not matches_project(row):
                continue
            filtered.append(row)
            daily[row.get("billed_time", row["time"])[:10] if period else row["day"]].append(row)
            hourly[row["time"][:13].replace("T", " ") + ":00"].append(row)
            by_model[name_of(row) if health else row["model"]].append(row)
        daily_filled = []
        if daily or start or end:
            low = start or (min(daily) if daily else "")
            high = end or (max(daily) if daily else "")
            if low and high:
                daily_filled = [(key, daily.get(key) or []) for key in day_keys(low, high)]
        sessions = []
        for key, group in by_session.items():
            summary = aggregate(group)
            sessions.append({
                "id": key, "title": titles.get(key) or key[:8], "updated": group[-1]["time"],
                "project": by_project_id.get(key, "unassigned"),
                "calls": len(group), "compactions": self.compactions.get(key, 0),
                "total": summary["total"], "usd": summary["usd"],
                "cny": summary["cny"], "unpriced": summary["unpriced"],
            })
        sessions.sort(key=lambda item: item["updated"], reverse=True)
        scoped_errors = [item for item in (error_data[0] if health else [])
                         if included(item) and matches_project(item)] if request_view or sessions_view else []
        session_usage = None
        if sessions_view:
            groups = defaultdict(list)
            error_counts = defaultdict(int)
            for item in scoped_errors:
                error_counts[item["id"]] += 1
            for row in filtered:
                groups[row["id"]].append(row)
            by_id = {item["id"]: item for item in sessions}
            session_usage = []
            for cid in groups.keys() | error_counts.keys():
                items = groups[cid]
                item = by_id.get(cid, {"id": cid, "title": titles.get(cid) or cid[:8], "updated": "",
                                       "compactions": self.compactions.get(cid, 0)})
                times = [row["seconds"] for row in items if row["seconds"]
                         and row.get("recorded_phase") not in ("checkpoint", "compaction")]
                session_usage.append({**item, **aggregate(items), "model_seconds": sum(times) if times else None,
                                      "errors": error_counts[cid]})
            session_usage.sort(key=lambda item: (item["updated"], item["id"]), reverse=True)
        session_rows = by_session.get(selected, [])
        latest = None
        if session_rows:
            row = session_rows[-1]
            models = catalog or {}
            matches = catalog_selection(models, row["model"]) or catalog_selection(models, row["label"])
            latest = {**row, "model_limit": catalog_limit(matches)}
            latest.pop("_savings")
            latest.pop("_response_model", None)
        hourly_rows = []
        if hours:
            now = moment_now.replace(minute=0, second=0, microsecond=0)
            # A rolling window ends partway through the current hour and can
            # include records in the partial hour at its other end.
            span = range(now.hour if day else hours, -1, -1)
            for offset in span:
                moment = now - timedelta(hours=offset)
                key = moment.strftime("%Y-%m-%d %H:00")
                hourly_rows.append({"day": key, "hour": moment.strftime("%H:00"),
                                    **aggregate(hourly.get(key) or [])})
        health_data = None
        request_rows, request_errors = filtered, scoped_errors
        if health:
            if health_window in ("24h", "month"):
                low, high, buckets = health_period(moment_now, health_window)

                def in_health_window(row):
                    return (low[:19] <= row["time"][:19] <= high[:19] and matches_project(row)
                            and (not only or row["id"] == selected))

                health_rows = [row for row in rows if in_health_window(row)]
                health_data = call_health(
                    health_rows, error_data[0], buckets, health_window == "24h",
                    in_health_window, name_of, model_order,
                )
                health_data.update(window=health_window, buckets=buckets)
                if request_origin == "health":
                    request_rows = health_rows
                    request_errors = [error for error in error_data[0] if in_health_window(error)]
            elif health_window == "all":
                def in_health_session(row):
                    return matches_project(row) and (not only or row["id"] == selected)

                health_rows = [row for row in rows if in_health_session(row)]
                health_data = call_health(
                    health_rows, error_data[0], [], False,
                    in_health_session, name_of, model_order,
                )
                health_buckets = health_data["buckets"]
                if health_buckets:
                    health_data["buckets"] = day_keys(health_buckets[0], health_buckets[-1])
                health_data["window"] = health_window
                if request_origin == "health":
                    request_rows = health_rows
                    request_errors = [error for error in error_data[0] if in_health_session(error)]
            else:
                buckets = [row["day"] for row in hourly_rows] if hours else [stamp for stamp, _ in daily_filled]
                health_data = call_health(filtered, error_data[0], buckets, bool(hours),
                                          lambda row: included(row) and matches_project(row), name_of, model_order)
            model_rows = [
                {"model": label, "ids": sorted({row["model"] for row in group}),
                 "billing_models": sorted({prices.model(row) for row in group if row["usd"] is not None}),
                 **aggregate(group)}
                for label, group in by_model.items()
            ]
            model_rows.sort(key=lambda item: (model_order.get(item["model"], len(model_order)), -item["total"]))
            usage_buckets = [row["day"] for row in hourly_rows] if hours else [stamp for stamp, _ in daily_filled]
            usage_data = usage_heatmap(by_model, model_rows, usage_buckets, bool(hours), billed=bool(period))
            if latest is not None:
                latest.pop("_health_message", None)
                latest.pop("_model_tag", None)
        else:
            model_rows = sorted(
                [{"model": key, **aggregate(group)} for key, group in by_model.items()],
                key=lambda item: item["total"], reverse=True,
            )
        requests = request_diagnostics(request_rows, request_errors,
                                       prices, self.app_data, name_of if health else lambda row: row["label"],
                                       titles, request_model, request_status, request_page,
                                       origin=request_origin, bucket=request_bucket, group=request_group,
                                       billed=bool(period)) if request_view else None
        projects = [{"id": key, "name": project_names.get(key, "未归属项目"),
                     **aggregate(project_rows.get(key, []))} for key in project_names.keys() | project_rows.keys()]
        projects.sort(key=lambda entry: (-entry["total"], entry["name"], entry["id"]))
        if period:
            try:
                period["calibration"] = estimate_quota(self.app_data / "plugin_data" / "agy-usage" / "quota-samples.json",
                                                        (quota or {}).get("_sample_scope"), period, cycle_rows)
            except (TypeError, KeyError, ValueError):
                period["calibration"] = None
        return {
            "timezone": "UTC+08:00", "range": [first, last], "scanned": scanned, "unreadable": problems,
            "granularity": "hour" if hours else "day", "hours": hours, "day_mode": bool(day),
            "hourly": hourly_rows,
            "calendar": [{"day": day, **aggregate(group)} for day, group in calendar.items()],
            "sessions": sessions, "session_usage": session_usage, "selected": selected,
            "all": aggregate(filtered), "project": project,
            "projects": projects, "period": period, "requests": requests,
            "quota_detail": quota_dashboard(rows, quota, catalog, self.app_data) if quota_view else None,
            "session": {**aggregate(session_rows), "compactions": self.compactions.get(selected, 0)},
            "latest": latest,
            "recent": [{**{key: value for key, value in row.items() if not key.startswith("_")},
                        "billing_model": prices.model(row) if row["usd"] is not None else None}
                       for row in reversed(session_rows[-20:])],
            "days": [{"day": stamp, **aggregate(group),
                      "fx_date": group[0]["fx_date"] if group else None,
                      "fx_rate": group[0]["fx_rate"] if group else None}
                     for stamp, group in daily_filled],
            "models": model_rows,
            "gemini_comparison": gemini_comparison(catalog, filtered, prices, moment_now.date().isoformat())
            if comparison_view else None,
            "price_sources": prices.status,
            "fx": {"enabled": convert, "available": bool(fx_days), "fallback": self.fx_fallback,
                   "pending": convert and self.fx_job is not None,
                   "rate": self.fx_rates[max(self.fx_rates)] if self.fx_rates else None},
        } | ({"health": health_data, "usage_heatmap": usage_data} if health else {})


def desktop_services(app_data, *, https_port=None):
    candidates = []
    for path in (app_data / "daemon").glob("hub_*.json"):
        try:
            candidates.append((path.stat().st_mtime_ns, path))
        except OSError:
            continue
    candidates.sort(reverse=True)
    # Other workspaces can write newer service files while this window stays open.
    for _, path in (candidates if https_port is not None else candidates[:6]):
        try:
            info = json.loads(path.read_bytes())
            if isinstance(info, dict) and (https_port is None or info.get("httpsPort") == https_port):
                yield info
        except (OSError, ValueError):
            continue


def desktop_request(info, method, payload=None):
    port, token = info.get("httpPort"), info.get("csrfToken")
    if not isinstance(port, int) or not 1024 <= port <= 65535 or not isinstance(token, str) or not token:
        return {}
    request = Request(
        f"http://127.0.0.1:{port}/exa.language_server_pb.LanguageServerService/{method}",
        data=json.dumps(payload or {}).encode("utf-8"),
        headers={"Content-Type": "application/json", "X-Codeium-Csrf-Token": token},
    )
    with LOOPBACK.open(request, timeout=0.8) as response:
        return json.load(response)


def desktop_read(info, method):
    return desktop_request(info, method)


class LaunchModelCatalog:
    """Share each desktop service's startup snapshot with standalone dashboard processes."""

    def __init__(self, app_data=APP_DATA):
        self.app_data = app_data
        self.launch = None
        self.entries = {}

    def get(self, launch, port):
        if self.launch != launch:
            self.entries.clear()
            self.launch = launch
        retry_at, catalog = self.entries.get(port, (0, {}))
        if catalog or time.monotonic() < retry_at:
            return catalog
        if launch:
            try:
                catalog = self.shared(launch, port)
            except (OSError, sqlite3.Error):
                catalog = model_catalog(port, self.app_data)
        else:
            catalog = model_catalog(port, self.app_data)
        self.entries[port] = (time.monotonic() + 10, catalog)
        return catalog

    def shared(self, launch, port):
        path = self.app_data / "agy_usage_model_catalog.sqlite"
        launch = sha256(launch.encode()).hexdigest()
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS snapshots (port INTEGER PRIMARY KEY, launch TEXT, catalog TEXT)")
            db.execute("DELETE FROM snapshots WHERE launch <> ?", (launch,))
            scope = port or 0
            row = db.execute("SELECT catalog FROM snapshots WHERE port = ?", (scope,)).fetchone()
            if row:
                return json.loads(row[0])
            catalog = model_catalog(port, self.app_data)
            if catalog:
                db.execute("INSERT INTO snapshots VALUES (?, ?, ?)", (scope, launch, json.dumps(catalog)))
            return catalog


def model_catalog(https_port=None, app_data=APP_DATA):
    for info in desktop_services(app_data, https_port=https_port):
        try:
            response = desktop_read(info, "GetAvailableModels").get("response", {})
            models = response.get("models", {})
            if models:
                groups = {}
                efforts = {}
                for group_id, group in response.get("groupedModels", {}).items():
                    name = group.get("displayName")
                    if not name:
                        continue
                    for level in group.get("supportedThinkingLevels", []):
                        key = group_id + "-" + level["thinkingSuffix"]
                        groups[key] = {"id": group_id, "label": name}
                        efforts[key] = level["thinkingSuffix"]
                sorts = response.get("agentModelSorts") or []
                recommended = [key for group in sorts[0].get("groups", []) for key in group.get("modelIds", [])] if sorts else []
                selectable = {key for section in sorts for group in section.get("groups", [])
                              for key in group.get("modelIds", [])}
                catalog = {}
                for key in dict.fromkeys([*recommended, *models]):
                    model = models.get(key)
                    if isinstance(model, dict):
                        catalog[key] = {"label": model.get("displayName") or key, "limit": model.get("maxTokens")}
                        catalog[key]["selectable"] = key in selectable if selectable else bool(model.get("displayName"))
                        catalog[key]["effort"] = efforts.get(key, "")
                        if key in groups:
                            catalog[key]["group"] = groups[key]
                names = {key: entry["label"] for key, entry in catalog.items()}
                names.update({group["id"]: group["label"] for group in groups.values()})
                today = datetime.now(TZ).date().isoformat()
                routes = current_at(load_book(app_data).routes, today) or {}
                for entry in catalog.values():
                    route = routes.get(title_key(entry["label"]))
                    if route and (planner := names.get(route[0])):
                        entry["aliases"] = [model_family("Orchestrator " + planner)]
                return catalog
        except (OSError, ValueError, TypeError, AttributeError):
            continue
    return {}


def parse_quota_groups(summary):
    groups = []
    for group in summary.get("groups", []):
        name = group.get("displayName", "")
        # This desktop API carries the member list in the group's description.
        heading, separator, members = group.get("description", "").partition(":")
        models = [model.strip() for model in members.split(",") if model.strip()] if (
            separator and heading.strip().casefold() == "models within this group"
        ) else []
        windows = {}
        for bucket in group.get("buckets", []):
            window = bucket.get("window")
            if window not in ("5h", "weekly") or bucket.get("disabled"):
                continue
            remaining = bucket.get("remainingFraction")
            windows[window] = {"window": window, "id": bucket.get("bucketId"), "remaining": remaining if (
                type(remaining) in (int, float) and 0 <= remaining <= 1
            ) else None, "reset": bucket.get("resetTime")}
        if windows:
            groups.append({"name": name, "models": models,
                           "buckets": [windows[key] for key in ("5h", "weekly") if key in windows]})
    return groups


def quotas_by_model(groups, labels, catalog=None):
    memberships = [(group, {model_family(name) for name in group["models"]}) for group in groups]
    result = {}
    for label in labels:
        models = catalog_selection(catalog or {}, label)
        labels_for_model = {model_family(entry["label"]) for entry in models.values()}
        labels_for_model.add(model_family(label))
        matches = [group for group, names in memberships if labels_for_model & names]
        if len(matches) == 1:
            group = matches[0]
            result[label] = {"group": group["name"], "buckets": group["buckets"]}
    return result


def quota_snapshot(app_data=APP_DATA, https_port=None, *, sample=False, read_scope=False):
    for info in desktop_services(app_data, https_port=https_port):
        try:
            summary = desktop_read(info, "RetrieveUserQuotaSummary").get("response")
            if not isinstance(summary, dict):
                continue
            snapshot = {"available": True, "read_at": datetime.now(TZ).isoformat(timespec="seconds"),
                        "groups": parse_quota_groups(summary)}
            if (sample or read_scope) and snapshot["groups"]:
                try:
                    status = desktop_read(info, "GetUserStatus").get("userStatus", {})
                    identity = status.get("email") or ""
                    path = app_data / "plugin_data" / "agy-usage" / "quota-samples.json"
                    if identity:
                        snapshot["_sample_scope"] = record_quota(path, snapshot, identity) if sample else scope_for(read_history(path), identity)
                except (OSError, ValueError, TypeError, AttributeError):
                    pass
            return snapshot
        except (OSError, ValueError, TypeError, AttributeError):
            continue
    return {"available": False, "groups": []}
