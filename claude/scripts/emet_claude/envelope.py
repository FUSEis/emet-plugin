"""Builds the Emet envelopes for a turn, split into batches that fit Emet's limits."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import VERSION, agents, content, pending, spans, timestamps, transcript
from .config import Config
from .spans import Builder, Built

SEMCONV_VERSION = "emet-genai-1"
# Emet accepts up to 1000 spans and 32 MiB per request; stay well inside both
MAX_SPANS_PER_BATCH = 500
MAX_BATCH_BYTES = 24 * 1024 * 1024
# A single tool result is clipped only when it alone would not fit a batch
MAX_RESULT_CHARS = 16 * 1024 * 1024
TITLE_MAX = 255
# The resource attribute naming the repository, which /emet:status also shows
REPOSITORY_ATTRIBUTE = "vcs.repository.name"
# The root span attribute naming the hook of this plugin that started a turn no person started
STARTED_BY_ATTRIBUTE = "emet.plugin.turn_started_by"
REPORT_WAKE = "report_wake"
# Sent in place of the prompt of such a turn, which is Emet's own report text in Claude Code's wrapper
# What an envelope holds for the plugin's own files. Taken off before the envelope is sent
LOCAL = "plugin_local"
WAKE_PROMPT = "[Emet's report of an earlier answer, handed to Claude by the Emet plugin. No person wrote this prompt.]"


def size_of(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False).encode("utf-8"))


def clip_span(span: Dict[str, Any]) -> Dict[str, Any]:
    """Clips an oversized tool result and marks the span truncated, as Emet requires."""
    result = span.get("payload", {}).get("result")
    text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
    if len(text) <= MAX_RESULT_CHARS:
        return span
    span = dict(span, payload=dict(span["payload"], result=content.clip(text, MAX_RESULT_CHARS)), is_truncated=True)
    return span


def batches(spans: List[Dict[str, Any]]) -> List[List[Dict[str, Any]]]:
    """Groups spans in order into batches under the span and byte limits."""
    groups: List[List[Dict[str, Any]]] = []
    current: List[Dict[str, Any]] = []
    current_bytes = 0
    for span in spans:
        span = clip_span(span) if span.get("kind") == "tool" else span
        span_bytes = size_of(span)
        if current and (len(current) >= MAX_SPANS_PER_BATCH or current_bytes + span_bytes > MAX_BATCH_BYTES):
            groups.append(current)
            current, current_bytes = [], 0
        current.append(span)
        current_bytes += span_bytes
    if current:
        groups.append(current)
    return groups


def resource(config: Config, first: transcript.Entry, cwd: str) -> Dict[str, Any]:
    return {
        "service.name": "claude-code",
        "service.version": str(first.get("version") or ""),
        "emet.plugin.name": "emet-claude-code",
        "emet.plugin.version": VERSION,
        "emet.capture_mode": config.capture_mode,
        REPOSITORY_ATTRIBUTE: Path(cwd or first.get("cwd") or "").name,
        "vcs.ref.head.name": str(first.get("gitBranch") or ""),
    }


def started_by(envelope: Dict[str, Any]) -> str:
    """Returns what of this plugin started the envelope's turn, or "" for any other turn.

    A wake is read from the root span, which Emet is sent. A command of the plugin is read from what is kept for the plugin's files.
    """
    spans = envelope.get("spans")
    for span in spans if isinstance(spans, list) else []:
        attributes = span.get("attributes") if isinstance(span, dict) and span.get("kind") == "turn" else None
        if isinstance(attributes, dict) and attributes.get(STARTED_BY_ATTRIBUTE) == REPORT_WAKE:
            return REPORT_WAKE
    local = envelope.get(LOCAL)
    if isinstance(local, dict) and local.get(pending.STARTED_BY) == pending.OWN_COMMAND:
        return pending.OWN_COMMAND
    return ""


def turn_identity(envelope: Dict[str, Any]) -> Tuple[str, str, str]:
    """Returns Claude Code's id of the envelope's turn, the time the turn ended and "scheduled" for a turn started on a schedule.

    Each is "" when the envelope names none. Read back from a queued file, so all are checked again: a plain name,
    a time written the one way, and the one word.
    """
    local = envelope.get(LOCAL)
    named = local if isinstance(local, dict) else {}
    ended = timestamps.parse(named.get("ended"))
    origin = pending.SCHEDULED if named.get(pending.TURN_ORIGIN) == pending.SCHEDULED else ""
    return pending.plain(named.get("prompt_id")), timestamps.text(ended) if ended else "", origin


def agent_of(envelope: Dict[str, Any]) -> str:
    """Returns the id of the subagent an envelope was built for, or "" for a turn. Read back from a queued file, so checked again."""
    local = envelope.get(LOCAL)
    return pending.plain(local.get(pending.AGENT)) if isinstance(local, dict) else ""


def agent_type_of(envelope: Dict[str, Any]) -> str:
    """Returns the type of the subagent an envelope was built for, or "". Read back from a queued file, so checked again."""
    local = envelope.get(LOCAL)
    return agents.kind(local.get(pending.AGENT_TYPE)) if isinstance(local, dict) else ""


def nested_of(envelope: Dict[str, Any]) -> bool:
    """Says whether an envelope was built for a subagent another subagent launched. Read back from a queued file, so checked again."""
    local = envelope.get(LOCAL)
    return isinstance(local, dict) and local.get(pending.NESTED) is True


def sendable(envelope: Dict[str, Any]) -> Dict[str, Any]:
    """Returns the envelope as Emet is sent it, without what the plugin keeps for its own files."""
    return {key: value for key, value in envelope.items() if key != LOCAL}


def wrap(
    config: Config,
    session_id: str,
    trace_id: str,
    spans: List[Dict[str, Any]],
    resource_attrs: Dict[str, Any],
    title: str = "",
    local: Optional[Dict[str, Any]] = None,
    graph: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """Returns the envelopes for one trace. Only the last carries end, so Emet seals the trace once.

    graph holds the trace's class and links (trace_role, initiator, agent, links), sent the same on every envelope.
    local goes on every envelope: the batch that ends the turn may be delivered alone, from the queue, by another session.
    """
    groups = batches(content.clean(spans)) or [[]]
    envelopes = []
    for index, group in enumerate(groups):
        envelope: Dict[str, Any] = content.clean(
            {
                "tenant_ref": config.tenant_ref,
                "conversation_id": session_id,
                "trace_id": trace_id,
                "session_ref": session_id,
                "enduser_ref": config.enduser_ref,
                "ingestion_mode": "sdk",
                "semconv_version": SEMCONV_VERSION,
                "resource": resource_attrs,
                "end": index == len(groups) - 1,
            }
        )
        if graph:
            envelope.update(content.clean(graph))
        if title and index == 0:
            envelope["conversation_title"] = content.clean_text(title)
        # Spans were cleaned once, before batching
        envelope["spans"] = group
        if local:
            envelope[LOCAL] = dict(local)
        envelopes.append(envelope)
    return envelopes


def for_turn(
    config: Config,
    builder: Builder,
    session_id: str,
    turn: List[Tuple[int, transcript.Entry]],
    cwd: str,
    handed: Sequence[float] = (),
    agents_from: float = 0.0,
) -> Tuple[str, List[Dict[str, Any]]]:
    """Returns the trace id and the envelopes of one turn.

    handed holds the times the poller handed a report to Claude in this session, which a turn a wake started must follow.
    agents_from is the time before which no subagent run is sent, so no link names one.
    Raises timestamps.Unreadable for a turn with no time that can be read."""
    first = turn[0][1]
    times = timestamps.of(entry for _, entry in turn)
    if not times:
        raise timestamps.Unreadable("no readable time")
    trace_id = transcript.turn_trace_id(turn)
    capture = builder.capture
    text = transcript.prompt_text(first)
    woken = transcript.started_by_wake(first, handed)
    built = Built()
    # The report text is not sent back to Emet as a person's message; marked as left out, like an image
    opening = builder.message("user", WAKE_PROMPT, True) if woken else builder.message("user", text, transcript.has_binary(first))
    builder.thread(turn[1:], "turn", opening, built, main=True, since=timestamps.parse(first.get("timestamp")) or times[0])
    root: Dict[str, Any] = {
        "span_id": "turn",
        "name": "claude_code.turn",
        "kind": "turn",
        "started_at": timestamps.text(min(times)),
        "ended_at": timestamps.text(max(times)),
        "attributes": {
            "claude_code.prompt_source": str(first.get("promptSource") or ("compaction" if first.get("isCompactSummary") else ""))
        },
    }
    if opening[2]:
        root["attributes"]["emet.redactions"] = opening[2]
    if woken:
        root["attributes"][STARTED_BY_ATTRIBUTE] = REPORT_WAKE
    title = ""
    if transcript.by_person(first) and not woken and capture.keeps_content:
        title = capture.text(text)[0].strip().splitlines()[0][:TITLE_MAX] if text.strip() else ""
    started = transcript.initiator(first, woken)
    graph: Dict[str, Any] = {"trace_role": "turn", **({"initiator": started} if started else {})}
    deliveries = notice_links(builder, first, woken, agents_from)
    if deliveries:
        graph["links"] = deliveries
    # The turn's own identity for the poller, which cannot tell it from the order turns are delivered in
    local = {"ended": root["ended_at"]}
    if pending.plain(first.get("promptId")):
        local["prompt_id"] = first["promptId"]
    # Kept on this machine only: the turn is sent as any other, and its report wakes no one
    if transcript.on_schedule(first):
        local[pending.TURN_ORIGIN] = pending.SCHEDULED
    # Kept on this machine only: the turn is sent as any other, and its report is never read
    if not woken and transcript.own_command(first):
        local[pending.STARTED_BY] = pending.OWN_COMMAND
    return trace_id, wrap(config, session_id, trace_id, [root, *built.spans], resource(config, first, cwd), title, local, graph)


def notice_links(builder: Builder, first: transcript.Entry, woken: bool, cutoff: float = 0.0) -> List[Dict[str, Any]]:
    """Returns a delivers link for each subagent run a task notice relays. None when nothing can be told for sure, and never raises."""
    notices = [] if woken or not builder.capture.keeps_content else transcript.notified(first)
    at = timestamps.parse(first.get("timestamp"))
    if not notices or at is None:
        return []
    path = builder.transcript_path

    def load_turns() -> List[List[Tuple[int, transcript.Entry]]]:
        return transcript.split_turns(transcript.read_entries(path, 0)[0])[1]

    try:
        return agents.deliveries(path, notices, at.timestamp(), load_turns, cutoff)
    except Exception:  # noqa: BLE001 - the transcript format is not a contract; the turn is still sent
        return []


def for_tail(
    config: Config,
    builder: Builder,
    session_id: str,
    trace_id: str,
    items: List[Tuple[int, transcript.Entry]],
    parent_span_id: str,
    cwd: str,
) -> Tuple[List[Dict[str, Any]], Built]:
    """Returns late envelopes for entries that belong to a trace already sent: the rest of a turn or of a subagent."""
    built = Built()
    builder.thread(items, parent_span_id, None, built, main=False)
    if not built.spans:
        return [], built
    return wrap(config, session_id, trace_id, built.spans, resource(config, items[0][1], cwd)), built


def for_agent(
    config: Config,
    builder: Builder,
    session_id: str,
    run: agents.Run,
    cwd: str,
    parent_trace_id: str,
    links: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Returns the envelopes of one run of a subagent, built from the subagent's own file.

    The run's answer is the final output. Subagents it launched are traces of their own, not spans of this one.
    Raises timestamps.Unreadable for a run with no time that can be read."""
    first = run.items[0][1]
    times = timestamps.of(entry for _, entry in run.items)
    if not times:
        raise timestamps.Unreadable("no readable time")
    items = run.items
    opening = None
    if first.get("type") == "user":
        opening = builder.message("user", transcript.text_of(first), transcript.has_binary(first))
        items = items[1:]
    root_id = f"agent.{run.agent_id}"[: spans.SPAN_ID_MAX]
    built = Built()
    builder.thread(
        items, root_id, opening, built, main=True, since=timestamps.parse(first.get("timestamp")) or times[0], handback=True, nest=False
    )
    kind = agents.kind(run.meta.get("agentType"))
    attributes: Dict[str, Any] = {"claude_code.agent_id": run.agent_id, "gen_ai.agent.id": run.agent_id}
    if pending.plain(run.meta.get("toolUseId")):
        attributes["claude_code.parent_tool_call_id"] = run.meta["toolUseId"]
    if kind:
        attributes["gen_ai.agent.name"] = kind
    depth = run.meta.get("spawnDepth")
    if type(depth) is int:
        attributes["claude_code.spawn_depth"] = depth
    if parent_trace_id:
        attributes["claude_code.parent_trace_id"] = parent_trace_id
    if agents.agent_id(run.meta.get("parentAgentId")):
        attributes["claude_code.parent_agent_id"] = run.meta["parentAgentId"]
    if opening and opening[2]:
        attributes["emet.redactions"] = opening[2]
    root: Dict[str, Any] = {
        "span_id": root_id,
        "name": f"invoke_agent {kind or 'subagent'}",
        "kind": "agent",
        "started_at": timestamps.text(min(times)),
        "ended_at": timestamps.text(max(times)),
        "attributes": attributes,
    }
    agent: Dict[str, Any] = {"id": run.agent_id, "run_id": run.key[: agents.RUN_ID_MAX]}
    if kind:
        agent["name"] = kind
    if run.index <= agents.RUN_INDEX_MAX:
        agent["run_index"] = run.index
    if type(depth) is int and 0 <= depth <= agents.DEPTH_MAX:
        agent["depth"] = depth
    if agents.agent_id(run.meta.get("parentAgentId")):
        agent["parent_agent_id"] = run.meta["parentAgentId"]
    graph: Dict[str, Any] = {"trace_role": "agent_run", "initiator": "agent", "agent": agent}
    if links:
        graph["links"] = links
    # Same conversation as the session, and no title: the person's own prompts name it
    envelopes = wrap(
        config,
        session_id,
        run.trace_id,
        [root, *built.spans],
        resource(config, first, cwd),
        "",
        {
            pending.AGENT: run.agent_id,
            **({pending.AGENT_TYPE: kind} if kind else {}),
            **({pending.NESTED: True} if agents.nested(run.meta) else {}),
        },
        graph,
    )
    return envelopes
