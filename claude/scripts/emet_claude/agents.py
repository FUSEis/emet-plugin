"""Subagent runs. Each run is sent as a trace of its own, built from the subagent's own file."""

from __future__ import annotations

import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from . import pending, storage, timestamps, transcript
from .transcript import Entry

# How long a file must be unchanged before the sweep takes its last run for a finished one
SETTLE_S = 30
# How many levels of parent agents are followed to the turn that started them
MAX_PARENT_DEPTH = 4
# The run key is the run's first entry uuid; trace ids stay within pending.plain's 100 characters
KEY_LENGTH = 48
# Longest agent id sent: it is in the trace id and the root span id
AGENT_ID_MAX = 40
KIND = re.compile(r"[A-Za-z0-9][A-Za-z0-9 _.:/-]{0,63}")
MAX_META_BYTES = 1_000_000
Items = List[Tuple[int, Entry]]


@dataclass
class Run:
    """One run of a subagent: from the message that started it to the answer that ended it."""

    agent_id: str
    path: Path
    meta: Dict[str, Any]
    items: Items
    # Whether the run ends in an answer. A run no later run follows can still be going on
    complete: bool = True
    ended: float = 0.0
    started: float = 0.0
    key: str = field(init=False)

    def __post_init__(self) -> None:
        first = self.items[0]
        named = re.sub(r"[^A-Za-z0-9_-]", "", str(first[1].get("uuid") or ""))[:KEY_LENGTH]
        self.key = named or f"at{first[0]}"

    @property
    def trace_id(self) -> str:
        return f"agent-{self.agent_id}-{self.key}"


def agent_id(value: Any) -> str:
    """Returns the id of a subagent when it is a plain name of at most AGENT_ID_MAX characters, else ""."""
    named = pending.plain(value)
    return named if len(named) <= AGENT_ID_MAX else ""


def kind(value: Any) -> str:
    """Returns an agent type when it is a short plain name, else ""."""
    return value if isinstance(value, str) and KIND.fullmatch(value) else ""


def meta_path(path: Path) -> Path:
    return path.with_name(path.name[: -len(".jsonl")] + ".meta.json")


def meta_of(path: Path) -> Optional[Dict[str, Any]]:
    """Returns what Claude Code recorded of a subagent it launched, or None for any other agent: it names no tool call or cannot be read."""
    target = meta_path(path)
    try:
        fd = os.open(str(target), storage.READ_FLAGS)
    except (OSError, ValueError):
        return None
    try:
        opened = os.fstat(fd)
        # Only a regular file with one name: a pipe or a hard link is refused
        if not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1 or opened.st_size > MAX_META_BYTES:
            return None
        with os.fdopen(fd, "rb", closefd=False) as handle:
            meta = storage.loads(handle.read(MAX_META_BYTES).decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    finally:
        os.close(fd)
    return meta if isinstance(meta, dict) and isinstance(meta.get("toolUseId"), str) and meta["toolUseId"] else None


def listed(session: Path) -> List[Path]:
    """Returns the session's own subagent files, oldest name first."""
    folder = transcript.session_folder(session) / "subagents"
    try:
        found = sorted(folder.glob("agent-*.jsonl"))
    except OSError:
        return []
    return [path for path in found if agent_id(agent_id_of(path)) and transcript.own_subagent_file(session, path)]


def agent_id_of(path: Path) -> str:
    return path.name[len("agent-") : -len(".jsonl")]


def resumes(entry: Entry) -> bool:
    """Says whether the entry resumes a subagent: Claude Code 2.1.305 writes the message as a meta entry from the coordinator."""
    origin = entry.get("origin")
    parts = transcript.content_parts(entry)
    is_coordinator = isinstance(origin, dict) and origin.get("kind") == "coordinator"
    return entry.get("type") == "user" and is_coordinator and bool(parts) and not any(part.get("type") == "tool_result" for part in parts)


def split_runs(items: Items) -> List[Items]:
    """Splits a subagent's entries into runs. A run starts at a message that is no tool result, after an answer; a resume adds one."""
    runs: List[Items] = []
    calling: Set[str] = set()
    answered = True
    for item in items:
        entry = item[1]
        if entry.get("type") == "assistant":
            message = entry.get("message") or {}
            named = str(message.get("id") or entry.get("uuid") or "")
            if any(part.get("type") == "tool_use" for part in transcript.content_parts(entry)):
                calling.add(named)
            answered = named not in calling
        elif (transcript.starts_turn(entry) or resumes(entry)) and (answered or not runs):
            runs.append([])
            answered = False
        if not runs:
            runs.append([])
        runs[-1].append(item)
    return runs


def ends_in_answer(items: Items) -> bool:
    """Says whether the run's last entry is a reply with no tool call in it."""
    last = items[-1][1]
    if last.get("type") != "assistant":
        return False
    named = (last.get("message") or {}).get("id")
    return not any(
        part.get("type") == "tool_use"
        for _, entry in items
        if entry.get("type") == "assistant" and (entry.get("message") or {}).get("id") == named
        for part in transcript.content_parts(entry)
    )


def runs_of(path: Path, meta: Dict[str, Any], items: Items) -> List[Run]:
    parts = split_runs(items)
    runs = []
    for index, part in enumerate(parts):
        # A run a later one follows is over. The last one is over when it ends in an answer
        run = Run(agent_id_of(path), path, meta, part, index < len(parts) - 1 or ends_in_answer(part))
        times = [at.timestamp() for at in timestamps.of(entry for _, entry in part)]
        run.ended = max(times, default=0.0)
        run.started = min(times, default=0.0)
        runs.append(run)
    return runs


def last_text(items: Items) -> str:
    """Returns the last text the subagent wrote in the run, or ""."""
    for _, entry in reversed(items):
        if entry.get("type") == "assistant":
            found = "\n".join(part.get("text") or "" for part in transcript.content_parts(entry) if part.get("type") == "text").strip()
            if found:
                return found
    return ""


def finish(run: Run, message: str) -> None:
    """Adds the answer the hook named when the file does not end in it yet: Claude Code writes the file after the hook runs."""
    # A stop with no message: the last text the subagent wrote itself is its answer
    message = message or last_text(run.items)
    # The file can end in an earlier answer while the hook names a newer one: the hook's wins
    if not message or (ends_in_answer(run.items) and message.strip() == last_text(run.items)):
        return
    last_offset, last = run.items[-1]
    entry: Entry = {
        "type": "assistant",
        "uuid": f"final-{run.agent_id}"[:64],
        "timestamp": last.get("timestamp"),
        "message": {"id": f"final-{run.agent_id}"[:64], "role": "assistant", "content": [{"type": "text", "text": message}]},
    }
    run.items.append((last_offset, entry))
    run.complete = True


def parent_trace_id(session: Path, meta: Dict[str, Any], turns: List[Items]) -> str:
    """Returns the trace id of the turn whose model call started this subagent, or its chain of subagents. "" when none is found."""
    folder = transcript.session_folder(session) / "subagents"
    for _ in range(MAX_PARENT_DEPTH):
        parent = meta.get("parentAgentId")
        if not parent:
            break
        found = meta_of(folder / f"agent-{parent}.jsonl") if agent_id(parent) else None
        if found is None:
            return ""
        meta = found
    wanted = meta.get("toolUseId")
    for turn in turns:
        for _, entry in turn:
            if entry.get("type") == "assistant" and any(
                part.get("type") == "tool_use" and part.get("id") == wanted for part in transcript.content_parts(entry)
            ):
                return transcript.turn_trace_id(turn)
    return ""
