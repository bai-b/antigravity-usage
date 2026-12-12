"""Add a local usage row to the Antigravity desktop composer through its loopback inspector."""

import argparse
from bisect import bisect_right
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from functools import lru_cache
from hashlib import sha256
import json
import logging
import math
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import socket
import sqlite3
from stat import S_ISREG
from tempfile import NamedTemporaryFile
from threading import Lock
import time
from urllib.parse import urlsplit

from websocket import WebSocketException, create_connection

from file_actions import file_action
from updates import update_action
from workspace_activity import recent_tools, tool_call, workspace_action
from pricing import current_at, load_book, refresh_sources, title_key

try:
    from cdp_guard import heal
except ImportError:  # older installs ship without the self-heal module
    def heal():
        return None

from usage import (APP_DATA, LOOPBACK, ROOT, TZ, UUID, Usage, catalog_limit, catalog_selection, checkpoint_indexes, conversation_projects,
                   count_tokens, effective_seconds, executor_runs, latest_usd_cny, message, LaunchModelCatalog, model_family, model_label, nested,
                   quota_refresh_delay, quota_snapshot, quotas_by_model, read_number, readonly, reference_total, report_options, retain_quota,
                   seconds, wire_fields)


DESKTOP_DATA = Path(os.environ["APPDATA"]) / "Antigravity"
LOCK_PORT = 43827
IPC_PING = b"agy-usage:ping"
IPC_READY = b"agy-usage:ready"
IPC_WAITING = b"agy-usage:waiting"
IPC_DETACH = b"agy-usage:detach"
WEB = ROOT / "web"
BAR_VERSION = 110
BAR = (WEB / "composer-status.js").read_text(encoding="utf-8")
BASE_ASSETS = json.dumps({"theme": (WEB / "theme.css").read_text(encoding="utf-8")})
INSTALL = (
    BAR
    + "\nwindow.__agyUsageStatus.install(" + BASE_ASSETS + ");"
    + "\n" + (WEB / "file-menu.js").read_text(encoding="utf-8")
    + "\n" + (WEB / "task-overview.js").read_text(encoding="utf-8")
    + "\nwindow.__agyUsageStatus.installTaskOverview(" + json.dumps((WEB / "task-overview.css").read_text(encoding="utf-8")) + ");"
    + "\n" + (WEB / "skill-i18n.js").read_text(encoding="utf-8")
)
LOG = logging.getLogger("composer-status")
CONNECTION_ERRORS = (OSError, ValueError, WebSocketException)
IDLE_POLL_SECONDS = 0.35
FAST_POLL_SECONDS = 0.05
TARGET_REFRESH_SECONDS = 2.0
RENDER_HEARTBEAT_SECONDS = 5.0
_DAEMON_PORTS_CACHE = (None, {"http": frozenset(), "https": frozenset()}, "")


@lru_cache(maxsize=1)
def dashboard_bundle():
    html = re.search(r"<body[^>]*>(.*?)</body>", (WEB / "dashboard.html").read_text(encoding="utf-8"), re.S).group(1)
    assets = json.dumps({"html": html, "css": (WEB / "dashboard.css").read_text(encoding="utf-8")})
    view = (WEB / "dashboard.js").read_text(encoding="utf-8")
    return (
        "try {" + view + "\n} catch (error) { console.error('[agy-usage] dashboard bundle failed', error); }"
        + "\nwindow.__agyUsageStatus.installDashboard(" + assets + ");"
    )


def _daemon_app_ports():
    global _DAEMON_PORTS_CACHE
    folder = APP_DATA / "daemon"
    entries = []
    try:
        with os.scandir(folder) as iterator:
            for entry in iterator:
                name = entry.name
                if name.startswith("hub_") and name.endswith(".json"):
                    try:
                        st = entry.stat()
                        entries.append((name, st.st_mtime_ns, st.st_size))
                    except OSError:
                        continue
    except OSError:
        return {"http": frozenset(), "https": frozenset()}, ""
    entries.sort()
    signature = tuple(entries)
    if _DAEMON_PORTS_CACHE[0] == signature:
        return _DAEMON_PORTS_CACHE[1], _DAEMON_PORTS_CACHE[2]
    ports = {"http": set(), "https": set()}
    latest_mtime = -1
    latest_version = ""
    for name, mtime_ns, _ in entries:
        try:
            info = json.loads((folder / name).read_bytes())
            if not isinstance(info, dict):
                continue
            for scheme, field in (("http", "httpPort"), ("https", "httpsPort")):
                value = info.get(field)
                if type(value) is int:
                    ports[scheme].add(value)
            if mtime_ns > latest_mtime and isinstance(info.get("lsVersion"), str):
                latest_mtime = mtime_ns
                latest_version = info["lsVersion"]
        except (OSError, ValueError, AttributeError):
            continue
    frozen = {"http": frozenset(ports["http"]), "https": frozenset(ports["https"])}
    _DAEMON_PORTS_CACHE = (signature, frozen, latest_version)
    return frozen, latest_version


def desktop_launch():
    marker = DESKTOP_DATA / "DevToolsActivePort"
    lines = marker.read_text().splitlines()
    return int(lines[0]), lines[1] if len(lines) > 1 and lines[1] else str(marker.stat().st_mtime_ns)


def desktop_pages(launch=None, *, diagnose=False):
    port, _ = launch or desktop_launch()
    if not 1024 <= port <= 65535:
        return ({}, [], {"http": frozenset(), "https": frozenset()}, "") if diagnose else {}
    app_ports, latest_version = _daemon_app_ports()
    with LOOPBACK.open(f"http://127.0.0.1:{port}/json/list", timeout=2) as response:
        targets = json.load(response)
    pages = {}
    raw_urls = []
    for target in targets:
        if target.get("type") != "page":
            continue
        raw_url = target.get("url", "")
        if diagnose and raw_url and not raw_url.startswith("data:"):
            raw_urls.append(raw_url)
        page = urlsplit(raw_url)
        debug = urlsplit(target.get("webSocketDebuggerUrl", ""))
        if (page.scheme in app_ports and page.hostname == "127.0.0.1"
                and page.port in app_ports[page.scheme] and debug.scheme == "ws" and debug.hostname == "127.0.0.1"
                and debug.port == port and re.fullmatch(r"/devtools/page/[A-Fa-f0-9]+", debug.path)):
            pages[target["id"]] = target["webSocketDebuggerUrl"], f"{page.scheme}://127.0.0.1:{page.port}"
    return (pages, raw_urls, app_ports, latest_version) if diagnose else pages


def evaluate(ws, expression):
    # A connection has one in-flight request at a time.
    ws.send(json.dumps({"id": 1, "method": "Runtime.evaluate", "params": {
        "expression": expression, "returnByValue": True, "silent": True
    }}))
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        message = json.loads(ws.recv())
        if message.get("id") != 1:
            continue
        result = message.get("result", {})
        if "exceptionDetails" in result or "error" in message:
            raise ValueError("Desktop renderer is not ready")
        return result.get("result", {}).get("value")
    raise TimeoutError("Desktop renderer did not respond")


def renderer_code(authority, script):
    origin = json.dumps(authority if "://" in authority else "https://" + authority)
    return "if(location.origin===" + origin + "){\n" + script + "\n}"


