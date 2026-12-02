"""Local task, transcript and artifact details used by the desktop overview."""

from bisect import bisect_left, bisect_right
from collections import defaultdict, deque
from datetime import datetime
import json
from pathlib import Path
import re
import sqlite3
from tempfile import NamedTemporaryFile
from threading import Lock
from urllib.parse import unquote, urlsplit

from file_actions import local_path
from pricing import load_book
from usage import (APP_DATA, UUID, Usage, count_tokens, message,
                   nested, readonly, reference_total, seconds)


BOOKMARK_LOCK = Lock()
OUTPUT_TYPES = {".md", ".pdf", ".docx", ".pptx", ".xlsx", ".csv", ".tsv", ".png", ".jpg",
                ".jpeg", ".svg", ".webp", ".html", ".sql", ".json", ".patch", ".diff",
                ".py", ".js", ".ps1", ".txt", ".parquet", ".zip", ".log", ".ipynb", ".yaml", ".yml"}
FILE_LINK = re.compile(r"\]\((file://[^)\r\n]+)\)", re.I)
VISIBLE_STEPS = {"USER_INPUT", "PLANNER_RESPONSE"}


def tool_call(metadata):
    call = nested(message(metadata, (4,)), 4, (2, 3))
    name, args = call.get(2), call.get(3)
    if not isinstance(name, bytes) or not isinstance(args, bytes):
        return "", {}
    try:
        payload = json.loads(args)
    except ValueError:
        payload = {}
    return name.decode("utf-8", "replace"), payload if isinstance(payload, dict) else {}


def recent_tools(db, turn):
    recent = []
    for idx, raw, status, failed in db.execute(
        "SELECT idx,metadata,status,coalesce(length(error_details),0)>0 FROM steps "
        "WHERE idx>? AND step_type=132 AND status IN(2,3,6,7) ORDER BY idx DESC LIMIT 16", (turn,)
    ):
        try:
            name, args = tool_call(raw)
            meta = message(raw, (1, 8, 32))
            start = seconds(meta, 32) or seconds(meta, 1)
            end = seconds(meta, 8)
        except ValueError:
            continue
        if not name or name.endswith(("update_steps", "task_boundary")):
            continue
        summary = args.get("toolSummary")
        recent.append({"step": idx, "name": name, "summary": summary[:120] if isinstance(summary, str) else "",
                       "state": "running" if status == 2 and not failed else "error" if failed or status in (6, 7) else "done",
                       "start": start, "seconds": end - start if start and end and end >= start else None})
    # An earlier long-running tool may still be relevant while other tools complete.
    return (recent[:5] if any(item["state"] == "running" for item in recent[:5])
            else recent[:4] + [item for item in recent[4:] if item["state"] == "running"][:1])


def transcript(app_data, conversation):
    return app_data / "brain" / conversation / ".system_generated" / "logs" / "transcript.jsonl"


def transcript_lines(path):
    try:
        with path.open(encoding="utf-8-sig", errors="replace") as stream:
            for line in stream:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict) and type(row.get("step_index")) is int:
                    yield row
    except OSError:
        return


def visible_text(row):
    content = row.get("content")
    if not isinstance(content, str):
        return ""
    if row["type"] == "USER_INPUT":
        request = re.search(r"<USER_REQUEST>(.*?)</USER_REQUEST>", content, re.S)
        if request:
            return request[1]
    return content


def transcript_fields(row):
    kind = row.get("type")
    if kind in VISIBLE_STEPS:
        yield ("提问" if kind == "USER_INPUT" else "回复", visible_text(row))
    if kind == "GENERIC" and isinstance(row.get("content"), str) and row["content"].startswith("Command output:"):
        yield "命令输出", row["content"].removeprefix("Command output:").strip()
    if kind == "PLANNER_RESPONSE":
        for call in row.get("tool_calls") or ():
            if isinstance(call, dict) and str(call.get("name") or "").endswith("run_command"):
                args = call.get("args")
                if isinstance(args, dict) and isinstance(args.get("CommandLine"), str):
                    yield "命令", args["CommandLine"]


