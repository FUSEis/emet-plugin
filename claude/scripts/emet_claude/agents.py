"""Subagent runs. Each run is sent as a trace of its own, built from the subagent's own file."""

from __future__ import annotations

import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Set, Tuple

from . import pending, report, spans, storage, timestamps, transcript
from .transcript import Entry

# How long a file must be unchanged before the sweep takes its last run for a finished one
SETTLE_S = 30
# How many levels of parent agents are followed to the turn that started them
MAX_PARENT_DEPTH = 4
# The run key is the run's first entry uuid; trace ids stay within pending.plain's 100 characters
KEY_LENGTH = 48
# Longest agent id sent: it is in the trace id and the root span id
AGENT_ID_MAX = 40
KIND = report.AGENT_KIND
# The tool that sends a message to a running or stopped subagent, which resumes it
SEND_TOOL = "SendMessage"
# Emet takes at most this many links in one batch, and refuses a batch with more
LINKS_MAX = 16
# The server's limits on the agent part of an envelope
RUN_ID_MAX = 64
DEPTH_MAX = 32
RUN_INDEX_MAX = 65535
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
    # Where the run stands among the runs of its agent: 0 for the first, one more for each resume
    index: int = 0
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


def nested(meta: Dict[str, Any]) -> bool:
    """Says whether another subagent launched this one: its meta names a parent agent or a depth over 1."""
    depth = meta.get("spawnDepth")
    return bool(agent_id(meta.get("parentAgentId"))) or (type(depth) is int and depth > 1)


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


def handed_back(entry: Entry) -> bool:
    """Says whether the entry calls the handback tool, through which a subagent in auto mode delivers its report."""
    return any(part.get("type") == "tool_use" and part.get("name") == transcript.HANDBACK_TOOL for part in transcript.content_parts(entry))


def split_runs(items: Items) -> List[Items]:
    """Splits a subagent's entries into runs. A run starts at a message that is no tool result, after an answer; a resume adds one.

    A call of the handback tool is the answer, as the text of a closing message is."""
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
            answered = named not in calling or handed_back(entry)
        elif (transcript.starts_turn(entry) or resumes(entry)) and (answered or not runs):
            runs.append([])
            answered = False
        if not runs:
            runs.append([])
        runs[-1].append(item)
    return runs


def ends_in_answer(items: Items) -> bool:
    """Says whether the run ends in an answer: a reply with text and no tool call, or the handback call and its result.

    A reply of thinking alone, or one a tool call is still to follow, is a subagent going on."""
    last = items[-1][1]
    handbacks = {
        str(part.get("id"))
        for _, entry in items
        if entry.get("type") == "assistant"
        for part in transcript.content_parts(entry)
        if part.get("type") == "tool_use" and part.get("name") == transcript.HANDBACK_TOOL
    }
    if last.get("type") == "user":
        results = [part for part in transcript.content_parts(last) if part.get("type") == "tool_result"]
        return bool(results) and all(str(part.get("tool_use_id")) in handbacks for part in results)
    if last.get("type") != "assistant":
        return False
    named = (last.get("message") or {}).get("id")
    reply = [entry for _, entry in items if entry.get("type") == "assistant" and (entry.get("message") or {}).get("id") == named]
    parts = [part for entry in reply for part in transcript.content_parts(entry)]
    if any(part.get("type") == "tool_use" and part.get("name") == transcript.HANDBACK_TOOL for part in parts):
        return True
    if any(part.get("type") == "tool_use" for part in parts) or any(
        (entry.get("message") or {}).get("stop_reason") == "tool_use" for entry in reply
    ):
        return False
    return any(part.get("type") == "text" and str(part.get("text") or "").strip() for part in parts)


def runs_of(path: Path, meta: Dict[str, Any], items: Items) -> List[Run]:
    parts = split_runs(items)
    runs = []
    for index, part in enumerate(parts):
        # A run a later one follows is over. The last one is over when it ends in an answer
        run = Run(agent_id_of(path), path, meta, part, index < len(parts) - 1 or ends_in_answer(part), index=index)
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


def handback_report(items: Items) -> str:
    """Returns the report the subagent delivered in its last handback call of the run, or ""."""
    for _, entry in reversed(items):
        for part in reversed(transcript.content_parts(entry) if entry.get("type") == "assistant" else []):
            report = part.get("input", {}).get("message") if isinstance(part.get("input"), dict) else None
            if (
                part.get("type") == "tool_use"
                and part.get("name") == transcript.HANDBACK_TOOL
                and isinstance(report, str)
                and report.strip()
            ):
                return report.strip()
    return ""


