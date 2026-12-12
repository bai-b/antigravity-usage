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
import os
from pathlib import Path
import re
import sqlite3
from statistics import median
from tempfile import NamedTemporaryFile
import time
import zlib
from urllib.error import URLError
from urllib.parse import unquote, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from pricing import DEFAULT_BOOK, current_at, load_book, model_id, title_key
from quota_history import estimate_quota, observed_cycle_start, parse_reset, read_history, record_quota, scope_for

ROOT = Path(__file__).resolve().parent
APP_DATA = Path.home() / ".gemini" / "antigravity"
TZ = timezone(timedelta(hours=8))
UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)
FX_CACHE = APP_DATA / "agy_usage_fx.json"
CONVERSATION_CACHE_VERSION = 6
FALLBACK_FX = 7.10
DIRECT = build_opener(ProxyHandler({}))
MODEL_IDS = {
    1318: "gemini-3.8-flash", 1319: "gemini-3.8-flash", 1322: "gemini-3.8-flash",
    1418: "gemini-4-argon", 1419: "gemini-4-argon",
    1400: "claude-opus-5-5-low", 1401: "claude-opus-5-5", 1402: "claude-opus-5-5-high",
    1404: "claude-sonnet-5-5-medium", 1035: "claude-sonnet-4-6",
    1525: "gemini-4-hydrogen", 1526: "gemini-4-hydrogen", 1528: "gemini-4-hydrogen",
    1530: "gemini-4-hydrogen-tiered-high",
    1532: "gemini-4-neon", 1533: "gemini-4-neon", 1535: "gemini-4-neon",
    1537: "gemini-pro-orchestrator-neon",
    1669: "gemini-flash-worker-agy",
    1681: "gemini-pro-orchestrator-argon",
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
            if family in entry.get("aliases", ())
            or normalized in (model_label(entry.get("group", {}).get("id", "")),
                              model_label(entry.get("group", {}).get("label", "")))}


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
    elif "user location is not supported" in text:
        reason = "地区或网络受限 (400)"
    elif "deadline" in text or "timed out" in text or "i/o timeout" in text:
        reason = "请求超时"
    elif any(token in text for token in (
        "eof", "stream was interrupted", "connection reset",
        "forcibly closed by the remote host", "wsarecv", "wsasend",
        "broken pipe", "proxyconnect", "tls handshake",
    )):
        reason = "连接或响应流中断"
    elif "not_found" in text or "code 404" in text:
        reason = "服务端资源不存在 (404)"
    elif "code 502" in text or "http 503" in text or "service is currently unavailable" in text:
        reason = "服务暂不可用 (502/503)"
    elif "internal (code 500)" in text or "internal error encountered" in text:
        reason = "服务端内部错误 (500)"
    elif "model output error" in text or "cannot both be empty" in text:
        reason = "模型空输出异常"
    elif "tool call id" in text or "expected tool step" in text:
        reason = "执行器工具状态异常"
    else:
        reason = ""
    return next(iter(codes)) if len(codes) == 1 else "", reason


def call_errors(db, details, runs):
    """Distinguish a model named in a failure from the target configured for its run."""
    errors = []
    matches = defaultdict(list)
    for index, detail in details.items():
        matches[id(detail)].append(index)
    assigned = {}
    targets = defaultdict(set)
    timed_runs = []
    unique_runs = set()
    for key, end_step, name, planned, executing in runs:
        if not name:
            continue
        composite = bool(planned and executing and planned != executing)
        unique_runs.add((name, composite))
        if key:
            targets[key].add((name, composite))
        if type(end_step) is int:
            timed_runs.append((end_step, name, composite))
    timed_runs.sort(key=lambda item: item[0])
    detail_steps = sorted(
        (step, detail[1], detail[2] or detail[1])
        for step, detail in details.items() if detail and detail[1]
    )

    def infer_from_conversation(step_index):
        # 1. Prefer the nearest preceding observed generation step in the same conversation.
        prev_detail = None
        for step, d_model, d_label in detail_steps:
            if step <= step_index:
                prev_detail = (d_model, d_label)
            else:
                break
        if prev_detail is not None:
            return prev_detail[0], prev_detail[1], False
        # 2. Fall back to executor_metadata run covering or preceding this step.
        covering = next(((name, composite) for end_step, name, composite in timed_runs if end_step >= step_index), None)
        if covering is not None:
            return covering[0], covering[0], covering[1]
        if timed_runs:
            _, name, composite = timed_runs[-1]
            return name, name, composite
        # 3. Single configured run or earliest observed generation in the conversation.
        if len(unique_runs) == 1:
            name, composite = next(iter(unique_runs))
            return name, name, composite
        if detail_steps:
            _, d_model, d_label = detail_steps[0]
            return d_model, d_label, False
        return "", "", False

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
        provider, reason = error_diagnostic(payload)
        if prior := assigned.get(key):
            # Preserve the first event's timestamp while enriching duplicate failure steps.
            stronger = bool(provider and prior["source"] != "服务端错误")
            if stronger:
                if provider != prior["model"]:
                    prior["label"] = provider
                prior.update(model=provider, source="服务端错误")
            if reason and (stronger or not prior["reason"]):
                prior["reason"] = reason
            continue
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
        elif not model:
            inferred_model, inferred_label, composite = infer_from_conversation(index)
            if inferred_model:
                model = inferred_model
                label = inferred_label
                source = "编排目标 · 阶段未知" if composite else "会话推断"
                if composite and "orchestrator" not in model.casefold():
                    label = "编排任务 · " + model
                    model = "orchestration:" + model
        errors.append({
            "time": moment.isoformat(timespec="milliseconds"), "day": moment.date().isoformat(),
            "model": model, "label": label, "source": source, "reason": reason, "_message": marker,
            "_digest": sha256(str(index).encode("ascii") + b":" + raw).digest(),
            "_steps": matches[key] if key is not None else [],
        })
        if key is not None:
            assigned[key] = errors[-1]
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
                actual_ctx = (uncached + cached + written + output) if (status == 3 and (uncached + cached + written) > 0) else None
                snapshots.append({**identity, "context": used, "actual": actual_ctx, "limit": limit, "breakdown": breakdown,
                                  "_model_tag": actual_tag or tag or read_number(marker, 1)})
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
    temporary = None
    try:
        FX_CACHE.parent.mkdir(parents=True, exist_ok=True)
        # The desktop plugin and standalone dashboard can refresh at the same time.
        with closing(sqlite3.connect(FX_CACHE.with_suffix(".lock.sqlite"), timeout=2)) as lock, lock:
            lock.execute("BEGIN IMMEDIATE")
            data = read_fx_cache()
            saved, received = data.get("rates"), fields.get("rates")
            if isinstance(saved, dict) and isinstance(received, dict):
                fields["rates"] = saved | received
            old = data.get("latest")
            new = fields.get("latest")
            if (isinstance(old, dict) and isinstance(new, dict) and isinstance(old.get("date"), str)
                    and type(old.get("rate")) in (int, float) and 0 < old["rate"] < 100
                    and old["date"] > new.get("date", "")):
                fields.pop("latest")
            data.update(fields)
            with NamedTemporaryFile(dir=FX_CACHE.parent, prefix=".agy-usage-fx-", delete=False) as output:
                temporary = Path(output.name)
                output.write(json.dumps(data, ensure_ascii=False).encode("utf-8"))
            temporary.replace(FX_CACHE)
    except (OSError, sqlite3.Error):
        pass
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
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