def active_context(rows, selected, catalog, window_mode="", *, prices=None, since=None, turns=(), checkpoint=None,
                   executor_routes=()):
    recent = rows[-1] if rows else {}
    selection = catalog_selection(catalog, selected)
    orchestrator = model_label(selected).startswith("orchestrator ")
    legacy_selection = ({key: entry for key, entry in catalog.items()
                         if model_family(selected) in entry.get("aliases", ())}
                        if orchestrator else {})
    matching_models = selection | legacy_selection

    def row_selection(row):
        return catalog_selection(catalog, row.get("model", "")) or catalog_selection(catalog, row.get("label", ""))

    def correlates(row, index):
        identity = row.get("model", "")
        if identity in matching_models or model_label(row.get("label", "")) == model_label(selected):
            return True
        if matching_models.keys() & row_selection(row).keys():
            return True
        turn_index = bisect_right(turns, row["step"]) if turns else 0
        if orchestrator and turn_index:
            start = turns[turn_index - 1]
            for end, planner, executor_tag in reversed(executor_routes):
                if end < start:
                    break
                if end < row["step"]:
                    return planner in matching_models and row.get("_model_tag") == executor_tag
        if not prices or not (turns or since is not None):
            return False
        routes = current_at(prices.routes, row["day"]) or {}
        selected_routes = {tuple(routes[title_key(entry["label"])]) for entry in matching_models.values()
                           if title_key(entry["label"]) in routes}
        if len(selected_routes) != 1:
            return False
        if turns and not turn_index:
            return False
        if not turns and datetime.fromisoformat(row["time"]).timestamp() < since:
            return False
        planner, executor = next(iter(selected_routes))
        executed = prices.model(row) or identity
        if executed == planner:
            return True
        if executed != executor and identity != "gemini-flash-worker-agy":
            return False
        # A direct worker call belongs to the route only after the
        # selected planner has appeared in the same user turn.
        for previous in range(index - 1, -1, -1):
            earlier = rows[previous]
            if (earlier["step"] < turns[turn_index - 1] if turns
                    else datetime.fromisoformat(earlier["time"]).timestamp() < since):
                break
            if earlier.get("model") in matching_models or (prices.model(earlier) or earlier.get("model")) == planner:
                return True
        return False

    source = None
    if selected:
        for index in range(len(rows) - 1, -1, -1):
            row = rows[index]
            if row.get("actual") is not None or row.get("context") is not None:
                if correlates(row, index):
                    source = row
                # An observed call from a different model supersedes older data.
                break
    used = (source.get("actual") if source.get("actual") is not None else source.get("context")) if source else None
    configured = catalog_limit(selection)
    call_limit = source.get("limit") if source else None
    context_limit = (call_limit or (catalog_limit(row_selection(source)) if source else None) or configured)
    after_checkpoint = bool(source and checkpoint is not None and checkpoint > source["step"])
    stale = bool(source and (source is not recent or after_checkpoint
                             or turns and turns[-1] > source["step"]))
    # A stored call limit can lag behind a later, wider call for the same
    # model, so never report more than a full window.
    clamped = bool(used is not None and context_limit and used > context_limit)
    if clamped:
        context_limit = used
    return {
        "context": round(100 * used / context_limit, 1) if used is not None and context_limit else None,
        "used": used, "model_limit": configured, "context_limit": context_limit, "clamped": clamped,
        "call_limit": call_limit,
        "call_model": source.get("label") if source else None, "window_mode": window_mode,
        "waiting_for_call": bool(selected and used is None),
        "stale": stale, "before_compaction": after_checkpoint,
        "breakdown": source.get("breakdown", []) if source else [],
    }


def native_task_checklist(db, turn):
    # The inline checklist is written by update_steps. Arguments from planner
    # steps and unfinished tool calls have not been applied to the host plan.
    for (raw,) in db.execute(
        "SELECT metadata FROM steps WHERE idx>? AND step_type=132 AND status=3 "
        "AND coalesce(length(error_details), 0)=0 AND instr(metadata, ?) > 0 ORDER BY idx DESC",
        (turn, b"update_steps"),
    ):
        try:
            name, payload = tool_call(raw)
            if name != "update_steps":
                continue
        except ValueError:
            continue
        steps = payload.get("steps") if isinstance(payload, dict) else None
        if not isinstance(steps, list):
            continue
        states = [step.get("status") if isinstance(step, dict) else None for step in steps]
        if any(state not in ("pending", "in_progress", "done") for state in states):
            continue
        return {"source": "native", "done": states.count("done"), "total": len(states),
                "in_progress": states.count("in_progress"),
                "items": [{"state": step["status"], "title": str(step.get("description") or step.get("title")
                           or step.get("content") or "未命名步骤")[:180]} for step in steps[:100]]}
    return {}


def recorded_executor_routes(db):
    return tuple(sorted((end, planner_id, executor_tag) for _, end, planner_id, _, executor_tag in executor_runs(db)
                        if end is not None and planner_id))


def step_statistics(path, usage_rows, prices):
    with readonly(path) as db:
        db.execute("BEGIN")
        inputs = db.execute("SELECT idx,metadata FROM steps WHERE step_type=14 ORDER BY idx").fetchall()
        raw_input = inputs[-1][1] if inputs else None
        indexes = [idx for idx, _ in inputs]
        turn_stats = [{"step": idx, "start": seconds(message(raw, (1,)), 1),
                       "response": None, "tool_seconds": 0, "end": None} for idx, raw in inputs]
        checkpoints = checkpoint_indexes(db)
        checkpoint = checkpoints[-1] if checkpoints else None
        turns, steps, tool_time = 0, 0, 0
        for idx, kind, raw in db.execute("SELECT idx,step_type,metadata FROM steps WHERE status=3 ORDER BY idx"):
            steps += 1
            turns += kind == 14
            metadata = message(raw, (1, 4, 8, 32))
            position = bisect_right(indexes, idx) - 1
            turn = turn_stats[position] if position >= 0 else None
            ended = seconds(metadata, 8)
            if turn is not None and kind == 15:
                turn["response"] = idx
                turn["end"] = ended or seconds(metadata, 1)
            if 4 in metadata:
                started = seconds(metadata, 32) or seconds(metadata, 1)
                if started and ended and ended >= started:
                    tool_time += ended - started
                    if turn is not None:
                        turn["tool_seconds"] += ended - started
        groups = [[] for _ in indexes]
        for row in usage_rows:
            position = bisect_right(indexes, row["step"]) - 1
            if position >= 0:
                groups[position].append(row)
        details = []
        for turn, rows in zip(turn_stats, groups):
            if turn["response"] is None or not rows:
                continue
            model_rows = [row for row in rows if row.get("recorded_phase") not in ("checkpoint", "compaction")]
            timings = [row["ttft"] for row in model_rows if row["ttft"] is not None]
            input_tokens = sum(row["uncached"] + row["cached"] + row["written"] for row in rows)
            start, end = turn.pop("start"), turn.pop("end")
            details.append({**turn, "elapsed": end - start if start is not None and end is not None and end >= start else None,
                            "model_seconds": sum(secs for row in model_rows if (secs := effective_seconds(row))) if any(effective_seconds(row) for row in model_rows) else None,
                            "ttft": sum(timings) / len(timings) if timings else None,
                            "cached": sum(row["cached"] for row in rows), "input": input_tokens,
                            "tokens": sum(map(count_tokens, rows)), "usd": reference_total(rows, prices)})
        return {"turns": turns, "steps": steps, "tool_seconds": tool_time, "compactions": len(checkpoints),
                "_since": seconds(message(raw_input, (1,)), 1),
                "_turns": tuple(idx for idx, _ in inputs), "_checkpoint": checkpoint,
                "_turn_metrics": details,
                "_executor_routes": recorded_executor_routes(db),
                "_recent_tools": recent_tools(db, inputs[-1][0]) if inputs else [],
                "_checklist": native_task_checklist(db, inputs[-1][0]) if inputs else {}}