def search_transcripts(app_data, query, conversation=""):
    with readonly(app_data / "conversation_summaries.db") as db:
        sessions = db.execute("SELECT conversation_id,title FROM conversation_summaries "
                              "WHERE (?='' OR conversation_id=?) ORDER BY last_modified_time DESC",
                              (conversation, conversation)).fetchall()
    results, scanned = [], 0
    needle = query.lower()
    for cid, title in sessions:
        if not UUID.fullmatch(cid or ""):
            continue
        path = transcript(app_data, cid)
        if not path.is_file():
            continue
        turn, hits = None, deque(maxlen=60 - len(results))
        scanned += 1
        for row in transcript_lines(path):
            if row.get("type") == "USER_INPUT":
                turn = row["step_index"]
            for kind, text in transcript_fields(row):
                content = " ".join(text.split())
                offset = content.lower().find(needle)
                if offset < 0:
                    continue
                lo, hi = max(0, offset - 55), offset + len(query) + 100
                hits.append({"id": cid, "title": title or "未命名会话", "kind": kind, "turn": turn,
                             "step": row["step_index"], "date": row.get("created_at"),
                             "snippet": ("…" if lo else "") + content[lo:hi] + ("…" if hi < len(content) else "")})
                break
        if hits:
            indexes = turn_indexes(app_data, cid)
            for hit in reversed(hits):
                if hit["turn"] is not None:
                    i = bisect_left(indexes, hit["turn"])
                    if i < len(indexes) and indexes[i] == hit["turn"]:
                        hit["ordinal"] = i
                results.append(hit)
        if len(results) == 60:
            break
    return {"results": results, "scanned": scanned, "limited": len(results) == 60}


def turn_indexes(app_data, conversation):
    try:
        with readonly(app_data / "conversations" / (conversation + ".db")) as db:
            return [idx for idx, in db.execute("SELECT idx FROM steps WHERE step_type=14 ORDER BY idx")]
    except sqlite3.Error:
        return []


def bookmarks(app_data, request):
    path = app_data / "plugin_data" / "agy-usage" / "turn-bookmarks.json"
    with BOOKMARK_LOCK:
        try:
            items = json.loads(path.read_bytes())
            if not isinstance(items, list):
                items = []
        except (OSError, ValueError):
            items = []
        if request.get("action") == "bookmark-save":
            cid, turn = request.get("conversation"), request.get("turn")
            if not isinstance(cid, str) or not UUID.fullmatch(cid) or type(turn) is not int or turn < 0:
                return {"error": "无法识别会话轮次"}
            label, title = request.get("label"), request.get("title")
            if not isinstance(label, str):
                return {"error": "请输入书签名称"}
            items = [item for item in items if not isinstance(item, dict) or (item.get("id"), item.get("turn")) != (cid, turn)]
            if label.strip():
                items.insert(0, {"id": cid, "turn": turn, "label": label.strip()[:100],
                                 "title": title[:180] if isinstance(title, str) else ""})
            path.parent.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(dir=path.parent, delete=False) as output:
                temporary = Path(output.name)
                output.write(json.dumps(items[:500], ensure_ascii=False).encode("utf-8"))
            try:
                temporary.replace(path)
            finally:
                temporary.unlink(missing_ok=True)
        indexes = {}
        valid = []
        for item in items[:500]:
            if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not UUID.fullmatch(item["id"]) or type(item.get("turn")) is not int:
                continue
            cid = item["id"]
            if cid not in indexes:
                indexes[cid] = turn_indexes(app_data, cid)
            i = bisect_left(indexes[cid], item["turn"])
            valid.append({**item, "ordinal": i if i < len(indexes[cid]) and indexes[cid][i] == item["turn"] else None})
        return {"bookmarks": valid}


def output_category(path):
    if path.suffix.lower() == ".log" or re.search(
        r"(?i)\b(?:tests?|audit|verify|validation|backtest|replay|release|deploy)\b|回测|核验|验收|部署|发布",
        path.stem.replace("_", " ").replace("-", " "),
    ):
        return "evidence"
    if path.suffix.lower() in (".csv", ".tsv", ".parquet", ".xlsx", ".json"):
        return "data"
    if path.suffix.lower() in (".sql", ".py", ".js", ".ps1", ".ipynb", ".patch", ".diff", ".yaml", ".yml"):
        return "code"
    if path.suffix.lower() in (".pdf", ".md", ".docx", ".pptx", ".txt", ".html"):
        return "reports"
    return "other"