def fx_rates_in_range(rates, bounds):
    valid = {}
    for day, rate in rates.items() if isinstance(rates, dict) else ():
        if type(rate) not in (int, float) or not 0 < rate < 100 or not isinstance(day, str):
            continue
        try:
            if date.fromisoformat(day).isoformat() == day and bounds[0] <= day <= bounds[1]:
                valid[day] = rate
        except ValueError:
            continue
    return valid


def fetch_fx_history(bounds):
    start, last = bounds
    request = Request(
        f"https://api.frankfurter.dev/v1/{start}..{last}?base=USD&symbols=CNY",
        headers={"User-Agent": "Antigravity-Usage-Dashboard/1.0"},
    )
    try:
        with DIRECT.open(request, timeout=6) as response:
            rates = json.load(response)["rates"]
        result = fx_rates_in_range({day: rate.get("CNY") for day, rate in rates.items()
                                    if isinstance(rate, dict)}, bounds)
    except (OSError, URLError, AttributeError, KeyError, ValueError, TypeError):
        return {}
    if result:
        day, rate = max(result.items())
        write_fx_cache(range=list(bounds), rates=result, latest={"date": day, "rate": rate})
    return result


def cached_fx_history(bounds):
    cache = read_fx_cache()
    saved = fx_rates_in_range(cache.get("rates"), ("0001-01-01", bounds[1]))
    latest = cache.get("latest")
    rate = latest.get("rate") if isinstance(latest, dict) else None
    fallback = rate if type(rate) in (int, float) and 0 < rate < 100 else FALLBACK_FX
    previous = max((day for day in saved if day < bounds[0]), default=None)
    if previous:
        fallback = saved[previous]
    dates = day_keys(*bounds)
    rates = {}
    for day in dates:
        recorded = saved.get(day)
        if recorded is not None:
            fallback = recorded
        rates[day] = fallback
    return rates


def merge_fx_result(bounds, rates):
    received = fx_rates_in_range(rates, bounds)
    if not received:
        return cached_fx_history(bounds), True
    saved = fx_rates_in_range(read_fx_cache().get("rates"), bounds)
    return saved | received, False


def count_tokens(row):
    return row["uncached"] + row["cached"] + row["written"] + row["output"]


def effective_seconds(row):
    duration = row.get("seconds")
    if not duration or duration <= 0:
        return None
    ttft = row.get("ttft")
    return duration + (ttft if ttft and ttft > 0 else 0)


