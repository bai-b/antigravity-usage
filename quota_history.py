"""Local quota observations. Estimates compare completed calls with adjacent samples."""

from bisect import bisect_right
from datetime import datetime
from hashlib import sha256
import hmac
import json
from math import isclose
from pathlib import Path
import secrets
from tempfile import NamedTemporaryFile
from threading import Lock


LOCK = Lock()


def read_history(path):
    try:
        value = json.loads(path.read_bytes())
        if isinstance(value.get("secret"), str) and isinstance(value.get("buckets"), dict):
            return value
    except (OSError, ValueError, AttributeError):
        pass
    return {"secret": secrets.token_hex(32), "buckets": {}}


def scope_for(history, identity):
    return hmac.new(history["secret"].encode(), identity.strip().casefold().encode(), sha256).hexdigest()


def parse_reset(value):
    try:
        reset = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return reset if reset.tzinfo is not None else None


def record_quota(path, snapshot, identity):
    if not identity:
        return ""
    with LOCK:
        data = read_history(path)
        scope = scope_for(data, identity)
        moment = datetime.fromisoformat(snapshot["read_at"]).timestamp()
        changed = False
        for group in snapshot["groups"]:
            for bucket in group["buckets"]:
                reset = parse_reset(bucket.get("reset"))
                if not bucket.get("id") or bucket["remaining"] is None or reset is None:
                    continue
                current = [moment, scope, bucket["reset"], bucket["remaining"]]
                points = data["buckets"].get(bucket["id"], [])
                if points:
                    last_time, last_scope, last_reset, last_remaining = points[-1]
                    if (scope == last_scope and reset == parse_reset(last_reset) and bucket["remaining"] == last_remaining
                            and 0 <= moment - last_time < 300):
                        continue
                data["buckets"][bucket["id"]] = [p for p in points[-3000:] if moment - p[0] <= 14 * 86400] + [current]
                changed = True
        if not changed:
            return scope
        path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=path.parent, delete=False) as file:
            temp = Path(file.name)
            file.write(json.dumps(data, separators=(",", ":")).encode())
        try:
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)
        return scope


def estimate_quota(path, scope, period, rows):
    if not scope or not period.get("bucket") or period.get("remaining") is None:
        return None
    cycle_reset = parse_reset(period["reset"])
    points = read_history(path)["buckets"].get(period["bucket"], [])
    if cycle_reset is None or len(points) < 2:
        return None
    observed = sorted(((datetime.fromisoformat(row.get("billed_time", row["time"])).timestamp(),
                        row["uncached"] + row["cached"] + row["written"] + row["output"], row["usd"])
                       for row in rows), key=lambda entry: entry[0])
    timestamps = [entry[0] for entry in observed]
    used, local_tokens, cost, calls, unmatched = 0.0, 0, 0.0, 0, 0.0
    for previous, current in zip(points, points[1:]):
        before, account, reset, fraction = previous
        after, new_account, new_reset, new_fraction = current
        if account != scope or new_account != scope or after <= before:
            continue
        if parse_reset(reset) != cycle_reset or parse_reset(new_reset) != cycle_reset:
            continue
        delta = fraction - new_fraction
        if delta <= 0:
            continue
        segment = observed[bisect_right(timestamps, before):bisect_right(timestamps, after)]
        if not segment:
            if delta >= .02 or isclose(delta, .02):
                unmatched += delta
            continue
        if any(amount is None for _, _, amount in segment):
            continue
        used += delta
        calls += len(segment)
        local_tokens += sum(amount for _, amount, _ in segment)
        cost += sum(amount for _, _, amount in segment)
    calibrated = (used >= .01 or isclose(used, .01)) and calls >= 3 and local_tokens > 0 and cost > 0
    return {"sample_calls": calls, "observed_used": used, "unmatched": unmatched,
            "equivalent_total_tokens": round(local_tokens / used) if calibrated else None,
            "equivalent_remaining_usd": cost / used * period["remaining"] if calibrated else None,
            "equivalent_remaining_tokens": round(local_tokens / used * period["remaining"]) if calibrated else None}


def observed_cycle_start(path, scope, bucket, reset, earliest):
    cycle_reset = parse_reset(reset)
    if not scope or not bucket or cycle_reset is None:
        return None
    points = read_history(path)["buckets"].get(bucket, [])
    for previous, current in reversed(list(zip(points, points[1:]))):
        before, account, old_reset, _ = previous
        after, new_account, new_reset, _ = current
        if account != scope or new_account != scope or parse_reset(new_reset) != cycle_reset:
            continue
        old_end = parse_reset(old_reset)
        if old_end is not None and before <= old_end.timestamp() <= after and earliest <= old_end < cycle_reset:
            return old_end
    return None