CHECKBOX = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+\[([ xX/\-])\]\s+(\S.*)")
FENCE = re.compile(r"^\s*(`{3,}|~{3,})")
PLAN_FILE = re.compile(r"(?:.*[_-])?(?:task|tasks|plan)\.md(?:\.resolved(?:\.\d+)?)?", re.I)


@lru_cache(maxsize=64)
def parsed_checklist(path, _stamp):
    with path.open("rb") as stream:
        content = stream.read(256_001)
    if len(content) > 256_000:
        return {}
    tasks = []
    fence = ""
    for line in content.decode("utf-8-sig", errors="replace").splitlines():
        boundary = FENCE.match(line)
        if boundary and (not fence or boundary[1][0] == fence[0] and len(boundary[1]) >= len(fence)):
            fence = "" if fence else boundary[1]
        elif not fence and (box := CHECKBOX.match(line)):
            mark = box[1].lower().replace("-", "/")
            indent = len(line[:len(line) - len(line.lstrip())].expandtabs(4))
            tasks.append((indent, mark, box[2][:180]))
    leaves = [task for i, task in enumerate(tasks) if i + 1 == len(tasks) or tasks[i + 1][0] <= task[0]]
    return {"done": sum(mark == "x" for _, mark, _ in leaves), "total": len(leaves),
            "in_progress": sum(mark == "/" for _, mark, _ in leaves),
            "items": [{"state": {"x": "done", "/": "in_progress"}.get(mark, "pending"), "title": title}
                      for _, mark, title in leaves[:100]]} if leaves else {}


def task_checklist(base, since):
    if since is None:
        return {}
    candidates = []
    for folder in (base, base / ".system_generated"):
        try:
            for path in folder.iterdir():
                if not PLAN_FILE.fullmatch(path.name):
                    continue
                info = path.stat()
                if info.st_mtime >= since and info.st_size <= 256_000 and S_ISREG(info.st_mode):
                    candidates.append((info.st_mtime_ns, path))
        except OSError:
            continue
    for stamp, path in sorted(candidates, reverse=True):
        try:
            progress = parsed_checklist(path, stamp)
        except OSError:
            continue
        if progress:
            return progress
    return {}


def task_progress(app_data, conversation, stats, recent=None, prices=None):
    status = ""
    background = False
    try:
        with readonly(app_data / "conversation_summaries.db") as db:
            row = db.execute(
                "SELECT status,not_fully_idle,killed,raw_summary FROM conversation_summaries WHERE conversation_id=?", (conversation,)
            ).fetchone()
            if row:
                runtime, background, killed, raw = row
                status = {
                    "CASCADE_RUN_STATUS_RUNNING": "running",
                    "CASCADE_RUN_STATUS_BUSY": "running",
                    "CASCADE_RUN_STATUS_CANCELING": "canceling",
                    "CASCADE_RUN_STATUS_WAITING_FOR_USER": "waiting",
                }.get(runtime, "idle" if runtime in IDLE_STATUSES else "")
                if killed:
                    status = "canceled"
                elif runtime != CANCELING:
                    summary = message(raw, (8, 25, 28))
                    if 8 in summary:
                        status = "waiting"
                    elif status == "idle" and not background:
                        status = END_REASONS.get(summary.get(28), status)
                        if summary.get(25) and status != "canceled":
                            status = "interrupted"
    except (OSError, sqlite3.Error, ValueError, TypeError):
        pass
    since = stats.get("_since")
    checklist = stats.get("_checklist") or task_checklist(app_data / "brain" / conversation, since)
    phase = ""
    if checklist.get("total") and since is not None and recent and prices:
        try:
            if datetime.fromisoformat(recent["time"]).timestamp() >= since:
                phase = prices.route_phase(recent)
        except ValueError:
            pass
    return {"state": status, "background": bool(background) and status == "idle", "last_phase": phase,
            "activity": stats.get("_recent_tools", []), "started": since, **checklist}


IDLE = "CASCADE_RUN_STATUS_IDLE"
IDLE_STATUSES = {IDLE, "CASCADE_RUN_STATUS_UNSPECIFIED"}
CANCELING = "CASCADE_RUN_STATUS_CANCELING"
WORKING = {"CASCADE_RUN_STATUS_RUNNING": "running", "CASCADE_RUN_STATUS_BUSY": "busy", CANCELING: "canceling"}
# ExecutorTerminationReason: only terminal outcomes that can be shown to the user.
END_REASONS = {
    1: "error", 2: "canceled", 3: "limit", 4: "success", 6: "limit",
    8: "success", 9: "success", 10: "success", 11: "limit",
}


def waiting_kind(raw):
    # CascadeTrajectorySummary.waiting_steps holds indexed Gemini steps.
    step = nested(message(raw, (1,)), 1, (56, 94, 154))
    interaction = nested(step, 56, (20, 21, 22, 23, 19))
    if 154 in step or 22 in interaction or 20 in interaction:
        return "reply"
    if 19 in interaction or 21 in interaction:
        return "approval"
    notification = nested(step, 94, (1, 6, 7))
    if notification.get(1) or notification.get(6):
        return "review"
    if notification.get(7):
        return "reply"
    return "approval" if 23 in interaction else "confirmation"


SIDEBAR_FILE = APP_DATA / "plugin_data" / "agy-usage" / "sidebar.json"
SIDEBAR_LOCK = Lock()
SIDEBAR_LIMITS = (3, 6, 12, 0)
DISPLAY_VALUES = {
    "remember": (True, False), "icons": (False, True), "titleUnread": (False, True),
    "view": ("daily", "recent", "models", "projects", "sessions", "quota"),
    "chart": ("heat", "bars"), "metric": ("total", "calls", "usd"),
}


def display_options(data):
    if not isinstance(data, dict):
        return {}
    return {key: value for key, value in data.items() if key in DISPLAY_VALUES
            and type(value) is type(DISPLAY_VALUES[key][0]) and value in DISPLAY_VALUES[key]}


def filter_presets(data):
    if not isinstance(data, dict):
        return {}
    def valid(key, value):
        if key in ("usageModels", "healthModels"):
            return isinstance(value, list) and len(value) <= 100 and all(
                isinstance(label, str) and len(label) <= 200 for label in value)
        return isinstance(key, str) and len(key) <= 24 and (
            type(value) is bool or isinstance(value, str) and len(value) <= 200)
    return {name: values for name, values in list(data.items())[:20]
            if isinstance(name, str) and 0 < len(name) <= 36 and isinstance(values, dict)
            and len(values) <= 20 and all(valid(key, value) for key, value in values.items())}

def project_budgets(data):
    if not isinstance(data, dict):
        return {}
    valid = {}
    for project, item in list(data.items())[:64]:
        if not isinstance(project, str) or not UUID.fullmatch(project) or not isinstance(item, dict):
            continue
        tokens, usd = item.get("tokens"), item.get("usd")
        amounts = {}
        if type(tokens) is int and 0 < tokens <= 1_000_000_000_000:
            amounts["tokens"] = tokens
        if type(usd) in (int, float) and 0 < usd <= 1_000_000_000 and math.isfinite(usd):
            amounts["usd"] = usd
        if amounts:
            valid[project] = amounts
    return valid