def aggregate(rows):
    sums = {key: sum(row[key] for row in rows) for key in ("uncached", "cached", "written", "output")}
    total_input = sums["uncached"] + sums["cached"] + sums["written"]
    timed = [(row, secs) for row in rows if (secs := effective_seconds(row))]
    priced = [row for row in rows if row["usd"] is not None]
    converted = [row for row in priced if row["cny"] is not None]
    saved = [amount for row in rows if (amount := row["_savings"]) is not None]
    return {
        **sums, "calls": len(rows), "total": total_input + sums["output"],
        "hit": sums["cached"] / total_input if total_input else None,
        "speed": sum(row["output"] for row, _ in timed) / sum(secs for _, secs in timed) if timed else None,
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
    return begin.isoformat(timespec="milliseconds"), now.isoformat(timespec="milliseconds"), buckets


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

    LEGACY_FAMILIES = (
        ("gemini-3.8-flash", "Gemini 3.8 Flash"),
        ("gemini-4-argon", "Gemini 4 Argon"),
        ("gemini-4-neon", "Gemini 4 Neon"),
        ("gemini-4-hydrogen", "Gemini 4 Hydrogen"),
        ("claude-sonnet-4-6", "Claude Sonnet 4.6"),
        ("claude-opus-4-6", "Claude Opus 4.6"),
        ("claude-sonnet-5-5", "Claude Sonnet 5.5"),
        ("claude-opus-5-5", "Claude Opus 5.5"),
    )

    def normalize_family(model_key, raw_label=""):
        for candidate in (model_key, raw_label):
            if not candidate:
                continue
            slug = re.sub(r"[\s_()]+", "-", candidate.strip().casefold()).strip("-")
            for prefix, display in LEGACY_FAMILIES:
                if slug == prefix or slug.startswith(prefix + "-"):
                    return display
        return None

    def picker_name(row):
        model_key = row["model"]
        base_id = re.sub(r"-(?:low|medium|high|xhigh|thinking|fast|minimal)$", "", model_key.casefold())
        return (by_id.get(model_key) or by_id.get(base_id)
                or by_label.get(model_label(row.get("label") or ""))
                or by_label.get(model_family(row.get("label") or ""))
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
        if model.startswith("orchestration:"):
            inner = model.removeprefix("orchestration:")
            resolved = name_of({"model": inner, "label": inner})
            return "编排任务 · " + (resolved or inner)
        return (picker_name(row) or aliases.get(model)
                or normalize_family(model, row.get("label") or "")
                or row.get("label") or model)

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


def call_error_links(errors):
    # A generation can link a completed planner step and an error step together.
    by_step = {(error["id"], step): index for index, error in enumerate(errors)
               if error["model"] for step in error["_steps"]}
    by_message = {error["_message"]: index for index, error in enumerate(errors)
                  if error["model"] and error["_message"]}

    def find(row):
        return by_message.get(row.get("_health_message"), by_step.get((row["id"], row["step"])))

    return find


def call_health(rows, errors, buckets, hourly, included, name_of, order, find_error):
    by_model = defaultdict(dict)
    identities = defaultdict(set)

    def cell(row):
        model = name_of(row)
        if row["model"]:
            identities[model].add(row["model"])
        key = heatmap_key(row, hourly)
        return by_model[model].setdefault(key, {"done": 0, "errors": 0, "slow": 0, "ttft": []})

    for row in rows:
        if find_error(row) is not None:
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
            if error.get("source") in ("请求目标", "编排目标 · 阶段未知", "会话推断"):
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
                "priced": len(dollars),
                "converted": len(yuan),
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
            if project == "outside-of-project":
                projects[key] = fallback or "项目外会话"
            else:
                projects[key] = (names.get(session) or fallback or key[:8]) if project else "未归属项目"
    return by_session, projects


def quota_period(snapshot, group_name, window, app_data=APP_DATA):
    group = next((item for item in (snapshot or {}).get("groups", []) if item["name"] == group_name), None)
    bucket = next((item for item in group["buckets"] if item["window"] == window), None) if group else None
    reset = parse_reset(bucket.get("reset")) if bucket else None
    if reset is None:
        return None
    end = reset.astimezone(TZ)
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


def gemini_comparison(catalog, rows, prices, day, *, errors=(), is_failed=None):
    routes = current_at(prices.routes, day) or {}
    roles = routes.get("roles", {})
    names = {entry["group"]["id"]: entry["group"]["label"]
             for entry in (catalog or {}).values() if entry.get("group")}
    options = {}
    labels = defaultdict(list)
    families = {}
    for key, entry in (catalog or {}).items():
        if not entry.get("selectable"):
            continue
        label = entry["label"]
        group = entry.get("group", {})
        route = routes.get(title_key(label))
        composite = bool(route or "orchestrator" in (key + " " + label).lower())
        if not (composite or re.search(r"\bgemini\b", label, re.I) or key.startswith("gemini-")):
            continue
        if composite:
            if roles:
                picker = prices.picker_route(label, day)
                planners = roles["planning"]
                if picker:
                    # Named legacy picker rows still identify a specific planner.
                    planners = [picker[0]]
                choices = [(role, name) for role, ids in
                           (("planning", planners), ("implementing", roles["implementing"])) for name in ids]
            else:
                choices = list(zip(("planning", "implementing"), route or ()))
        else:
            choices = [("", next((name for name in
                (key, group.get("id"), model_id(group.get("label") or label)) if name in prices.models), None))]
        phases = [{"model": name, "label": names.get(name) or name, "role": role,
                   "rates": current_at(prices.models.get(name, {}), day) or None} for role, name in choices]
        options[key] = {"label": label, "effort": entry.get("effort", ""), "limit": entry.get("limit"),
                        "composite": composite, "phases": phases}
        labels[model_label(label)].append(key)
        families[key] = group.get("id") or key

    samples = defaultdict(list)
    failures = defaultdict(int)

    def option_for(row):
        identity = row["model"]
        if identity in options:
            return identity
        keys = labels.get(model_label(row.get("label") or ""), ())
        if len(keys) == 1:
            key = keys[0]
            family = families[key]
            if identity == family or identity.startswith(family + "-"):
                return key
        return None

    for row in rows:
        if row.get("recorded_phase") in ("compaction", "checkpoint") or is_failed and is_failed(row) is not None:
            continue
        if key := option_for(row):
            samples[key].append(row)
    for error in errors:
        if key := option_for(error):
            failures[key] += 1
    for key, item in options.items():
        group = samples[key]
        timed = [(r, secs) for r in group if r["output"] > 0 and (secs := effective_seconds(r))]
        ttft = [r["ttft"] for r in group if r.get("ttft") is not None and r["ttft"] > 0]
        item.update(calls=len(group) + failures[key], failures=failures[key], timed=len(timed), ttft_n=len(ttft),
                    speed=sum(r["output"] for r, _ in timed) / sum(secs for _, secs in timed) if timed else None,
                    ttft=median(ttft) if ttft else None)
    return list(options.values())


def report_options(filters, snapshot, app_data=APP_DATA):
    window = filters.get("cycle", "")
    if window and window not in ("5h", "weekly"):
        raise ValueError("额度周期无效")
    period = quota_period(snapshot, filters.get("quota_group", ""), window, app_data) if window else None
    origin = filters.get("request_origin", "")
    bucket = filters.get("request_bucket", "")
    group = json.loads(filters.get("request_group") or "[]")
    if origin not in ("", "health", "usage") or (origin and (
        not re.fullmatch(r"\d{4}-\d{2}-\d{2}(?: \d{2}:00)?", bucket)
        or not isinstance(group, list) or len(group) > 200
        or not all(isinstance(name, str) and len(name) <= 200 for name in group)
    )):
        raise ValueError("调用明细的热力图筛选无效")
    anchor = None
    if origin == "health" and (timestamp := filters.get("request_anchor")):
        anchor = parse_reset(timestamp)
        if anchor is None or anchor.year < 1970:
            raise ValueError("健康热力图时间无效")
    return {"project": filters.get("project", ""), "period": period, "quota": snapshot,
            "cycle_unavailable": bool(window and period is None),
            "comparison_view": filters.get("comparison_view") in (True, "1"),
            "sessions_view": filters.get("sessions_view") in (True, "1"),
            "request_view": filters.get("request_view") in (True, "1"),
            "request_model": filters.get("request_model", ""), "request_status": filters.get("request_status", ""),
            "request_page": int(filters.get("request_page") or 0),
            "request_origin": origin, "request_bucket": bucket, "request_group": group if origin else (),
            "request_anchor": anchor,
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
                        *, find_error, in_scope, origin="", bucket="", group=(), billed=False):
    records, previous, checkpoints = [], {}, {}
    models = set()
    matched_errors = set()
    usage_drill = origin == "usage"
    billed_clock = billed and origin != "health"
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
        phase = prices.route_phase(row)
        key = row["id"], row["model"], phase
        prior = previous.get(key)
        error = find_error(row)
        kind = "error" if error is not None else "success"
        if error is None:
            previous[key] = row
        else:
            previous.pop(key, None)
        # An adjacent call can establish the cache baseline even across the selected date boundary.
        if not in_scope(row):
            continue
        model_name = names(row)
        if error is not None and not usage_drill:
            if error in matched_errors or not in_scope(errors[error]):
                continue
            matched_errors.add(error)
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
            recorded_time = row.get("billed_time", row["time"]) if billed_clock else record_source["time"]
            records.append(record | {"phase": phase, "status": kind, "model": model_name, "label": label,
                                     "time": recorded_time, "id": record_source["id"],
                                     "source": diagnostic.get("source"), "reason": diagnostic.get("reason"),
                                     "recorded_model": row["model"],
                                     "billing_model": prices.model(row) if row["usd"] is not None else None})
    for index, item in enumerate(errors if not usage_drill else ()):
        name = names(item) or "模型未知"
        if index not in matched_errors and in_scope(item) and accepts(item, name, "error"):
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
                                                "usd": None, "cny": None, "unpriced": 0, "priced": 0, "converted": 0})
        entry["calls"] += 1
        entry["errors"] += row["status"] == "error"
        if "uncached" in row:
            entry["total"] += count_tokens(row)
            entry["unpriced"] += row["usd"] is None
            entry["priced"] += row["usd"] is not None
            entry["converted"] += row["cny"] is not None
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
    if value.keys() == {"bytes"}:
        try:
            return bytes.fromhex(value["bytes"])
        except (TypeError, ValueError):
            pass
    return value