def outputs_and_turns(app_data, conversation):
    turns, paths = deque(maxlen=100), {}
    indexes = turn_indexes(app_data, conversation)
    ordinals = {step: i for i, step in enumerate(indexes)}

    def add(value, source, step=None):
        if not isinstance(value, str):
            return
        try:
            if value.lower().startswith("file://"):
                url = urlsplit(value)
                if url.netloc:
                    return
                value = unquote(url.path).lstrip("/")
            path = local_path(value)
            if path is not None and path.suffix.lower() in OUTPUT_TYPES and path.is_file():
                key = str(path)
                entry = paths.setdefault(key, {"name": path.name, "path": key, "category": output_category(path),
                                               "modified": path.stat().st_mtime, "evidence": {}})
                ordinal = bisect_right(indexes, step) - 1 if step is not None else -1
                turn = indexes[ordinal] if ordinal >= 0 else None
                prior = entry["evidence"].get(turn)
                if prior is None or source in ("文件写入", "文件修改"):
                    entry["evidence"][turn] = {"turn": turn, "ordinal": ordinals.get(turn), "step": step, "source": source}
        except (OSError, RuntimeError, ValueError):
            return

    for row in transcript_lines(transcript(app_data, conversation)):
        kind = row.get("type")
        if kind == "USER_INPUT":
            title = " ".join(visible_text(row).split())
            if title:
                turns.append({"turn": row["step_index"], "title": title[:120], "date": row.get("created_at")})
        elif kind == "PLANNER_RESPONSE":
            for match in FILE_LINK.finditer(visible_text(row)):
                add(match[1], "回复链接", row["step_index"])
    try:
        with readonly(app_data / "conversations" / (conversation + ".db")) as db:
            for idx, raw in db.execute("SELECT idx,metadata FROM steps WHERE step_type=132 AND status=3 "
                                   "AND coalesce(length(error_details),0)=0 "
                                   "AND (instr(metadata,?)>0 OR instr(metadata,?)>0 OR instr(metadata,?)>0) ORDER BY idx",
                                   (b"write_file", b"edit_file", b"replace_file_content")):
                name, args = tool_call(raw)
                if name in {"write_file", "edit_file", "replace_file_content", "multi_replace_file_content"}:
                    add(args.get("Path") or args.get("TargetFile"), "文件写入" if name == "write_file" else "文件修改", idx)
    except sqlite3.Error:
        pass
    base = app_data / "brain" / conversation
    for root in (base, base / ".system_generated" / "artifacts"):
        try:
            for path in root.iterdir():
                add(str(path), "会话产物")
        except OSError:
            pass
    latest = indexes[-1] if indexes else turns[-1]["turn"] if turns else None
    outputs = []
    for entry in paths.values():
        evidence = entry.pop("evidence")
        latest_evidence = max(evidence.values(), key=lambda item: item["step"] if item["step"] is not None else -1)
        outputs.append({**entry, **latest_evidence, "current": evidence.get(latest) if latest is not None else None})
    outputs.sort(key=lambda row: (row["current"] is not None, row["step"] or -1, row["modified"]), reverse=True)
    return {"turns": [{**item, "ordinal": ordinals.get(item["turn"])} for item in reversed(turns)],
            "outputs": outputs[:100], "current_turn": latest}


def model_breakdown(app_data, conversation, catalog, *, verified_phases=False):
    usage = Usage(app_data)
    path = app_data / "conversations" / (conversation + ".db")
    try:
        rows = usage.read_conversation(path)
    except FileNotFoundError:
        rows = []
    book = load_book(app_data)
    catalog = catalog or {}
    group_names = {entry["group"]["id"]: entry["group"]["label"]
                   for entry in catalog.values() if entry.get("group")}
    grouped = defaultdict(list)
    for row in rows:
        phase = book.route_phase(row)
        if verified_phases and (row.get("recorded_phase") not in ("planning", "implementing") or not row.get("_response_model")):
            continue
        key = book.model(row) if row.get("_response_model") else row["model"]
        grouped[(phase, key or row["model"])].append(row)
    result = []
    for (phase, model), items in grouped.items():
        labels = {row["label"] for row in items if row.get("_response_model")}
        label = (group_names.get(model) or catalog.get(model, {}).get("label")
                 or (next(iter(labels)) if len(labels) == 1 else model))
        result.append({"phase": phase, "model": label, "calls": len(items),
                       "tokens": sum(map(count_tokens, items)), "usd": reference_total(items, book),
                       "seconds": sum(row["seconds"] or 0 for row in items)})
    return {"models": sorted(result, key=lambda row: (-row["tokens"], row["phase"], row["model"])),
            "errors": len(usage.errors.get(path, ()))}


def workspace_action(request, app_data=APP_DATA, catalog=None):
    try:
        action = request["action"]
        if action in {"bookmarks", "bookmark-save"}:
            return bookmarks(app_data, request)
        cid = request.get("conversation", "")
        if not isinstance(cid, str) or cid and not UUID.fullmatch(cid):
            return {"error": "无法识别会话"}
        if action == "transcript-search":
            query = request.get("query")
            if not isinstance(query, str) or not query.strip() or len(query) > 160:
                return {"error": "请输入 1 至 160 个字符"}
            return search_transcripts(app_data, " ".join(query.split()), cid)
        if not cid:
            return {"error": "请先打开一个会话"}
        if action == "conversation-outputs":
            return outputs_and_turns(app_data, cid)
        if action == "model-breakdown":
            return model_breakdown(app_data, cid, catalog, verified_phases=request.get("verifiedPhases") is True)
        return {"error": "无法识别操作"}
    except (OSError, TypeError, ValueError, sqlite3.Error, OverflowError):
        return {"error": "暂时无法读取或保存本机记录"}
