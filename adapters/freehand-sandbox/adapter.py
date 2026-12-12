"""Read-only Agent Baton v1 adapter for FreeHandSandbox / FreeHand 0.1.4."""

import hashlib
import json
import os
from pathlib import Path
import re
import sys

ROOT = Path.home() / ".local/state/fhs/freehand/sessions"
COMPACTED = "The conversation history before this point was compacted into the following summary:"


def directory(sid):
    if not re.fullmatch(r"[A-Za-z0-9_-]+", sid) or (ROOT / sid).is_symlink():
        raise ValueError
    return ROOT / sid


def metadata(sid):
    folder = directory(sid)
    data = json.loads((folder / "session.json").read_bytes())
    prefix, _, suffix = sid.rpartition("-")
    if data["id"] != sid and not (data["id"] == prefix and suffix.isdecimal()):
        raise ValueError
    try:
        updated = (folder / "transcript.json").stat()
    except FileNotFoundError:
        updated = (folder / "session.json").stat()
    return dict(id=sid, title=data.get("title") or sid, cwd=data.get("cwd"),
                archived=data.get("archived", False),
                updatedAtMs=updated.st_mtime_ns // 1000000)


def transcript(sid):
    path = directory(sid) / "transcript.json"
    with path.open("rb") as stream:
        before = os.fstat(stream.fileno())
        raw = stream.read(32 * 1024 * 1024 + 1)
        if len(raw) > 32 * 1024 * 1024:
            raise ValueError
        after = path.stat()
        if (before.st_ino, before.st_mtime_ns, before.st_size) != (
                after.st_ino, after.st_mtime_ns, len(raw)):
            raise ValueError
    data = json.loads(raw)
    items = data["items"] if isinstance(data, dict) else data
    if not isinstance(items, list):
        raise ValueError
    messages = []
    complete = True
    # Chat and Anthropic encode harness notes as user messages. They cannot
    # safely be treated as a Responses transcript.
    if any("type" not in item and "role" in item for item in items):
        raise NotImplementedError
    for i, item in enumerate(items):
        if item["type"] in ("function_call", "function_call_output", "reasoning"):
            continue
        if item["type"] != "message":
            complete = False
            continue
        role = item["role"]
        parts = item["content"]
        if any(p.get("text", "").startswith(COMPACTED) for p in parts):
            complete = False
            continue
        if role == "assistant" and i + 1 < len(items) and items[i + 1].get("type") == "function_call":
            continue  # progress immediately before a tool invocation
        if role in ("developer", "system"):
            continue
        if role not in ("user", "assistant"):
            complete = False
            continue
        expected = "input_text" if role == "user" else "output_text"
        if any(p["type"] != expected for p in parts):
            complete = False
        text = "".join(p["text"] for p in parts if p["type"] == expected)
        if not messages and role == "user" and text.startswith("<context>\n<environment>\n"):
            _, marker, text = text.partition("\n</context>\n\n")
            if not marker or "\n</context>\n\n" in text:
                complete = False
                continue
        if text:
            messages.append(dict(role=role, text=text))
        else:
            complete = False
    return dict(id=sid, messages=messages, completeness="full" if complete else "partial",
                revision="v1.2-" + hashlib.sha256(raw).hexdigest(), updatedAtMs=before.st_mtime_ns // 1000000)


def run(request):
    params = request["params"]
    op = request["operation"]
    if request["protocolVersion"] != 1:
        return dict(error="unsupported")
    if op == "list_sessions":
        rows = []
        full = True
        try:
            folders = list(ROOT.iterdir())
        except FileNotFoundError:
            folders = []
        for folder in folders:
            if folder.name.startswith(".") or not folder.is_dir():
                continue
            try:
                row = metadata(folder.name)
            except (OSError, ValueError, TypeError, KeyError):
                full = False
                continue
            if params["includeArchived"] or not row["archived"]:
                rows.append(row)
        return dict(result=dict(sessions=rows, completeness="full" if full else "partial"))
    if op == "resolve_session":
        return dict(result=metadata(params["id"]))
    if op == "read_messages":
        metadata(params["id"])
        try:
            return dict(result=transcript(params["id"]))
        except NotImplementedError:
            return dict(error="unsupported")
        except FileNotFoundError:
            return dict(error="unavailable")
    return dict(error="unsupported")


if __name__ == "__main__":
    try:
        response = run(json.load(sys.stdin))
    except FileNotFoundError:
        response = dict(error="not_found")
    except (ValueError, TypeError, KeyError, OSError, AttributeError):
        response = dict(error="unavailable")
    print(json.dumps(dict(protocolVersion=1, **response), ensure_ascii=False))