def valid_cached_time(row, field):
    try:
        return datetime.fromisoformat(row[field]).tzinfo is not None
    except (KeyError, TypeError, ValueError):
        return False


def valid_cached_usage(row):
    return (isinstance(row, dict)
            and all(isinstance(row.get(key), str) for key in ("time", "billed_time", "day", "model", "label"))
            and all(type(row.get(key)) is int for key in ("step", "uncached", "cached", "written", "output"))
            and all(key in row and (row[key] is None or type(row[key]) in (int, float) and math.isfinite(row[key]))
                    for key in ("seconds", "ttft"))
            and row["day"] == row["time"][:10] and valid_cached_time(row, "time") and valid_cached_time(row, "billed_time")
            and type(row.get("_model_tag")) in (int, type(None))
            and "_message" in row and type(row["_message"]) in (bytes, int, type(None)))


def valid_cached_error(row):
    return (isinstance(row, dict)
            and all(isinstance(row.get(key), str) for key in ("time", "day", "model", "label", "source", "reason"))
            and row["day"] == row["time"][:10] and valid_cached_time(row, "time")
            and isinstance(row.get("_digest"), bytes)
            and "_message" in row and type(row["_message"]) in (bytes, int, type(None))
            and isinstance(row.get("_steps"), list) and all(type(step) is int for step in row["_steps"]))


def distinct_usage_rows(entries, conversation, health, seen):
    for entry in entries:
        marker = entry["_message"]
        if marker and marker in seen:
            continue
        if marker:
            seen.add(marker)
        row = entry.copy()
        row.pop("_message")
        row["id"] = conversation
        if health:
            row["_health_message"] = marker
        yield row


def distinct_errors(entries, conversation, seen_messages, seen_digests):
    for error in entries:
        marker, digest = error["_message"], error["_digest"]
        if digest in seen_digests or marker and marker in seen_messages:
            continue
        seen_digests.add(digest)
        if marker:
            seen_messages.add(marker)
        yield {**error, "id": conversation}