def project_view(data):
    if not isinstance(data, dict):
        return {}
    view = {}
    if type(data.get("expanded")) is bool:
        view["expanded"] = data["expanded"]
    if type(data.get("limit")) is int and data["limit"] in SIDEBAR_LIMITS:
        view["limit"] = data["limit"]
    if isinstance(data.get("lastSession"), str) and UUID.fullmatch(data["lastSession"]):
        view["lastSession"] = data["lastSession"]
    if isinstance(data.get("pins"), list):
        view["pins"] = list(dict.fromkeys(cid for cid in data["pins"][:64]
                                         if isinstance(cid, str) and UUID.fullmatch(cid)))
    return view


def sidebar_settings():
    try:
        data = json.loads(SIDEBAR_FILE.read_bytes())
        views = data.get("projectViews")
        return {key: [item for item in data.get(key, []) if isinstance(item, str) and UUID.fullmatch(item)][:64]
                for key in ("projects", "sessions")} | {"limit": data["limit"] if data.get("limit") in SIDEBAR_LIMITS else 6,
                                                        "display": display_options(data.get("display")),
                                                        "presets": filter_presets(data.get("presets")),
                                                        "budgets": project_budgets(data.get("budgets")),
                                                        "projectViews": {key: cleaned for key, value in views.items()
                                                                         if UUID.fullmatch(key) and (cleaned := project_view(value))}
                                                        if isinstance(views, dict) else {}}
    except (OSError, KeyError, TypeError, ValueError, AttributeError):
        return {"projects": [], "sessions": [], "limit": 6, "display": {}, "presets": {}, "budgets": {}, "projectViews": {}}


def sidebar_change(request):
    with SIDEBAR_LOCK:
        data = sidebar_settings()
        kind, key = request.get("kind"), request.get("key")
        if kind == "limit" and type(key) is int and key in SIDEBAR_LIMITS:
            data["limit"] = key
        elif kind in ("project-view", "project-session-pin") and isinstance(key, str) and UUID.fullmatch(key):
            views = data["projectViews"]
            current = views.get(key, {})
            if kind == "project-view":
                patch = project_view(request.get("view"))
                patch.pop("pins", None)
                if not patch:
                    return {"error": "无法保存项目会话设置。"}
                if all(current.get(name) == value for name, value in patch.items()):
                    return {"settings": data}
                views[key] = current | patch
            else:
                cid = request.get("session")
                if not isinstance(cid, str) or not UUID.fullmatch(cid):
                    return {"error": "无法识别项目会话。"}
                pins = current.get("pins", [])
                if cid in pins:
                    pins.remove(cid)
                elif len(pins) < 64:
                    pins.append(cid)
                else:
                    return {"error": "该项目已置顶 64 个会话。"}
                views[key] = current | {"pins": pins}
        elif kind == "display" and (patch := display_options(key)):
            data["display"].update(patch)
        elif kind == "preset-save" and (preset := filter_presets({key: request.get("filters")} if isinstance(key, str) else {})):
            if key not in data["presets"] and len(data["presets"]) >= 20:
                return {"error": "已保存 20 个预设，请先删除一个"}
            data["presets"].update(preset)
        elif kind == "preset-delete" and isinstance(key, str):
            data["presets"].pop(key, None)
        elif kind == "project-budget" and isinstance(key, str) and UUID.fullmatch(key):
            amounts = request.get("budget")
            budget = project_budgets({key: amounts}).get(key)
            if amounts == {}:
                data["budgets"].pop(key, None)
            elif budget and budget == amounts:
                if key not in data["budgets"] and len(data["budgets"]) >= 64:
                    return {"error": "已设置 64 个项目预算"}
                data["budgets"][key] = budget
            else:
                return {"error": "请输入有效的项目预算"}
        elif kind in ("projects", "sessions") and isinstance(key, str) and UUID.fullmatch(key):
            items = data[kind]
            if key in items:
                items.remove(key)
            elif len(items) < 64:
                items.append(key)
        else:
            return {"error": "无法识别侧栏项目或会话。"}
        SIDEBAR_FILE.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=SIDEBAR_FILE.parent, delete=False) as out:
            path = Path(out.name)
            out.write(json.dumps(data).encode())
        try:
            path.replace(SIDEBAR_FILE)
        finally:
            path.unlink(missing_ok=True)
        return {"settings": data}


def sidebar_snapshot(app_data, activity):
    membership, names = conversation_projects(app_data)
    return {"settings": sidebar_settings(), "projects": names,
            "sessions": [{**item, "project": membership.get(item["id"], "unassigned")} for item in activity["sessions"]]}


def local_action(request, catalog=None):
    if request.get("action") in {"transcript-search", "conversation-outputs", "bookmarks", "bookmark-save", "model-breakdown"}:
        return workspace_action(request, catalog=catalog)
    if request.get("action") == "sidebar-settings":
        try:
            return sidebar_change(request)
        except OSError:
            return {"error": "无法保存侧栏设置。"}
    if request.get("action") == "filter-presets":
        kind = request.get("kind")
        if kind == "list":
            return {"presets": sidebar_settings()["presets"]}
        if kind not in ("preset-save", "preset-delete"):
            return {"error": "无法识别预设操作"}
        try:
            result = sidebar_change(request)
            return {"presets": result["settings"]["presets"]} if "settings" in result else result
        except OSError:
            return {"error": "无法保存筛选预设"}
    if request.get("action") in ("update-check", "update-install"):
        return update_action(request["action"], request.get("version"))
    return file_action(request)


def inferred_task_activity(app_data, item, input_step, cache):
    path = app_data / "conversations" / (item["id"] + ".db")
    try:
        stamp = path.stat().st_mtime_ns
        wal = path.with_suffix(".db-wal")
        try:
            wal_stamp = wal.stat().st_mtime_ns
        except FileNotFoundError:
            wal_stamp = 0
        version = (stamp, wal_stamp, input_step)
        saved = cache.get(item["id"])
        if saved and saved[0] == version:
            return saved[1]
        with readonly(path) as db:
            tools = recent_tools(db, input_step if input_step is not None else -1)
            moments = []
            for raw, in db.execute("SELECT metadata FROM steps WHERE idx>=? ORDER BY idx DESC LIMIT 24",
                                   (input_step if input_step is not None else 0,)):
                meta = message(raw, (1, 8, 32))
                moments.extend(value for field in (1, 8, 32) if (value := seconds(meta, field)))
        tool = next((tool for tool in tools if tool["state"] == "running"), tools[0] if tools else None)
        result = {"step": tool["summary"] or tool["name"] if tool else "",
                  "toolRunning": bool(tool and tool["state"] == "running"),
                  "toolStarted": tool["start"] if tool and tool["state"] == "running" else None,
                  "activityRecorded": bool(moments),
                  "lastStep": max(moments, default=None)}
        cache[item["id"]] = (version, result)
        return result
    except (OSError, ValueError, TypeError, sqlite3.Error):
        return {}