def finish(run: Run, message: str, before: Optional[Run] = None) -> bool:
    """Adds the answer the hook named when the file does not end in it yet: Claude Code writes the file after the hook runs.

    Returns True when the hook was left unused because it is the answer of the run before, which before is."""
    report = handback_report(run.items)
    # A stop with no message: the report the subagent handed back, or the last text it wrote itself, is its answer
    message = message or report or last_text(run.items)
    if not message:
        return False
    text = message.strip()
    answered = ends_in_answer(run.items) and text in (report, last_text(run.items))
    # The hook names the answer of the run before, whatever the last run has written since: it is not the last run's answer
    if before is not None and not answered and text in (handback_report(before.items), last_text(before.items)):
        return True
    # The file can end in an earlier answer while the hook names a newer one: the hook's wins
    if answered:
        return False
    last_offset, last = run.items[-1]
    entry: Entry = {
        "type": "assistant",
        "uuid": f"final-{run.agent_id}"[:64],
        "timestamp": last.get("timestamp"),
        "message": {"id": f"final-{run.agent_id}"[:64], "role": "assistant", "content": [{"type": "text", "text": message}]},
    }
    run.items.append((last_offset, entry))
    run.complete = True
    return False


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


# Who a run's entries belong to: the trace they were sent in, the agent that wrote them ("" for the session itself) and the entries
Source = Tuple[str, str, Items]


def tool_uses(items: Items) -> Iterator[Tuple[Entry, Dict[str, Any]]]:
    """Yields each tool call the model made in the entries, with the entry that holds it."""
    for _, entry in items:
        if entry.get("type") == "assistant":
            for part in transcript.content_parts(entry):
                if part.get("type") == "tool_use" and isinstance(part.get("id"), str):
                    yield entry, part


def agent_sources(session: Path, agent: str) -> List[Source]:
    """Returns the runs of one subagent of this session as sources, or [] when its file cannot be read or is not a launched agent's."""
    path = transcript.session_folder(session) / "subagents" / f"agent-{agent}.jsonl"
    meta = meta_of(path) if agent_id(agent) else None
    try:
        read = transcript.read_subagent(session, path) if meta is not None else None
    except OSError:
        read = None
    if meta is None or read is None or not read[0]:
        return []
    return [(run.trace_id, run.agent_id, run.items) for run in runs_of(path, meta, read[0])]


def thread_sources(turns: List[Items]) -> List[Source]:
    return [(transcript.turn_trace_id(turn), "", turn) for turn in turns]


def other_sources(session: Path, turns: List[Items], skip: str) -> List[Source]:
    """Returns every turn of the session and every run of its subagents but the one named: where a message to an agent can come from."""
    found = thread_sources(turns)
    for path in listed(session):
        if agent_id_of(path) != skip:
            found.extend(agent_sources(session, agent_id_of(path)))
    return found


def message_of(call: Dict[str, Any]) -> str:
    """Returns the text a SendMessage call sends, or ""."""
    arguments = call.get("input")
    if isinstance(arguments, dict):
        for name in ("message", "content"):
            if isinstance(arguments.get(name), str) and arguments[name].strip():
                return str(arguments[name].strip())
    return ""


def resumed_ids(items: Items) -> Dict[str, Set[str]]:
    """Maps a tool call id to the agent ids its result says it resumed, as Claude Code 2.1.305 writes it in toolUseResult."""
    found: Dict[str, Set[str]] = {}
    for _, entry in items:
        result = entry.get("toolUseResult")
        if entry.get("type") != "user" or not isinstance(result, dict):
            continue
        named = {value for value in (result.get("resumedAgentId"), result.get("revivedAgentId")) if isinstance(value, str)}
        parts = [part for part in transcript.content_parts(entry) if part.get("type") == "tool_result"]
        # With several results in the entry, it cannot be told which one the toolUseResult describes
        if len(parts) == 1 and isinstance(parts[0].get("tool_use_id"), str):
            found.setdefault(parts[0]["tool_use_id"], set()).update(named)
    return found


def sent_to(call: Dict[str, Any], resumed: Set[str], agent: str) -> bool:
    """Says whether a SendMessage call went to the agent: it names it, or its result says it resumed it."""
    arguments = call.get("input")
    named = [arguments.get(name) for name in ("to", "recipient")] if isinstance(arguments, dict) else []
    return call.get("name") == SEND_TOOL and (agent in named or agent in resumed)


def carries(prompt: str, text: str) -> bool:
    """Says whether the message is a whole line or more of the prompt, so a short message is not found inside other words.

    Blanks around it do not count, since the message is read without them.
    """
    return re.search(rf"(?m)^[ \t]*{re.escape(text)}[ \t]*$", prompt) is not None


def resumer(run: Run, sources: List[Source]) -> Optional[Tuple[str, str, str]]:
    """Returns (trace id, agent id, call id) of the SendMessage call that resumed the run, or None when it cannot be told for sure.

    The call must go to the run's agent and come strictly before the run.
    Its text must stand as whole lines in the message that started the run.
    The latest such call wins, and two calls at the same latest time give None.
    """
    prompt = transcript.text_of(run.items[0][1]) if run.items else ""
    best: Optional[Tuple[float, Tuple[str, str, str]]] = None
    tied = False
    for trace_id, owner, items in sources:
        resumed = resumed_ids(items)
        for entry, call in tool_uses(items):
            at = timestamps.parse(entry.get("timestamp"))
            text = message_of(call)
            if at is None or not text or not carries(prompt, text) or at.timestamp() >= run.started:
                continue
            if not sent_to(call, resumed.get(call["id"], set()), run.agent_id):
                continue
            if best is None or at.timestamp() > best[0]:
                best, tied = (at.timestamp(), (trace_id, owner, call["id"])), False
            elif at.timestamp() == best[0] and call["id"] != best[1][2]:
                tied = True
    return best[1] if best and not tied else None


