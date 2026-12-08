"""Read token usage from local Gemini CLI chat records."""

from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import stat


MAX_LEGACY_BYTES = 64 * 1024 * 1024
MAX_LINE_BYTES = 16 * 1024 * 1024
MODEL_NAME = re.compile(r"(?:google/|models/)?(gemini(?:[-.][a-z0-9._-]{1,99})?)", re.IGNORECASE | re.ASCII)
_file_cache = {}


def _chat_paths():
    roots = [Path.home() / ".gemini"]
    if gem_home := os.environ.get("GEMINI_HOME"):
        roots.insert(0, Path(gem_home).expanduser())
    if cli_home := os.environ.get("GEMINI_CLI_HOME"):
        roots.insert(0, Path(cli_home).expanduser() / ".gemini")
    seen = set()
    for root in roots:
        for project in (root / "tmp").glob("*"):
            if project.is_symlink():
                continue
            chats = project / "chats"
            if chats.is_symlink():
                continue
            files = list(chats.glob("session-*.json")) + list(chats.glob("session-*.jsonl"))
            for nested in chats.glob("*"):
                if nested.is_dir() and not nested.is_symlink():
                    files.extend(nested.glob("*.jsonl"))
            for path in files:
                try:
                    absolute = path.resolve()
                    metadata = path.lstat()
                except (OSError, RuntimeError, ValueError):
                    continue
                if absolute in seen or not stat.S_ISREG(metadata.st_mode):
                    continue
                seen.add(absolute)
                yield absolute, metadata


def _identity(value):
    if not isinstance(value, str) or not 0 < len(value) <= 256:
        return ""
    return hashlib.sha256(value.encode("utf-8", errors="replace")).hexdigest()[:24]


def _time(value, fallback):
    if isinstance(value, str) and len(value) < 64:
        try:
            date = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if date.tzinfo is not None:
                return round(date.timestamp(), 3)
        except (OverflowError, OSError, ValueError):
            pass
    return fallback


def _count(value):
    return value if type(value) is int and 0 < value <= 10**12 else 0


def _step(message, fallback):
    if not isinstance(message, dict) or message.get("type") != "gemini":
        return None
    key = _identity(message.get("id"))
    tokens = message.get("tokens")
    if not key or not isinstance(tokens, dict):
        return None
    prompt = _count(tokens.get("input"))
    # The prompt includes its cached subset. Tool prompts and thoughts are separate.
    cached = min(prompt, _count(tokens.get("cached")))
    uncached = prompt - cached + _count(tokens.get("tool"))
    output = _count(tokens.get("output")) + _count(tokens.get("thoughts"))
    if not (uncached or cached or output):
        return None
    model = message.get("model")
    match = MODEL_NAME.fullmatch(model) if isinstance(model, str) else None
    return {
        "k": key,
        "t": _time(message.get("timestamp"), fallback),
        "m": match[1].lower() if match else "gemini-unknown",
        "in": uncached,
        "cr": cached,
        "cw": 0,
        "out": output,
    }


def _records(path, size):
    with path.open("rb") as stream:
        if path.suffix == ".json":
            if size <= MAX_LEGACY_BYTES:
                raw = stream.read(MAX_LEGACY_BYTES + 1)
                if len(raw) <= MAX_LEGACY_BYTES:
                    yield json.loads(raw)
            return
        while raw := stream.readline(MAX_LINE_BYTES + 1):
            if len(raw) > MAX_LINE_BYTES:
                # Skip the remainder of an oversized line without parsing fragments.
                while raw and not raw.endswith(b"\n"):
                    raw = stream.readline(MAX_LINE_BYTES + 1)
                continue
            if b'"tokens"' not in raw and b'"sessionId"' not in raw:
                continue
            try:
                yield json.loads(raw)
            except (RecursionError, ValueError):
                continue


def _read_chat(path, metadata):
    session_id = ""
    steps = {}
    fallback = round(metadata.st_mtime, 3)
    for record in _records(path, metadata.st_size):
        if not isinstance(record, dict):
            continue
        update = record.get("$set")
        if isinstance(update, dict):
            record = update
        if identifier := _identity(record.get("sessionId")):
            session_id = identifier
        fallback = _time(record.get("startTime"), fallback)
        messages = record.get("messages")
        # Retain usage for completed requests even if the chat was later rewound.
        candidates = messages if isinstance(messages, list) else (record,)
        for message in candidates:
            if step := _step(message, fallback):
                steps[step["k"]] = step
    if not session_id:
        return "", {}
    return session_id, steps


def sync_gemini_entries(ledger_convs, live_ids):
    """Merge Gemini CLI chat usage into the local ledger by session and message."""
    sessions = {}
    next_cache = {}
    for path, metadata in sorted(_chat_paths(), key=lambda file: file[1].st_mtime_ns):
        signature = (metadata.st_dev, metadata.st_ino, metadata.st_size, metadata.st_mtime_ns)
        previous = _file_cache.get(path)
        try:
            parsed = previous[1] if previous and previous[0] == signature else _read_chat(path, metadata)
        except (OSError, RecursionError, ValueError):
            continue
        next_cache[path] = (signature, parsed)
        session_id, steps = parsed
        if not session_id:
            continue
        lid = f"gemini:{session_id}"
        live_ids.add(lid)
        _, _, seen_steps = sessions.get(lid, (0, 0.0, {}))
        seen_steps.update(steps)
        sessions[lid] = (metadata.st_size, round(metadata.st_mtime, 3), seen_steps)
    _file_cache.clear()
    _file_cache.update(next_cache)

    changed = False
    for lid, (size, mtime, steps) in sessions.items():
        if not steps:
            continue
        previous = ledger_convs.get(lid) or {}
        all_steps = {step["k"]: step for step in previous.get("steps", [])}
        all_steps.update(steps)
        entry = {
            "id": lid,
            "app": "gemini",
            "title": "Gemini CLI session",
            "size": size,
            "mtime": mtime,
            "steps": list(all_steps.values()),
        }
        if previous != entry:
            ledger_convs[lid] = entry
            changed = True
    return changed