def conversation_activity(app_data, detail_cache=None):
    detail_cache = detail_cache if detail_cache is not None else {}
    with readonly(app_data / "conversation_summaries.db") as db:
        rows = db.execute(
            "SELECT conversation_id, title, status, not_fully_idle, killed, raw_summary, "
            "parent_conversation_id, nesting_depth, last_user_input_time, last_user_input_step_index FROM conversation_summaries "
            "ORDER BY last_modified_time DESC, conversation_id"
        ).fetchall()
    parents = {row[0]: row[6] for row in rows}
    roots, child_pending, children = {}, {}, {}
    for cid, title, status, background, killed, raw, parent, depth, input_time, input_step in rows:
        if not UUID.fullmatch(cid or ""):
            continue
        # Fields from the desktop's CascadeTrajectorySummary and ConversationAnnotations.
        try:
            summary = message(raw, (3, 8, 15, 17, 22, 25, 28))
            metadata = nested(summary, 17, (12, 16))
            source = nested(metadata, 12, (3,))
            annotations = nested(summary, 15, (4, 7, 8))
            modified = seconds(summary, 3)
            viewed = seconds(annotations, 7)
        except ValueError:
            continue
        if annotations.get(4) or metadata.get(16) or summary.get(22) in (22, 23):
            continue
        if source.get(3) and not parent:
            continue
        waiting = ""
        if not killed and status != CANCELING:
            if 8 in summary:
                try:
                    first = next(data for field, data in wire_fields(raw) if field == 8)
                    waiting = waiting_kind(first) if isinstance(first, bytes) else "confirmation"
                except ValueError:
                    waiting = "confirmation"
            elif status == "CASCADE_RUN_STATUS_WAITING_FOR_USER":
                waiting = "confirmation"
        if parent or depth:
            ancestor = parent
            seen = {cid}
            while ancestor in parents and ancestor not in seen and parents[ancestor]:
                seen.add(ancestor)
                ancestor = parents[ancestor]
            if ancestor and ancestor not in seen:
                if waiting:
                    child_pending.setdefault(ancestor, waiting)
                state = ("canceled" if killed else waiting or WORKING.get(status)
                         or ("background" if background else END_REASONS.get(summary.get(28), "idle")))
                children.setdefault(ancestor, []).append({"id": cid, "title": (title or "").strip() or "子智能体",
                                                          "state": state, "modified": modified})
            continue
        item = {"id": cid, "title": (title or "").strip() or "未命名会话"}
        roots[cid] = (item, status, background, killed, waiting, modified, viewed, summary, annotations, input_time, input_step)

    pending, running, completed = [], [], []
    for cid, (item, status, background, killed, waiting, modified, viewed, summary, annotations, input_time, input_step) in roots.items():
        try:
            started = datetime.fromisoformat(input_time)
            if started.tzinfo is None:
                started = started.replace(tzinfo=TZ)
            started = started.timestamp()
        except (TypeError, ValueError, OSError, OverflowError):
            started = None
        if not killed and status != CANCELING and (waiting or cid in child_pending):
            pending.append({**item, "state": waiting or child_pending[cid], "subagent": not waiting,
                            "started": started, "lastActivity": modified})
        elif not killed and status in WORKING:
            running.append({**item, "state": WORKING[status], "started": started, "lastActivity": modified,
                            "inputStep": input_step})
        elif not killed and status in IDLE_STATUSES and background:
            running.append({**item, "state": "background", "started": started, "lastActivity": modified,
                            "inputStep": input_step})
        elif (status in IDLE_STATUSES and not background and modified
              and (annotations.get(8) or int(modified) > (viewed or 0))):
            outcome = END_REASONS.get(summary.get(28))
            if killed or summary.get(25):
                outcome = "canceled" if killed or outcome == "canceled" else "interrupted"
            if outcome:
                revision = f"{input_step}:{input_time}" if input_time and input_step is not None else str(modified)
                completed.append({**item, "revision": revision, "finishedAt": modified, "outcome": outcome,
                                  "inferred": not (annotations.get(8) or viewed)})
    for item in running:
        details = dict(inferred_task_activity(app_data, item, item.pop("inputStep"), detail_cache))
        child_jobs = [child for child in children.get(item["id"], ())
                      if child["state"] in ("running", "busy", "background", "canceling")]
        activity_times = [item["lastActivity"], details.pop("lastStep", None), *(child["modified"] for child in child_jobs)]
        item.update(details, activeChildren=len(child_jobs),
                    lastActivity=max((value for value in activity_times if value), default=None))
    active_ids = {item["id"] for item in running}
    for cid in detail_cache.keys() - active_ids:
        detail_cache.pop(cid)
    return {"pending": pending, "running": running, "completed": completed, "children": children,
            "sessions": [entry[0] for entry in roots.values()]}


def session_metrics(usage, conversation, selected="", catalog=None, window_mode=""):
    catalog = catalog or {}
    if not UUID.fullmatch(conversation):
        return {"reference_usd": 0, "compactions": 0, **active_context([], selected, catalog, window_mode)}
    path = usage.app_data / "conversations" / (conversation + ".db")
    cached_stats = getattr(usage, "step_stats", {})
    usage.step_stats = cached_stats
    try:
        rows = usage.read_conversation(path, context=True)
    except FileNotFoundError:
        cached_stats.pop(path, None)
        rows = []
    except (OSError, ValueError, sqlite3.Error, OverflowError):
        return {}
    stats = {}
    prices = load_book(usage.app_data)
    if path in usage.cached:
        version = (usage.cached[path][0], prices)
        if path not in cached_stats or cached_stats[path][0] != version:
            try:
                stats = step_statistics(path, rows, prices)
            except (OSError, sqlite3.Error, TypeError, ValueError, OverflowError):
                pass
            else:
                stats["reference_usd"] = reference_total(rows, prices)
                cached_stats[path] = (version, stats)
        else:
            stats = cached_stats[path][1]
    progress = task_progress(usage.app_data, conversation, stats, rows[-1] if rows else None, prices)
    display_stats = {key: value for key, value in stats.items() if not key.startswith("_")}
    terminal = ("idle", "success", "error", "canceled", "interrupted", "limit")
    unfinished = stats.get("_turns", ())[-1:] if progress["state"] not in terminal else ()
    if progress["background"]:
        unfinished = stats.get("_turns", ())[-1:]
    display_stats["turn_metrics"] = [item for item in stats.get("_turn_metrics", ()) if item["step"] not in unfinished]
    context_metrics = active_context(usage.contexts.get(path, ()), selected, catalog, window_mode,
                                     prices=prices, since=stats.get("_since"), turns=stats.get("_turns", ()),
                                     checkpoint=stats.get("_checkpoint"), executor_routes=stats.get("_executor_routes", ()))
    if not rows:
        return {"total": 0, "reference_usd": 0, "compactions": usage.compactions.get(path.stem, 0),
                **display_stats, "task_progress": progress, **context_metrics}
    recent = rows[-1]
    speed_history = [
        round(row["output"] / secs, 1) for row in reversed(rows[-60:])
        if row["output"] and row.get("recorded_phase") not in ("checkpoint", "compaction") and (secs := effective_seconds(row))
    ][:16]
    total = sum(map(count_tokens, rows))
    input_tokens = total - sum(row["output"] for row in rows)
    timings = [row["ttft"] for row in rows if row.get("ttft") is not None]
    duration = sum(secs for row in rows if (secs := effective_seconds(row)))
    recent_secs = effective_seconds(recent)
    return {
        "total": total,
        **display_stats,
        "task_progress": progress,
        "model_seconds": duration,
        "average_ttft": sum(timings) / len(timings) if timings else None,
        "uncached": sum(row["uncached"] for row in rows),
        "cached": sum(row["cached"] for row in rows),
        "written": sum(row["written"] for row in rows),
        "output": sum(row["output"] for row in rows),
        "hit": round(100 * sum(row["cached"] for row in rows) / input_tokens, 1) if input_tokens else None,
        "speed": round(recent["output"] / recent_secs, 1) if recent_secs else None,
        "speed_history": speed_history[::-1],
        **context_metrics,
    }