def launcher(session: Path, meta: Dict[str, Any], turns: List[Items]) -> Tuple[str, str]:
    """Returns (trace id, agent id) of what made the Agent call that launched the subagent: a turn, or the run of the agent that nested it.

    The trace id is "" when the call cannot be found. The agent id is "" for a turn.
    """
    call = meta.get("toolUseId")
    outer = agent_id(meta.get("parentAgentId"))
    sources = agent_sources(session, outer) if outer else thread_sources(turns)
    for trace_id, owner, items in sources:
        if any(use["id"] == call for _, use in tool_uses(items)):
            return trace_id, owner
    return "", outer


def link(kind: str, trace_id: str, agent: str, call_id: str) -> Dict[str, Any]:
    """Returns one link of an envelope, with only the parts that are known. The span is the call's tool span in the trace it is found in."""
    found: Dict[str, Any] = {"kind": kind}
    named = {"trace_id": pending.plain(trace_id), "agent_id": agent_id(agent), "tool_call_id": call_id[:255] if call_id else ""}
    found.update({name: value for name, value in named.items() if value})
    if found.get("trace_id") and found.get("tool_call_id") and kind != "delivers":
        found["span_id"] = spans.span_id("tool", call_id)
    return found


def never_sent(session: Path, owner: str, trace_id: str, cutoff: float) -> bool:
    """Says whether the run of a subagent that holds the call was started at or before the cutoff, so no trace of it was sent."""
    if not owner or not cutoff:
        return False
    path = transcript.session_folder(session) / "subagents" / f"agent-{owner}.jsonl"
    meta = meta_of(path) if agent_id(owner) else None
    try:
        read = transcript.read_subagent(session, path) if meta is not None else None
    except OSError:
        read = None
    if meta is None or read is None or not read[0]:
        return False
    return any(run.trace_id == trace_id and run.started <= cutoff for run in runs_of(path, meta, read[0]))


def run_links(session: Path, run: Run, turns: List[Items], cutoff: float = 0.0) -> List[Dict[str, Any]]:
    """Returns the one link that makes a run's parent: resumed_by the SendMessage call that resumed it, else launched_by the Agent call.

    An envelope holds one such link. A resumed run whose resuming call cannot be told for sure keeps the launch of the first run.
    A parent that is a run started at or before the cutoff was never sent, so the link names the agent and the call but no trace.
    """
    if run.index > 0:
        found = resumer(run, other_sources(session, turns, run.agent_id))
        if found:
            trace_id = "" if never_sent(session, found[1], found[0], cutoff) else found[0]
            return [link("resumed_by", trace_id, found[1], found[2])]
    call = run.meta.get("toolUseId")
    if not isinstance(call, str) or not call:
        return []
    trace_id, outer = launcher(session, run.meta, turns)
    if never_sent(session, outer, trace_id, cutoff):
        trace_id = ""
    return [link("launched_by", trace_id, outer, call)]


def deliveries(
    session: Path, notices: List[Tuple[str, str]], at: float, load_turns: Callable[[], List[Items]], cutoff: float = 0.0
) -> List[Dict[str, Any]]:
    """Returns one delivers link for each finished subagent run a notice entry relays, with the trace id the run is sent under.

    A run is named only when the notice's tool call is the one that started it (the Agent call for the first run, the
    SendMessage call that resumed it for the others), the run ended strictly before the notice, and it started after the cutoff
    below which runs are not sent. Anything else is left out.
    load_turns reads the session's turns, and is called only when a resumed run has to be found.
    """
    found: List[Dict[str, Any]] = []
    for task, call in notices:
        if len(found) == LINKS_MAX:
            break
        path = transcript.session_folder(session) / "subagents" / f"agent-{task}.jsonl"
        meta = meta_of(path) if agent_id(task) else None
        try:
            read = transcript.read_subagent(session, path) if meta is not None else None
        except OSError:
            read = None
        if meta is None or read is None or not read[0]:
            continue
        runs = [run for run in runs_of(path, meta, read[0]) if run.complete and run.ended < at and run.started > cutoff]
        match = [run for run in runs if run.index == 0 and meta.get("toolUseId") == call]
        if not match:
            sources = other_sources(session, load_turns(), task) if any(run.index > 0 for run in runs) else []
            # The run's own resuming call, found among all calls: a notice naming an earlier call that was not the one does not match
            match = [run for run in runs if run.index > 0 and (resumer(run, sources) or ("", "", ""))[2] == call][-1:]
        if match:
            item = link("delivers", match[-1].trace_id, task, "")
            if item not in found:
                found.append(item)
    return found