class Usage:
    def __init__(self, app_data=APP_DATA, *, persist_history=False, fx_executor=None, max_cached=0):
        self.app_data = app_data
        self.cached = {}
        self.compactions = {}
        self.errors = {}
        self.contexts = {}
        self.recorded_sessions = {}
        self.cached_unreadable = 0
        self.max_cached = max_cached
        # The fingerprint includes the parser version, so an older cache can be rebuilt in place.
        self.history_file = app_data / "agy_usage_history_v4.json.gz" if persist_history else None
        self.history_db = app_data / "agy_usage_history_v5.sqlite" if persist_history else None
        self.history_loaded = False
        self.history_dirty = False
        self.dirty_paths = set()
        self.removed_ids = set()
        self.history_write_due = 0
        self._week_cache = None
        self.fx_range = None
        self.fx_rates = {}
        self.fx_checked = 0
        self.fx_fallback = False
        self.fx_executor = fx_executor
        self.fx_job = None

    def _init_history_db(self, db):
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=NORMAL")
        db.execute(
            "CREATE TABLE IF NOT EXISTS conversation_cache ("
            "id TEXT PRIMARY KEY, version TEXT NOT NULL, rows BLOB NOT NULL, "
            "compactions INTEGER NOT NULL, errors BLOB NOT NULL)"
        )

    def load_history(self):
        self.history_loaded = True
        if self.history_db and self.history_db.is_file():
            try:
                with closing(sqlite3.connect(self.history_db, timeout=2)) as db:
                    self._init_history_db(db)
                    for key, version_raw, rows_blob, compactions, errors_blob in db.execute(
                        "SELECT id, version, rows, compactions, errors FROM conversation_cache"
                    ):
                        if not UUID.fullmatch(key) or type(compactions) is not int:
                            continue
                        try:
                            version = json.loads(version_raw)
                            rows = json.loads(zlib.decompress(rows_blob).decode("utf-8"), object_hook=decode_history_bytes)
                            errors = json.loads(zlib.decompress(errors_blob).decode("utf-8"), object_hook=decode_history_bytes)
                        except (ValueError, TypeError, zlib.error, UnicodeDecodeError):
                            continue
                        if (not isinstance(version, list) or not version or version[0] != CONVERSATION_CACHE_VERSION
                                or not isinstance(rows, list) or not isinstance(errors, list)
                                or not all(map(valid_cached_usage, rows)) or not all(map(valid_cached_error, errors))):
                            continue
                        path = self.app_data / "conversations" / (key + ".db")
                        self.cached[path] = (tuple(version), rows)
                        self.compactions[path.stem] = compactions
                        self.errors[path] = errors
                return
            except (OSError, sqlite3.Error):
                pass
        if not self.history_file:
            return
        try:
            with gzip.open(self.history_file, "rt", encoding="utf-8") as stream:
                records = json.load(stream, object_hook=decode_history_bytes)
            for key, record in records.items():
                if not UUID.fullmatch(key) or not isinstance(record, list) or len(record) != 4:
                    continue
                version, rows, compactions, errors = record
                if (not isinstance(version, list) or not version or version[0] != CONVERSATION_CACHE_VERSION
                        or type(compactions) is not int or not isinstance(rows, list) or not isinstance(errors, list)
                        or not all(map(valid_cached_usage, rows)) or not all(map(valid_cached_error, errors))):
                    continue
                path = self.app_data / "conversations" / (key + ".db")
                self.cached[path] = (tuple(version), rows)
                self.compactions[path.stem] = compactions
                self.errors[path] = errors
                self.dirty_paths.add(path)
            if self.dirty_paths and self.history_db:
                self.history_dirty = True
                self.save_history()
        except (OSError, EOFError, ValueError, TypeError, OverflowError, AttributeError):
            pass

    def save_history(self):
        if not self.history_db or not (self.dirty_paths or self.removed_ids):
            self.history_dirty = False
            return
        try:
            self.history_db.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(self.history_db, timeout=2)) as db:
                self._init_history_db(db)
                with db:
                    if self.removed_ids:
                        db.executemany(
                            "DELETE FROM conversation_cache WHERE id = ?",
                            [(cid,) for cid in self.removed_ids],
                        )
                    updates = []
                    for path in self.dirty_paths:
                        entry = self.cached.get(path)
                        if entry is None:
                            continue
                        version, rows = entry
                        rows_blob = zlib.compress(
                            json.dumps(rows, ensure_ascii=False, separators=(",", ":"), default=encode_history_bytes).encode("utf-8"),
                            level=1,
                        )
                        errors_blob = zlib.compress(
                            json.dumps(self.errors.get(path, []), ensure_ascii=False, separators=(",", ":"), default=encode_history_bytes).encode("utf-8"),
                            level=1,
                        )
                        updates.append((
                            path.stem,
                            json.dumps(list(version), separators=(",", ":")),
                            rows_blob,
                            int(self.compactions.get(path.stem, 0)),
                            errors_blob,
                        ))
                    if updates:
                        db.executemany(
                            "INSERT OR REPLACE INTO conversation_cache (id, version, rows, compactions, errors) VALUES (?, ?, ?, ?, ?)",
                            updates,
                        )
            self.dirty_paths.clear()
            self.removed_ids.clear()
            self.history_dirty = False
        except (OSError, sqlite3.Error):
            pass

    def forget_conversation(self, path):
        if self.cached.pop(path, None) is not None:
            self.history_dirty = True
            self.dirty_paths.discard(path)
            self.removed_ids.add(path.stem)
        self.compactions.pop(path.stem, None)
        self.errors.pop(path, None)
        self.contexts.pop(path, None)
        step_stats = getattr(self, "step_stats", None)
        if isinstance(step_stats, dict):
            step_stats.pop(path, None)

    def _evict_if_needed(self, keep_path):
        if not self.max_cached or len(self.cached) <= self.max_cached:
            return
        for stale_path in list(self.cached):
            if len(self.cached) <= self.max_cached:
                break
            if stale_path == keep_path:
                continue
            self.cached.pop(stale_path, None)
            self.compactions.pop(stale_path.stem, None)
            self.errors.pop(stale_path, None)
            self.contexts.pop(stale_path, None)
            step_stats = getattr(self, "step_stats", None)
            if isinstance(step_stats, dict):
                step_stats.pop(stale_path, None)

    def read_conversation(self, path, *, context=False):
        try:
            stat = path.stat()
        except FileNotFoundError:
            self.forget_conversation(path)
            raise
        wal = path.with_suffix(".db-wal")
        try:
            wal_stat = wal.stat()
        except FileNotFoundError:
            wal_stat = None
        version = (CONVERSATION_CACHE_VERSION, stat.st_ino, stat.st_mtime_ns, stat.st_size, wal_stat.st_ino if wal_stat else 0,
                   wal_stat.st_mtime_ns if wal_stat else 0, wal_stat.st_size if wal_stat else 0)
        if (path not in self.cached or version != self.cached[path][0] or context and path not in self.contexts):
            rows, compactions, errors, *snapshots = conversation_rows(path, health=True, context=context)
            attribute_missing_models(rows)
            self.cached.pop(path, None)
            self.cached[path] = (version, rows)
            self.compactions[path.stem] = compactions
            self.errors[path] = errors
            self.history_dirty = True
            self.dirty_paths.add(path)
            self.removed_ids.discard(path.stem)
            if context:
                self.contexts[path] = snapshots[0]
            else:
                self.contexts.pop(path, None)
            self._evict_if_needed(path)
        elif self.max_cached:
            entry = self.cached.pop(path)
            self.cached[path] = entry
        return self.cached[path][1]

    def scan(self, *, health=False):
        titles = {}
        try:
            with readonly(self.app_data / "conversation_summaries.db") as db:
                titles = dict(db.execute("SELECT conversation_id, title FROM conversation_summaries"))
        except sqlite3.Error:
            pass
        paths = sorted(p for p in (self.app_data / "conversations").glob("*.db") if UUID.fullmatch(p.stem))
        if (self.history_db or self.history_file) and not self.history_loaded:
            self.load_history()
        rows, problems = [], 0
        self.recorded_sessions = {}
        self.cached_unreadable = 0
        seen = set()
        errors, seen_errors, seen_failed_messages = [], set(), set()
        for path in paths:
            try:
                entries = self.read_conversation(path)
            except FileNotFoundError:
                problems += 1
                continue
            except (OSError, sqlite3.Error, ValueError, TypeError, OverflowError):
                problems += 1
                cached = self.cached.get(path)
                if cached is None:
                    continue
                entries = cached[1]
                self.cached_unreadable += 1
            rows.extend(distinct_usage_rows(entries, path.stem, health, seen))
            latest = max((entry["time"] for entry in entries), default="")
            if health:
                failure_rows = self.errors.get(path, ())
                errors.extend(distinct_errors(failure_rows, path.stem, seen_failed_messages, seen_errors))
                latest = max(latest, max((error["time"] for error in failure_rows), default=""))
            if latest:
                self.recorded_sessions[path.stem] = latest
        if self.history_db or self.history_file:
            for obsolete in self.cached.keys() - set(paths):
                self.forget_conversation(obsolete)
            if self.history_dirty and time.monotonic() >= self.history_write_due:
                self.history_write_due = time.monotonic() + 60
                self.save_history()
        rows.sort(key=lambda row: (row["time"], row["step"]))
        if not health:
            for row in rows:
                row.pop("_model_tag", None)
                row.pop("_response_model", None)
        result = rows, titles, len(paths), problems
        return (*result, errors) if health else result

    def conversation_scope(self, conversation, health):
        path = self.app_data / "conversations" / (conversation + ".db")
        entries = self.cached[path][1]
        rows = sorted(distinct_usage_rows(entries, conversation, health, set()),
                      key=lambda row: (row["time"], row["step"]))
        errors = list(distinct_errors(self.errors.get(path, ()), conversation, set(), set())) if health else []
        return rows, errors

    def _conversation_signatures(self):
        folder = self.app_data / "conversations"
        dbs = {}
        wals = {}
        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    name = entry.name
                    if name.endswith(".db"):
                        stem = name[:-3]
                        if UUID.fullmatch(stem):
                            try:
                                st = entry.stat()
                                dbs[stem] = (st.st_mtime_ns, st.st_size)
                            except OSError:
                                continue
                    elif name.endswith(".db-wal"):
                        stem = name[:-7]
                        if UUID.fullmatch(stem):
                            try:
                                st = entry.stat()
                                wals[stem] = (st.st_mtime_ns, st.st_size)
                            except OSError:
                                continue
        except OSError:
            return ()
        return tuple(sorted((stem, db_sig, wals.get(stem)) for stem, db_sig in dbs.items()))

    def week_reference_usd(self):
        today = datetime.now(TZ).date()
        first = (today - timedelta(days=6)).isoformat()
        last = today.isoformat()
        prices = load_book(self.app_data)
        signatures = self._conversation_signatures()
        cache_key = (last, prices, signatures)
        if self._week_cache is not None and self._week_cache[0] == cache_key:
            return self._week_cache[1]
        if (self.history_db or self.history_file) and not self.history_loaded:
            self.load_history()
        folder = self.app_data / "conversations"
        paths = [folder / (stem + ".db") for stem, _, _ in signatures]
        seen = set()
        in_range = []
        problems = 0
        for path in paths:
            try:
                entries = self.read_conversation(path)
            except FileNotFoundError:
                problems += 1
                continue
            except (OSError, sqlite3.Error, ValueError, TypeError, OverflowError):
                problems += 1
                cached = self.cached.get(path)
                if cached is None:
                    continue
                entries = cached[1]
            recent = [entry for entry in entries if first <= entry["day"] <= last]
            if recent:
                in_range.extend(distinct_usage_rows(recent, path.stem, False, seen))
        if self.history_db or self.history_file:
            for obsolete in self.cached.keys() - set(paths):
                self.forget_conversation(obsolete)
            if self.history_dirty and time.monotonic() >= self.history_write_due:
                self.history_write_due = time.monotonic() + 60
                self.save_history()
        total = 0 if (not in_range and not problems) else reference_total(in_range, prices)
        self._week_cache = (cache_key, total)
        return total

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
                self.fx_rates, self.fx_fallback = merge_fx_result(bounds, rates)
        if self.fx_checked and time.monotonic() - self.fx_checked < (60 if self.fx_fallback else 1800):
            return
        if self.fx_executor is not None:
            if self.fx_job is None:
                self.fx_job = bounds, self.fx_executor.submit(fetch_fx_history, bounds)
            return
        rates = fetch_fx_history(bounds)
        self.fx_checked = time.monotonic()
        self.fx_rates, self.fx_fallback = merge_fx_result(bounds, rates)

    def report(self, start="", end="", conversation="", convert=False, only=False, catalog=None,
               hours=0, day=False, *, health=False, health_window="", project="", period=None, quota=None,
               cycle_unavailable=False,
               request_view=False, request_model="", request_status="", request_page=0, quota_view=False,
               comparison_view=False, sessions_view=False, request_origin="", request_bucket="", request_group=(),
               request_anchor=None, budgets=None):
        start = date.fromisoformat(start).isoformat() if start else ""
        end = date.fromisoformat(end).isoformat() if end else ""
        if start and end and start > end:
            raise ValueError("开始日期晚于结束日期")
        if conversation and not UUID.fullmatch(conversation):
            raise ValueError("会话 ID 格式无效")
        hours = max(0, min(int(hours or 0), 168))
        moment_now = datetime.now(TZ)
        prices = load_book(self.app_data)
        budgets = budgets or {}
        week_start = (moment_now.date() - timedelta(days=moment_now.weekday())).isoformat()
        week_end = moment_now.date().isoformat()
        upper_time = moment_now.isoformat(timespec="milliseconds")
        deadline = moment_now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
        if period:
            deadline = min(deadline, datetime.fromisoformat(period["end"]))
        elif cycle_unavailable:
            deadline = moment_now
        if day:
            start = end = moment_now.strftime("%Y-%m-%d")
            cutoff = moment_now.replace(hour=0, minute=0, second=0, microsecond=0).isoformat(timespec="milliseconds")
            hours = 24
        else:
            cutoff = ((moment_now - timedelta(hours=hours)).isoformat(timespec="milliseconds")
                      if hours else "")
        rows, titles, scanned, problems, *error_data = self.scan(health=health)
        errors = error_data[0] if health else []
        by_project_id, project_names = conversation_projects(self.app_data)
        if period:
            last_in_cycle = datetime.fromisoformat(period["end"]) - timedelta(microseconds=1)
            start = period["start"][:10]
            end = min(last_in_cycle.date().isoformat(), moment_now.date().isoformat())
        first, last = (rows[0]["day"], rows[-1]["day"]) if rows else ("", "")
        if convert and first:
            self.load_rates(first, last)
        fx_days = sorted(self.fx_rates) if convert else []
        by_session, daily, by_model = defaultdict(list), defaultdict(list), defaultdict(list)
        hourly = defaultdict(list)
        calendar = defaultdict(list)
        filtered = []
        project_rows = defaultdict(list)
        budget_rows = defaultdict(list)
        cycle_rows = []
        failures_by_session = {}
        for error in errors:
            cid = error["id"]
            failures_by_session[cid] = max(failures_by_session.get(cid, ""), error["time"])

        def matches_project(row):
            return not project or by_project_id.get(row["id"], "unassigned") == project

        latest_usage = next(((row["time"], row["id"]) for row in reversed(rows) if matches_project(row)), ("", ""))
        latest_failure = max(((stamp, cid) for cid, stamp in failures_by_session.items()
                              if not project or by_project_id.get(cid, "unassigned") == project), default=("", ""))
        selected = conversation or max(latest_usage, latest_failure)[1]
        selected_scope = self.conversation_scope(selected, health) if only and selected in self.recorded_sessions else None
        detail_rows, detail_errors = selected_scope if selected_scope is not None else (rows, errors)
        find_error = call_error_links(detail_errors) if health or request_view else None
        pool_map = {}
        if period:
            labels = {row["label"] for row in rows}
            if selected_scope is not None:
                labels.update(row["label"] for row in detail_rows)
            labels.update(error["label"] for error in detail_errors if error["label"])
            pool_map = quotas_by_model((quota or {}).get("groups", []), labels, catalog)

        def in_cycle(row):
            return (period["start"] <= row.get("billed_time", row["time"]) < period["end"]
                    and pool_map.get(row.get("label"), {}).get("group") == period["group"])

        def included(row):
            if cycle_unavailable or only and row["id"] != selected:
                return False
            if period:
                return in_cycle(row)
            return not ((start and row["day"] < start) or (end and row["day"] > end)
                        or (cutoff and not cutoff <= row["time"] <= upper_time))

        def in_report(row):
            return included(row) and matches_project(row)

        if health:
            name_of, model_order = dashboard_model_names(catalog, detail_rows)

        def annotate(row):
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

        for row in rows:
            annotate(row)
            project_id = by_project_id.get(row["id"], "unassigned")
            if project_id in budgets and week_start <= row["day"] <= week_end:
                budget_rows[project_id].append(row)
            by_session[row["id"]].append(row)
            calendar[row["day"]].append(row)
            if period and in_cycle(row):
                cycle_rows.append(row)
        accounted = set()
        if selected_scope is not None:
            accounted = {row.get("_health_message") for row in by_session.get(selected, ())}
            for row in detail_rows:
                annotate(row)
            by_session[selected] = detail_rows
            if detail_errors:
                failures_by_session[selected] = max(error["time"] for error in detail_errors)
        for row in detail_rows:
            if not included(row):
                continue
            project_id = by_project_id.get(row["id"], "unassigned")
            project_rows[project_id].append(row)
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
        for key in by_session.keys() | failures_by_session.keys() | self.recorded_sessions.keys():
            group = by_session.get(key, [])
            summary = aggregate(group)
            sessions.append({
                "id": key, "title": titles.get(key) or key[:8],
                "updated": max(group[-1]["time"] if group else "", failures_by_session.get(key, ""),
                               self.recorded_sessions.get(key, "")),
                "project": by_project_id.get(key, "unassigned"),
                "calls": len(group), "compactions": self.compactions.get(key, 0),
                "total": summary["total"], "usd": summary["usd"],
                "cny": summary["cny"], "unpriced": summary["unpriced"],
            })
        sessions.sort(key=lambda item: (item["updated"], item["id"]), reverse=True)
        session_usage = None
        if sessions_view:
            groups = defaultdict(list)
            error_counts = defaultdict(int)
            for item in detail_errors:
                if in_report(item):
                    error_counts[item["id"]] += 1
            for row in filtered:
                groups[row["id"]].append(row)
            by_id = {item["id"]: item for item in sessions}
            session_usage = []
            for cid in groups.keys() | error_counts.keys():
                items = groups[cid]
                item = by_id[cid]
                times = [secs for row in items if row.get("recorded_phase") not in ("checkpoint", "compaction")
                         and (secs := effective_seconds(row))]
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
        request_scope = in_report
        if health:
            health_now = (min(request_anchor, moment_now).astimezone(TZ)
                          if request_origin == "health" and request_anchor else moment_now)
            health_as_of = health_now.isoformat(timespec="milliseconds")
            if health_window in ("24h", "month"):
                low, high, buckets = health_period(health_now, health_window)

                def in_health_window(row):
                    return (low <= row["time"] <= high and matches_project(row)
                            and (not only or row["id"] == selected))

                health_rows = [row for row in detail_rows if in_health_window(row)]
                health_data = call_health(
                    health_rows, detail_errors, buckets, health_window == "24h",
                    in_health_window, name_of, model_order, find_error,
                )
                health_data.update(window=health_window, buckets=buckets, as_of=health_as_of)
                if request_origin == "health":
                    request_scope = in_health_window
            elif health_window == "all":
                def in_health_session(row):
                    return (row["time"] <= health_as_of and matches_project(row)
                            and (not only or row["id"] == selected))

                health_rows = [row for row in detail_rows if in_health_session(row)]
                health_data = call_health(
                    health_rows, detail_errors, [], False,
                    in_health_session, name_of, model_order, find_error,
                )
                health_buckets = health_data["buckets"]
                if health_buckets:
                    health_data["buckets"] = day_keys(health_buckets[0], health_buckets[-1])
                health_data.update(window=health_window, as_of=health_as_of)
                if request_origin == "health":
                    request_scope = in_health_session
            else:
                buckets = [row["day"] for row in hourly_rows] if hours else [stamp for stamp, _ in daily_filled]
                health_data = call_health(filtered, detail_errors, buckets, bool(hours), in_report,
                                          name_of, model_order, find_error)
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
        requests = request_diagnostics(detail_rows, detail_errors,
                                       prices, self.app_data, name_of if health else lambda row: row["label"],
                                       titles, request_model, request_status, request_page,
                                       origin=request_origin, bucket=request_bucket, group=request_group,
                                       billed=bool(period), find_error=find_error,
                                       in_scope=request_scope) if request_view else None
        projects = [{"id": key, "name": project_names.get(key, "未归属项目"),
                     **aggregate(project_rows.get(key, []))} for key in project_names.keys() | project_rows.keys()]
        projects.sort(key=lambda entry: (-entry["total"], entry["name"], entry["id"]))
        budget_usage = {}
        for cid, limits in budgets.items():
            total = aggregate(budget_rows[cid])
            budget_usage[cid] = {"limits": limits, "tokens": total["total"],
                                 "usd": total["usd"] if total["calls"] else 0,
                                 "unpriced": total["unpriced"]}
        if period:
            try:
                period["calibration"] = estimate_quota(self.app_data / "plugin_data" / "agy-usage" / "quota-samples.json",
                                                        (quota or {}).get("_sample_scope"), period, cycle_rows)
            except (TypeError, KeyError, ValueError):
                period["calibration"] = None
        return {
            "timezone": "UTC+08:00", "range": [first, last], "scanned": scanned, "unreadable": problems,
            "cached_unreadable": self.cached_unreadable, "cycle_unavailable": cycle_unavailable,
            "valid_until": deadline.isoformat(timespec="milliseconds"),
            "granularity": "hour" if hours else "day", "hours": hours, "day_mode": bool(day),
            "hourly": hourly_rows,
            "calendar": [{"day": day, **aggregate(group)} for day, group in calendar.items()],
            "sessions": sessions, "session_usage": session_usage, "selected": selected,
            "all": aggregate(filtered), "project": project,
            "shared_calls": sum(marker not in accounted
                                for row in filtered if (marker := row.get("_health_message")))
            if selected_scope is not None else 0,
            "projects": projects, "period": period, "requests": requests,
            "budget_usage": budget_usage, "budget_week": week_start,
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
            "gemini_comparison": gemini_comparison(catalog, filtered, prices, moment_now.date().isoformat(),
                                                  errors=(row for row in detail_errors if in_report(row)), is_failed=find_error)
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
            if isinstance(info, dict) and (https_port is None or https_port in (info.get("httpsPort"), info.get("httpPort"))):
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


def valid_catalog_entry(entry):
    if not isinstance(entry, dict) or not isinstance(entry.get("label"), str):
        return False
    group = entry.get("group", {})
    aliases = entry.get("aliases", [])
    return (isinstance(group, dict)
            and (not group or all(isinstance(group.get(key), str) for key in ("id", "label")))
            and isinstance(aliases, list) and all(isinstance(alias, str) for alias in aliases)
            and isinstance(entry.get("effort", ""), str)
            and type(entry.get("limit")) in (int, type(None)))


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
                try:
                    catalog = json.loads(row[0])
                except (ValueError, TypeError):
                    catalog = None
                if isinstance(catalog, dict) and catalog and all(map(valid_catalog_entry, catalog.values())):
                    return catalog
                db.execute("DELETE FROM snapshots WHERE port = ?", (scope,))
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
                book = load_book(app_data)
                for entry in catalog.values():
                    route = book.picker_route(entry["label"], today)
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
            reset = bucket.get("resetTime")
            windows[window] = {"window": window, "id": bucket.get("bucketId"), "remaining": remaining if (
                type(remaining) in (int, float) and 0 <= remaining <= 1
            ) else None, "reset": reset if parse_reset(reset) is not None else None}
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
            snapshot = {"available": True, "read_at": datetime.now(TZ).isoformat(timespec="milliseconds"),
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


def quota_refresh_delay(snapshot, *, now=None):
    if not snapshot["available"]:
        return 10
    moment = now or datetime.now(TZ)
    delay = 60
    for group in snapshot["groups"]:
        for bucket in group["buckets"]:
            reset = parse_reset(bucket.get("reset"))
            if reset is not None:
                remaining = (reset - moment).total_seconds()
                # An expired reset still returned by the host needs a short retry.
                delay = min(delay, remaining if remaining > 0 else 10)
    return delay


def retain_quota(snapshot, previous, *, now=None):
    """Bridge a brief host read failure without carrying readings through a reset."""
    if snapshot["available"] or not previous or not previous.get("read_at"):
        return snapshot
    moment = now or datetime.now(TZ)
    try:
        age = moment - datetime.fromisoformat(previous["read_at"])
        if not timedelta(0) <= age <= timedelta(minutes=2):
            return snapshot
    except (TypeError, ValueError):
        return snapshot
    groups = []
    for group in previous["groups"]:
        buckets = []
        for bucket in group["buckets"]:
            reset = parse_reset(bucket.get("reset"))
            if reset is not None and reset > moment:
                buckets.append(bucket)
        if buckets:
            groups.append({**group, "buckets": buckets})
    return {**previous, "available": False, "stale": True, "groups": groups} if groups else snapshot