def dashboard_report(usage, filters, snapshot, catalog, fx, budgets=None):
    try:
        report = usage.report(
            filters.get("start", ""), filters.get("end", ""), filters.get("conversation", ""),
            True, filters.get("only") is True, catalog, filters.get("hours") or 0,
            filters.get("day") is True, health=True, health_window=filters.get("health_window", "24h"),
            budgets=budgets, **report_options(filters, snapshot, usage.app_data),
        )
        return {"report": report | {"quota": {k: v for k, v in (snapshot or {}).items() if not k.startswith("_")},
                                     "latest_fx": fx}}
    except (OSError, sqlite3.Error, TypeError, ValueError) as error:
        return {"error": str(error) if isinstance(error, ValueError) else "暂时无法读取本机记录"}


def completed_job(job, description, fallback=None):
    try:
        return job.result()
    except Exception:
        LOG.warning("%s failed", description, exc_info=True)
        return fallback


def remove_renderers(connections, targets):
    for key, ws in connections.items():
        try:
            if key in targets:
                evaluate(ws, renderer_code(targets[key][1], "window.__agyUsageStatus?.remove();"))
        except CONNECTION_ERRORS:
            pass
        finally:
            ws.close()
    connections.clear()


def poll(guard):
    usage = Usage(max_cached=16)
    executor = ThreadPoolExecutor(max_workers=1)
    rate_executor = ThreadPoolExecutor(max_workers=2)
    history = Usage(persist_history=True, fx_executor=rate_executor)
    file_executor = ThreadPoolExecutor(max_workers=2)
    requests = {}
    file_requests = {}
    reports = {}
    catalogs = LaunchModelCatalog()
    quota_cache = {}

    def read_quota(port, force=False):
        expires, previous = quota_cache.get(port, (0, None))
        if force or time.monotonic() >= expires:
            current = quota_snapshot(https_port=port, sample=True)
            snapshot = retain_quota(current, previous)
            quota_cache[port] = (time.monotonic() + quota_refresh_delay(current), snapshot)
            return snapshot
        return retain_quota({"available": False, "groups": []}, previous) if previous.get("stale") else previous

    connections = {}
    targets = {}
    launch = None
    targets_due = 0.0
    last_payloads = {}
    last_render_at = {}
    diag_state = None
    empty_inputs_since = {}
    empty_inputs_logged = set()

    def build_report(filters, snapshot=None, catalog=None, fx=None, force=False):
        budgets = sidebar_settings()["budgets"]
        quota = snapshot if filters.get("cycle") or filters.get("quota_view") else None
        key = load_book(history.app_data), json.dumps([filters, quota, catalog, budgets], sort_keys=True)
        stamp, core = reports.get(key, (0, None))
        fx_ready = history.fx_job is None or history.fx_job[1].done()
        if (force or core is None or time.monotonic() - stamp > 20
                or datetime.fromisoformat(core["valid_until"]) <= datetime.now(TZ)
                or core["fx"]["pending"] and fx_ready):
            cached = dashboard_report(history, filters, snapshot, catalog, fx, budgets)
            if "error" in cached:
                return cached
            core = cached["report"]
            reports[key] = (time.monotonic(), core)
        if len(reports) > 40:
            reports.pop(next(iter(reports)))
        return {"report": dict(core, quota={k: v for k, v in (snapshot or {}).items() if not k.startswith("_")}, latest_fx=fx)}

    week_job = None
    rate_job = rate_executor.submit(latest_usd_cny)
    rate_due, week_due = 0, 0
    prices_job, prices_due = None, 0
    latest_rate, week_usd = None, None
    activity, activity_due, titles = None, 0, {}
    task_detail_cache = {}
    sidebar, sidebar_due, sent_sidebar = None, 0, {}
    display_settings = sidebar_settings()["display"]
    had_windows, last_rate_request = False, time.monotonic()
    cached_sessions = {}
    last_visits = {}
    catalog_revisions = {}
    warmed = False
    attached = False
    detached = False
    try:
        while True:
            try:
                command, sender = guard.recvfrom(65535)
                if command == b"stop":
                    break
                if command == IPC_PING:
                    guard.sendto(IPC_READY if attached else IPC_WAITING, sender)
                if command == IPC_DETACH:
                    remove_renderers(connections, targets)
                    detached, attached = True, False
                    guard.sendto(IPC_DETACH, sender)
            except (TimeoutError, ConnectionResetError):
                # Windows UDP can report ICMP from a short-lived installer probe.
                pass
            if detached:
                continue
            now = time.monotonic()
            if not targets or now >= targets_due:
                try:
                    launch = desktop_launch()
                    targets, raw_urls, _, latest_ver = desktop_pages(launch, diagnose=True)
                    targets_due = now + (TARGET_REFRESH_SECONDS if targets else 1.0)
                    if targets:
                        state_key = ("attached", tuple(sorted(origin for _, origin in targets.values())))
                        if diag_state != state_key:
                            LOG.info("Connected to %d Antigravity window(s) (ls=%s): %s",
                                     len(targets), latest_ver or "unknown", ", ".join(state_key[1]))
                            diag_state = state_key
                    else:
                        state_key = ("no-match", tuple(raw_urls[:4]), latest_ver)
                        if diag_state != state_key:
                            LOG.warning("CDP port %s reachable but 0 matching windows (ls=%s, seen pages=%s)",
                                        launch[0], latest_ver or "unknown", raw_urls[:4])
                            diag_state = state_key
                except (OSError, ValueError, IndexError) as error:
                    targets = {}
                    targets_due = now + 1.0
                    state_key = ("no-cdp", type(error).__name__)
                    if diag_state != state_key:
                        LOG.warning("Desktop CDP unavailable (%s): %s", type(error).__name__, error)
                        diag_state = state_key
                    try:
                        heal()
                    except Exception:
                        LOG.debug("inspector self-heal failed", exc_info=True)
            if rate_job is not None and rate_job.done():
                quote = completed_job(rate_job, "Latest exchange rate")
                if quote is not None:
                    latest_rate = quote
                rate_job, rate_due = None, now + (3600 if quote else 60)
            if targets and not had_windows and now - last_rate_request >= 10:
                rate_due = 0
            had_windows = bool(targets)
            if rate_job is None and targets and now >= rate_due:
                rate_job, last_rate_request = rate_executor.submit(latest_usd_cny), now
            if prices_job is not None and prices_job.done():
                if completed_job(prices_job, "Public pricing refresh"):
                    cached_sessions.clear()
                    week_due = 0
                prices_job = None
            if prices_job is None and targets and now >= prices_due:
                prices_job = rate_executor.submit(refresh_sources, APP_DATA)
                prices_due = now + 300
            if week_job is not None and week_job.done():
                week_usd = completed_job(week_job, "Weekly usage preview", week_usd)
                week_job, week_due = None, now + 30
            for key in list(connections.keys() - targets.keys()):
                connections.pop(key).close()
                sent_sidebar.pop(key, None)
                last_visits.pop(key, None)
                last_payloads.pop(key, None)
                last_render_at.pop(key, None)
                empty_inputs_since.pop(key, None)
                empty_inputs_logged.discard(key)
                request = requests.pop(key, None)
                if request:
                    request[2].cancel()
            for key in file_requests.keys() - targets.keys():
                file_requests.pop(key)[1].cancel()
            if not targets:
                attached = False
                guard.settimeout(1)
                continue
            if now >= activity_due:
                activity_due = now + 2
                try:
                    activity = conversation_activity(usage.app_data, task_detail_cache)
                    titles = {entry["id"]: entry["title"] for entry in activity["sessions"]}
                    if now >= sidebar_due:
                        sidebar_due = now + 3
                        sidebar = sidebar_snapshot(usage.app_data, activity)
                except (OSError, sqlite3.Error):
                    pass
            attached = False
            fast_poll = False
            for key, (url, authority) in targets.items():
                try:
                    if key not in connections:
                        connections[key] = create_connection(
                            url, timeout=3, suppress_origin=True, http_no_proxy=["127.0.0.1"]
                        )
                        fast_poll = True
                    ws = connections[key]
                    probe = evaluate(ws, renderer_code(authority,
                        f"window.__agyUsageStatus?.version === {BAR_VERSION} && window.__agyUsageStatus.probe();"))
                    if probe is False:
                        evaluate(ws, renderer_code(authority, INSTALL))
                        last_payloads.pop(key, None)
                        last_render_at.pop(key, None)
                        probe = evaluate(ws, renderer_code(authority, "window.__agyUsageStatus.probe();"))
                        fast_poll = True
                    if not probe:
                        continue
                    if probe.get("needDashboard"):
                        evaluate(ws, renderer_code(authority, dashboard_bundle()))
                        probe = evaluate(ws, renderer_code(authority, "window.__agyUsageStatus.probe();")) or probe
                        fast_poll = True
                    if probe.get("inputs"):
                        empty_inputs_since.pop(key, None)
                        empty_inputs_logged.discard(key)
                    elif probe.get("currentSession"):
                        started_empty = empty_inputs_since.setdefault(key, now)
                        if key not in empty_inputs_logged and now - started_empty >= 12.0:
                            LOG.warning("Connected window %s has active session %s but 0 composer inputs detected (DOM selectors may have changed)",
                                        authority, probe.get("currentSession"))
                            empty_inputs_logged.add(key)
                    port = int(authority.rsplit(":", 1)[-1])
                    if launch[1] != catalogs.launch:
                        quota_cache.clear()
                        catalog_revisions.clear()
                    catalog = catalogs.get(launch[1], port)
                    revision = catalog_revisions.get(port)
                    if revision is None or revision[0] is not catalog:
                        signature = sha256(json.dumps(catalog, sort_keys=True).encode()).hexdigest()[:8] if catalog else ""
                        revision = catalog, {"version": signature, "count": sum(item.get("selectable") is True
                                                                               for item in catalog.values())}
                        catalog_revisions[port] = revision
                    snapshot = read_quota(port)
                    quotas = quotas_by_model(snapshot["groups"], {item["model"] for item in probe["inputs"]}, catalog)
                    if snapshot.get("stale"):
                        quotas = {label: dict(quota, stale_at=snapshot["read_at"]) for label, quota in quotas.items()}
                    visit = probe.get("currentSession")
                    if visit is None:
                        last_visits.pop(key, None)
                    elif sidebar and isinstance(visit, str) and visit != last_visits.get(key):
                        entry = next((item for item in sidebar["sessions"] if item["id"] == visit), None)
                        if entry and UUID.fullmatch(entry["project"]):
                            try:
                                saved = sidebar_change({"kind":"project-view", "key":entry["project"],
                                                        "view":{"lastSession": visit}})
                                if "settings" in saved:
                                    sidebar = dict(sidebar, settings=saved["settings"])
                                    last_visits[key] = visit
                            except OSError:
                                LOG.debug("Could not remember project session", exc_info=True)
                        elif entry or not visit:
                            last_visits[key] = visit
                    if not warmed:
                        warmed = True
                        warm = dict(start="", end="", conversation=next((item["id"] for item in probe["inputs"]), ""),
                                    only=False, hours=0, day=False, health_window="24h", project="", cycle="",
                                    quota_group="", comparison_view=False, request_view=False, quota_view=False,
                                    sessions_view=False, request_model="", request_status="", request_page=0,
                                    request_origin="", request_bucket="", request_group="", request_anchor="")
                        executor.submit(build_report, warm, snapshot, catalog, latest_rate)
                    sessions = []
                    for item in probe["inputs"]:
                        cache_key = (port, item["id"], item["model"], item["windowMode"])
                        expires, metrics = cached_sessions.get(cache_key, (0, {}))
                        if time.monotonic() >= expires:
                            metrics = session_metrics(usage, item["id"], item["model"], catalog, item["windowMode"]) or metrics
                            cached_sessions[cache_key] = (time.monotonic() + 2, metrics)
                        visible = set(item.get("visibleSteps", ()))
                        turn_metrics = [turn for turn in metrics.get("turn_metrics", ()) if turn["response"] in visible]
                        sessions.append({**{k: v for k, v in item.items() if k != "visibleSteps"},
                                         "usage": dict(metrics, turn_metrics=turn_metrics)})
                    pending = probe.get("request")
                    request = requests.get(key)
                    request_key = (pending["epoch"], pending["id"]) if pending else None
                    if request and request[:2] != request_key:
                        request[2].cancel()
                        requests.pop(key)
                        request = None
                    if pending and not request:
                        if pending.get("force") is True:
                            snapshot = read_quota(port, force=True)
                        request = (*request_key, executor.submit(build_report, pending["filters"],
                                                                 snapshot, catalog, latest_rate, pending.get("force") is True))
                        requests[key] = request
                    completed = None
                    if request and request[2].done():
                        result = completed_job(request[2], "Dashboard report", {"error": "用量读取失败，请刷新重试"})
                        completed = {"epoch": request[0], "id": request[1], **result}
                    file_result = None
                    file_pending = probe.get("fileAction")
                    file_request = file_requests.get(key)
                    pending_file_id = file_pending.get("id") if isinstance(file_pending, dict) else None
                    if file_request and file_request[0] != pending_file_id:
                        file_request[1].cancel()
                        file_requests.pop(key)
                        file_request = None
                    if not file_request and type(pending_file_id) is int:
                        file_request = (pending_file_id, file_executor.submit(local_action, file_pending, catalog))
                        file_requests[key] = file_request
                    if file_request and file_request[1].done():
                        result = completed_job(file_request[1], "Local action", {"error": "本机操作失败，请重试。"})
                        file_result = {"id": file_request[0], **result}
                    display_receipt = None
                    change = probe.get("displayChange")
                    if isinstance(change, dict) and type(change.get("id")) is int:
                        try:
                            saved = sidebar_change({"kind": "display", "key": change.get("patch")})
                            if "settings" in saved:
                                display_settings = saved["settings"]["display"]
                            display_receipt = {"id": change["id"], "error": saved.get("error")}
                        except OSError:
                            display_receipt = {"id": change["id"], "error": "显示设置保存失败"}
                    for session in sessions:
                        session["title"] = titles.get(session["id"], "")
                    payload = {"sessions": sessions, "quotas": quotas, "completed": completed,
                               "activity": {k: v for k, v in activity.items() if k not in {"sessions", "children"}} if activity else None,
                               "children": {item["id"]: activity["children"].get(item["id"], []) for item in sessions} if activity else {},
                               "fileResult": file_result, "display": display_settings, "displayReceipt": display_receipt,
                               "diagnostic": {"catalog": revision[1], "available": snapshot["available"],
                                              "stale": bool(snapshot.get("stale")), "readAt": snapshot.get("read_at"),
                                              "groups": len(snapshot["groups"])},
                               "preview": {"week_usd": week_usd, "rate": latest_rate}}
                    if key not in sent_sidebar or sent_sidebar[key] != sidebar:
                        payload["sidebar"] = sidebar
                    payload_json = json.dumps(payload)
                    needs_render = (
                        payload_json != last_payloads.get(key)
                        or not probe.get("mounted", True)
                        or completed is not None
                        or file_result is not None
                        or display_receipt is not None
                        or now - last_render_at.get(key, 0.0) >= RENDER_HEARTBEAT_SECONDS
                    )
                    if needs_render:
                        evaluate(ws, renderer_code(authority, f"window.__agyUsageStatus.render({payload_json});"))
                        last_payloads[key] = payload_json
                        last_render_at[key] = now
                        sent_sidebar[key] = sidebar
                    if pending or file_pending or change or completed is not None or file_result is not None or display_receipt is not None:
                        fast_poll = True
                    if completed is not None:
                        requests.pop(key)
                    if file_result is not None:
                        file_requests.pop(key)
                    attached = True
                except CONNECTION_ERRORS:
                    sent_sidebar.pop(key, None)
                    last_payloads.pop(key, None)
                    last_render_at.pop(key, None)
                    targets_due = 0.0
                    if key in connections:
                        connections.pop(key).close()
            if requests or file_requests:
                fast_poll = True
            guard.settimeout(FAST_POLL_SECONDS if fast_poll else IDLE_POLL_SECONDS)
            if week_job is None and now >= week_due:
                week_job = executor.submit(history.week_reference_usd)
    finally:
        executor.shutdown(wait=False, cancel_futures=True)
        rate_executor.shutdown(wait=False, cancel_futures=True)
        file_executor.shutdown(wait=False, cancel_futures=True)
        remove_renderers(connections, targets)


def doctor():
    ok = True
    def report(status, label, detail):
        nonlocal ok
        if status == "FAIL":
            ok = False
        print(f"[{status}] {label}: {detail}")

    # 1. CDP port & targets
    pages = {}
    try:
        launch = desktop_launch()
        pages, raw_urls, app_ports, latest_ver = desktop_pages(launch, diagnose=True)
        if pages:
            report("OK", "CDP & 窗口发现", f"CDP={launch[0]}, ls={latest_ver or '?'}, 匹配 {len(pages)} 个窗口 ({', '.join(o for _, o in pages.values())})")
        else:
            report("FAIL", "CDP & 窗口发现", f"CDP={launch[0]} 可达但匹配 0 个窗口 (ls={latest_ver or '?'}, 页面={raw_urls[:3]})")
    except (OSError, ValueError, IndexError) as error:
        report("FAIL", "CDP & 窗口发现", f"无法读取 DevToolsActivePort 或访问 CDP ({error})")

    # 2. Sidecar UDP bridge
    try:
        with closing(socket.socket(socket.AF_INET, socket.SOCK_DGRAM)) as channel:
            channel.settimeout(0.8)
            channel.connect(("127.0.0.1", LOCK_PORT))
            channel.send(IPC_PING)
            reply = channel.recv(64)
            if reply == IPC_READY:
                report("OK", "Sidecar 桥接", f"UDP {LOCK_PORT} 响应 ready")
            else:
                report("WARN", "Sidecar 桥接", f"UDP {LOCK_PORT} 响应 {reply!r}")
    except OSError as error:
        report("FAIL", "Sidecar 桥接", f"UDP {LOCK_PORT} 无响应 ({error})")

    # 3. RPC model catalog & quota
    if pages:
        first_url, first_origin = next(iter(pages.values()))
        port = int(first_origin.rsplit(":", 1)[-1])
        catalog = LaunchModelCatalog().get(launch[1], port)
        snap = quota_snapshot(https_port=port)
        if catalog:
            report("OK", "模型目录 RPC", f"端口 {port} 读取到 {len(catalog)} 个模型")
        else:
            report("FAIL", "模型目录 RPC", f"端口 {port} 未读取到模型目录")
        if snap.get("available"):
            report("OK", "额度快照 RPC", f"读取成功，共 {len(snap.get('groups', []))} 组额度")
        else:
            report("WARN", "额度快照 RPC", "暂不可用（可能未登录或限流）")

        # 4. Live DOM injection check
        try:
            ws = create_connection(first_url, timeout=3, suppress_origin=True, http_no_proxy=["127.0.0.1"])
            try:
                info = evaluate(ws, renderer_code(first_origin, (
                    "(() => { const s = window.__agyUsageStatus; if (!s) return null; "
                    "const p = s.probe?.(); return {version: s.version, mounted: p?.mounted, "
                    "inputs: p?.inputs?.length || 0, model: p?.inputs?.[0]?.model || '', "
                    "dashboardLoaded: typeof s.createDashboard === 'function', "
                    "nodes: document.querySelectorAll('[data-agy-usage], [data-agy-usage-bar], [data-agy-usage-sidebar], [class*=\"agy-usage\"]').length}; })()"
                )))
            finally:
                ws.close()
            if info and info.get("version") == BAR_VERSION:
                report("OK", "前端 DOM 注入",
                       f"v{info['version']}, mounted={info.get('mounted')}, inputs={info.get('inputs')}, "
                       f"model={info.get('model') or '-'}, nodes={info.get('nodes')}, dashboardLoaded={info.get('dashboardLoaded')}")
            else:
                report("FAIL", "前端 DOM 注入", f"未检测到预期版本 v{BAR_VERSION}（实际={info}）")
        except CONNECTION_ERRORS as error:
            report("FAIL", "前端 DOM 注入", f"WebSocket 检查失败 ({error})")

    # 5. Local data scale
    hub_count = sum(1 for _ in (APP_DATA / "daemon").glob("hub_*.json"))
    db_count = sum(1 for _ in (APP_DATA / "conversations").glob("*.db"))
    hist_db = APP_DATA / "agy_usage_history_v5.sqlite"
    hist_size = f"{hist_db.stat().st_size / 1024:.1f} KB (SQLite v5)" if hist_db.is_file() else "尚未生成 SQLite 缓存"
    report("OK", "本机数据规模", f"hub_*.json={hub_count}, conversations/*.db={db_count}, 历史缓存={hist_size}")
    return 0 if ok else 1


def run():
    with closing(socket.socket(socket.AF_INET, socket.SOCK_DGRAM)) as guard:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            guard.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            guard.bind(("127.0.0.1", LOCK_PORT))
        except OSError:
            return
        guard.settimeout(0.15)
        poll(guard)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--stop", action="store_true")
    parser.add_argument("--doctor", action="store_true")
    args = parser.parse_args()
    if args.stop:
        with closing(socket.socket(socket.AF_INET, socket.SOCK_DGRAM)) as signal:
            signal.sendto(b"stop", ("127.0.0.1", LOCK_PORT))
    elif args.doctor:
        raise SystemExit(doctor())
    else:
        logs = Path(os.environ["LOCALAPPDATA"]) / "AntigravityUsage"
        logs.mkdir(exist_ok=True)
        handler = RotatingFileHandler(logs / "composer.log", maxBytes=64000, backupCount=1, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        LOG.setLevel(logging.INFO)
        LOG.addHandler(handler)
        try:
            run()
        except Exception:
            LOG.exception("Usage status stopped")
            raise
