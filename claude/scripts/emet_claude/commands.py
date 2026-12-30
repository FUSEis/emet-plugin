"""Hook entry points. A hook returns at once and hands the work to a detached worker, so a session never waits on Emet."""

from __future__ import annotations

import contextlib
import os
import subprocess
import sys
import time
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any, Callable, Collection, Dict, List, Mapping, Optional, Sequence, Tuple, TypeVar
from urllib.parse import urlencode

from . import VERSION, agents, checks, envelope, pause, pending, storage, transcript, transport
from .config import FROM_CLAUDE_ACCOUNT, Config, load
from .spans import Builder, Capture

# Claude Code writes the transcript asynchronously; give it a moment to flush the turn that just ended
FLUSH_WAIT_S = 1.0
# Subagents remembered per session as sent, newest kept, and the runs remembered of each
MAX_TRACKED_AGENTS = 200
MAX_TRACKED_RUNS = 20
# Runs of earlier subagents the sweep sends in one run of a hook
MAX_SWEPT_RUNS = 50
# Ids of the turns last sent, kept per session, newest last
MAX_SENT_TURNS = 100
HOOK_MODES = ("session-start", "stop", "subagent-stop", "session-end")
# The mode of the background Stop hook that reads reports. It starts no worker
WATCH_MODE = "watch"
# The hook on the user's prompt. It sends nothing and starts no worker
PROMPT_MODE = "prompt"
# Hooks that fire only once the current turn is over
TURN_END_MODES = ("stop", "session-end")
# Deliveries listed by /emet:status
RECENT_DELIVERIES = 5
# SessionStart sources where the key cannot have changed since the last check
SAME_KEY_SOURCES = ("clear", "compact")
# The format of state/<session>.json. A file that names no version is read as 1, which kept a follower for each subagent
STATE_VERSION = 2
Made = TypeVar("Made")


def entry_script() -> str:
    return str(Path(__file__).resolve().parent.parent / "emet_hook.py")


def spawn_worker(mode: str, raw: bytes) -> None:
    options: Dict[str, Any] = {}
    if os.name == "nt":
        # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
        options["creationflags"] = 0x00000008 | 0x00000200
    else:
        options["start_new_session"] = True
    worker = subprocess.Popen(
        [sys.executable, entry_script(), "worker", mode],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        **options,
    )
    if worker.stdin is not None:
        worker.stdin.write(raw)
        worker.stdin.close()


def signed_in_email(environ: Mapping[str, str], root: Optional[Path] = None) -> Tuple[str, str]:
    """Returns (email, "") for the signed-in Claude account, or ("", why there is none).

    Reads Claude Code's account file instead of running claude, since settings env can override CLAUDE_CODE_EXECPATH.
    """
    path = Path(environ.get("CLAUDE_CONFIG_DIR") or Path.home()) / ".claude.json"
    try:
        account = storage.loads(path.read_text(encoding="utf-8")).get("oauthAccount")
    except FileNotFoundError:
        return "", "no Claude account file"
    # AttributeError: the file holds a JSON list or string, which has no .get
    except (OSError, ValueError, AttributeError) as error:
        if root is not None:
            storage.log(root, f"sign-in email unreadable {type(error).__name__}")
        return "", "Claude account file unreadable"
    email = account.get("emailAddress") if isinstance(account, dict) else None
    if isinstance(email, str) and "@" in email:
        return email.strip(), ""
    return "", "no signed-in Claude account"


def load_with_sign_in(environ: Mapping[str, str]) -> Config:
    """Returns the options, with the signed-in email as the person when none is set."""
    config = load(environ)
    if config.problem or config.enduser_ref:
        return config
    email, note = signed_in_email(environ, storage.data_dir(environ))
    if not email:
        return replace(config, enduser_note=note)
    return replace(config, enduser_ref=email, enduser_source=FROM_CLAUDE_ACCOUNT)


def report_url(config: Config, session_id: str, conversation_uuid: str) -> str:
    """Links the conversation in Emet. The search narrows the list to it, so Emet never selects another one instead."""
    if not conversation_uuid:
        return ""
    return f"{config.endpoint}/conversations?{urlencode({'q': session_id, 'selected': conversation_uuid})}"


def remember(recent: List[Dict[str, Any]], delivery: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Puts a session's newest delivery first, keeping its earlier link when Emet's reply had none."""
    session_id = delivery["session_id"]
    earlier = next((item for item in recent if item.get("session_id") == session_id), None)
    if earlier and not delivery["report_url"]:
        delivery = dict(delivery, report_url=earlier.get("report_url") or "")
    others = [item for item in recent if item.get("session_id") != session_id]
    return [delivery, *others][:RECENT_DELIVERIES]


def last_error(sender: transport.Sender) -> Dict[str, Any]:
    """Returns the status fields for this run's latest failure, or none when nothing failed."""
    if not sender.failures:
        return {}
    return {"last_error": {"at": storage.now(), "detail": transport.describe(sender.failures[-1])}}


def status_path(root: Path) -> Path:
    return root / "status.json"


def update_status(
    root: Path, config: Config, accepted: Sequence[transport.Accepted] = (), skipped: Sequence[str] = (), **fields: Any
) -> None:
    """Records what the setup and status skills report. Never holds the key or any session content.

    Only this run's deliveries change the links, so a run that sent nothing never hides a newer one.
    """
    # Workers for different sessions share this file
    with storage.locked(root / "status.lock"):
        status = storage.read_json(status_path(root), {})
        if not isinstance(status, dict):
            status = {}
        status.update(
            plugin_version=VERSION,
            endpoint=config.endpoint,
            tenant_ref=config.tenant_ref,
            capture_mode=config.capture_mode,
            enduser_ref=config.enduser_ref,
            enduser_source=config.enduser_source,
            enduser_note=config.enduser_note,
            key_hint=config.key_hint,
            problem=config.problem,
            queued=len(transport.queued(root)),
            paused_until=pause.until(root),
            reads_paused_until=pause.until(root, pause.READS),
            updated_at=storage.now(),
        )
        status.update(fields)
        saved = status.get("recent")
        recent = [item for item in saved if isinstance(item, dict)] if isinstance(saved, list) else []
        for item in accepted:
            delivery = {
                "session_id": item.session_id,
                "repository": item.repository,
                "at": storage.now(),
                "status": item.outcome.status,
                "report_url": report_url(config, item.session_id, item.outcome.conversation_uuid),
            }
            recent = remember(recent, delivery)
            status["last_delivery"] = recent[0]
        status["recent"] = recent
        if skipped:
            earlier = status.get("skipped_turns")
            status["skipped_turns"] = (earlier if isinstance(earlier, int) else 0) + len(skipped)
            status["last_skipped"] = {"at": storage.now(), "reason": skipped[-1]}
        storage.write_json(status_path(root), status)


def check_key(root: Path, config: Config) -> None:
    """Asks Emet whether the key is accepted, with one read that sends no trace. Not asked during a pause."""
    if config.problem:
        return
    if pause.until(root):
        storage.log(root, "key check skipped, paused")
        return
    result = transport.check_key(config)
    storage.log(root, f"key check -> {result}")
    update_status(root, config, key_check=result, key_checked_at=storage.now())


def forget(state: Dict[str, Any], refused: Collection[str]) -> None:
    """Stops following the traces Emet refused, so nothing is added later to a trace that does not exist."""
    if str(state.get("last_trace") or "") in refused:
        state["last_trace"] = ""


def migrate(state: Dict[str, Any]) -> None:
    """Reads a state file of the first version as this one. Its subagent followers are dropped, and the subagents finished by now
    are not sent again: they were sent with their turn."""
    if state.get(storage.VERSION_KEY, 1) != 1:
        return
    state.pop("agents", None)
    if "offset" in state:
        state.setdefault("agents_from", pause.clock())


def note_agent(
    state: Dict[str, Any],
    agent_id: str,
    keys: Sequence[str],
    ended: float,
    size: Optional[int],
    spans: Sequence[Tuple[int, int]] = (),
) -> None:
    """Records the runs of a subagent as handled, the stretches of its file they came from, and its size when nothing is still going on.

    Oldest subagents are forgotten first. A run that ended before a forgotten one is never swept again."""
    known = agent_runs(state)
    saved = known.pop(agent_id, None)
    earlier = saved if isinstance(saved, dict) else {}
    if not keys and not earlier:
        return
    runs = remembered(earlier)
    known[agent_id] = {"runs": [*runs, *keys][-MAX_TRACKED_RUNS:], "ended": max(ended, number(earlier.get("ended")))}
    if size is not None:
        known[agent_id]["size"] = size
    stretches = [*sent_stretches(earlier), *spans][-MAX_TRACKED_RUNS:]
    if stretches:
        known[agent_id]["sent"] = [list(stretch) for stretch in stretches]
    while len(known) > MAX_TRACKED_AGENTS:
        dropped = known.pop(next(iter(known)))
        # Apart from agents_from: what was sent is not what was never sent
        state["agents_forgotten"] = max(
            number(state.get("agents_forgotten")), number(dropped.get("ended") if isinstance(dropped, dict) else 0)
        )


def agent_runs(state: Dict[str, Any]) -> Dict[str, Any]:
    """Returns the remembered subagents. A value of another shape is dropped, as the state file is no proof of its shape."""
    known = state.get("agent_runs")
    if not isinstance(known, dict):
        known = {}
        state["agent_runs"] = known
    return known


def sent_stretches(record: Mapping[str, Any]) -> List[Tuple[int, int]]:
    """Returns the first and last offset in a subagent's file of each run sent as a trace of its own."""
    found: List[Tuple[int, int]] = []
    saved = record.get("sent")
    for item in saved if isinstance(saved, list) else []:
        if isinstance(item, list) and len(item) == 2 and all(type(value) is int for value in item):
            found.append((item[0], item[1]))
    return found


def sent_in_agents(state: Mapping[str, Any]) -> Dict[str, List[Tuple[int, int]]]:
    """Returns, for each subagent, the stretches of its file that were sent as traces of their own."""
    known = state.get("agent_runs")
    return {
        str(name): sent_stretches(record) for name, record in (known.items() if isinstance(known, dict) else []) if isinstance(record, dict)
    }


def remembered(record: Mapping[str, Any]) -> List[str]:
    """Returns the run keys recorded for one subagent."""
    saved = record.get("runs")
    return [item for item in saved if isinstance(item, str)] if isinstance(saved, list) else []


def number(value: Any) -> float:
    """Returns a number from the state file, which is no proof of its shape, or 0."""
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0.0


def agent_files(root: Path, session: Path, hook_input: Mapping[str, Any], agent_hook: bool) -> List[Tuple[Path, Optional[str]]]:
    """Returns the subagent files to look at and, for the one a SubagentStop named, its last message. That one is first.

    The path the hook names is never trusted: it is used only when it is a file of the session's own subagents folder."""
    named: Optional[Path] = None
    message: Optional[str] = None
    claimed = hook_input.get("agent_transcript_path") if agent_hook else None
    if agent_hook and isinstance(claimed, str) and claimed:
        agent_id = agents.agent_id(hook_input.get("agent_id"))
        candidate = Path(claimed)
        if agent_id and candidate.name == f"agent-{agent_id}.jsonl" and transcript.own_subagent_file(session, candidate):
            named = candidate
            last = hook_input.get("last_assistant_message")
            message = last if isinstance(last, str) else ""
        else:
            storage.log(root, "subagent skipped, its file is outside the session's folder or is a link")
    others = [path for path in agents.listed(session) if named is None or path.name != named.name]
    return [*([(named, message)] if named else []), *[(path, None) for path in others]]


def send_agents(
    root: Path,
    config: Config,
    builder: Builder,
    sender: transport.Sender,
    state: Dict[str, Any],
    session: Path,
    session_id: str,
    cwd: str,
    files: Sequence[Tuple[Path, Optional[str]]],
    drain: bool = False,
) -> None:
    """Sends each run of a subagent that has finished and was not sent, as a trace of its own.

    A file is read by its own name only after the checks of the session's own folder. Runs the hook named are sent at once;
    any other run waits until its file has been still for a while, so a subagent that is going on is not taken for a finished one.
    """
    if state.get("agent_runs") is not None and not isinstance(state.get("agent_runs"), dict):
        storage.log(root, "subagent record reset, it was not a mapping")
    known = agent_runs(state)
    turns: List[List[Tuple[int, transcript.Entry]]] = []
    loaded = False
    swept = 0
    for file, message in files:
        meta = agents.meta_of(file)
        agent_id = agents.agent_id_of(file)
        found = known.get(agent_id)
        record: Dict[str, Any] = found if isinstance(found, dict) else {}
        hook = message is not None
        # Not a subagent a tool call launched: one Claude Code runs for itself
        if meta is None or (swept >= MAX_SWEPT_RUNS and not hook and not drain):
            continue
        # Read again at each file: remembering a subagent can move it
        cutoff = max(number(state.get("agents_from")), number(state.get("agents_forgotten")))
        # Only what was never sent has no trace to link to; a forgotten subagent was sent
        unsent_from = number(state.get("agents_from"))
        try:
            info = file.stat()
        except OSError:
            continue
        size = info.st_size
        quiet = pause.clock() - info.st_mtime >= agents.SETTLE_S
        # Nothing in a file untouched since the cutoff ended after it. A file still being written is read when it is quiet,
        # or by the hook that names it; at the end of the session it is read anyway
        if not hook and (record.get("size") == size or info.st_mtime <= cutoff or (not quiet and not drain)):
            continue
        try:
            read = transcript.read_subagent(session, file)
        # A subagent file that cannot be read costs that subagent, not the session
        except OSError:
            read = None
        if read is None:
            storage.log(root, f"subagent skipped, its file cannot be read or is a link, {agent_id}")
            continue
        items, end = read
        if not items:
            continue
        stale = False
        try:
            runs = agents.runs_of(file, meta, items)
            if hook:
                stale = agents.finish(runs[-1], message or "", runs[-2] if len(runs) > 1 else None)
        except Exception as error:  # noqa: BLE001 - the transcript format is not a contract
            storage.log(root, f"subagent skipped {type(error).__name__}, {agent_id}")
            continue
        keys: List[str] = []
        ended = 0.0
        stretches: List[Tuple[int, int]] = []
        going = False
        failed = False
        done = number(record.get("ended"))
        had = remembered(record)
        for run in runs:
            # A run older than the newest one sent is sent already, even when its key was trimmed.
            # One that started before the cutoff may hold what a metadata mode kept out
            if run.key in had or (done and run.ended < done) or (cutoff and run.started <= cutoff):
                continue
            last = run is runs[-1]
            if not run.complete and hook and last and not stale:
                storage.log(root, f"subagent stopped with no answer, nothing sent, {agent_id}")
            # Where Claude Code writes the field, a run is over only once it says so
            unfinished = "finished" in meta and meta["finished"] is not True
            if not run.complete or (last and not hook and (not quiet or unfinished)):
                going = True
                continue
            if not loaded:
                loaded = True
                with contextlib.suppress(OSError):
                    turns = transcript.split_turns(transcript.read_entries(session, 0)[0])[1]
            try:
                parent = agents.parent_trace_id(session, meta, turns)
                envelopes = envelope.for_agent(config, builder, session_id, run, cwd, parent, links_of(session, run, turns, unsent_from))
            except Exception as error:  # noqa: BLE001 - the transcript format is not a contract
                storage.log(root, f"subagent skipped {type(error).__name__}, {agent_id}")
            else:
                try:
                    sender.send(envelopes)
                except Exception as error:  # noqa: BLE001 - a run lost to a failed send is tried again by a later run
                    storage.log(root, f"subagent send failed {type(error).__name__}, {agent_id}")
                    failed = True
                    break
            keys.append(run.key)
            ended = max(ended, run.ended)
            stretches.append((run.items[0][0], max(offset for offset, _ in run.items)))
            swept += 1
        note_agent(state, agent_id, keys, ended, None if going or failed else end, stretches)


def links_of(session: Path, run: agents.Run, turns: List[List[Tuple[int, transcript.Entry]]], cutoff: float = 0.0) -> List[Dict[str, Any]]:
    """Returns the link that makes a run's parent. A run whose parent cannot be found is still sent, with no link."""
    try:
        return agents.run_links(session, run, turns, cutoff)
    except Exception:  # noqa: BLE001 - the transcript format is not a contract
        return []


def sent_turns(state: Mapping[str, Any]) -> List[str]:
    """Returns Claude Code's ids of the turns this session's workers sent last, oldest first. The state file is not proof of its shape."""
    saved = state.get("sent_turns")
    return [item for item in saved if pending.plain(item)] if isinstance(saved, list) else []


def started_later(turns: Sequence[Sequence[Tuple[int, transcript.Entry]]], ended_turn: Any, sent: Collection[str]) -> Optional[int]:
    """Returns the index of the first turn started after the one a Stop ended, or None when none is or the Stop's turn is not known.

    The Stop's turn is known by its id: among the turns given, or in sent when another worker sent it already.
    """
    ids = [pending.plain(turn[0][1].get("promptId")) for turn in turns]
    ended = pending.plain(ended_turn)
    if not ended or not (ended in ids or ended in sent):
        return None
    after = ids.index(ended) + 1 if ended in ids else 0
    # A start that names no id of its own is not known to be another turn
    return next((index for index in range(after, len(ids)) if ids[index] not in ("", ended)), None)


def process(
    hook_input: Mapping[str, Any],
    environ: Mapping[str, str] = os.environ,
    wait: float = FLUSH_WAIT_S,
    turn_ended: bool = True,
    ended_turn: Any = None,
    agent_hook: bool = False,
    drain: bool = False,
) -> None:
    """Sends every finished turn and every finished subagent run since the last run of this session.

    turn_ended says the hook fired because the current turn ended (Stop, SessionEnd). Otherwise
    (SubagentStop, SessionStart) the last turn may still be running and is left for a later run.
    ended_turn is Claude Code's id of the turn a Stop ended. A turn started after that one is left for its own Stop.
    agent_hook says the hook is a SubagentStop, which names the subagent that finished.
    drain says no later hook follows (SessionEnd): every finished subagent run is sent, not at most MAX_SWEPT_RUNS.
    """
    config = load_with_sign_in(environ)
    root = storage.data_dir(environ)
    session_id = str(hook_input.get("session_id") or "")
    path = Path(str(hook_input.get("transcript_path") or ""))
    cwd = str(hook_input.get("cwd") or "")
    if config.problem or not session_id or not path.is_file():
        return
    if wait:
        time.sleep(wait)
    with storage.locked(root / "state" / f"{session_id}.lock"), pending.finishing(root, session_id, turn_ended):
        state_file = root / "state" / f"{session_id}.json"
        state = storage.read_json(state_file, {})
        if not isinstance(state, dict):
            state = {}
        sender = transport.Sender(root, config)
        # Before the state is judged: a queued turn is whole, of any session, and needs nothing from this file
        sender.flush()
        if not storage.known_version(state, STATE_VERSION):
            # Read as this version, its place could send the session again or drop turns. Left as it is for the plugin that wrote it
            storage.log(root, "session not sent, its state file is of a version this plugin does not know")
            update_status(root, config, sender.accepted, **last_error(sender))
            return
        migrate(state)
        was_metadata = state.get("capture_mode") == "metadata"
        state["capture_mode"] = config.capture_mode
        if config.capture_mode == "metadata" or was_metadata:
            # Nothing written in metadata mode, or before the change out of it, is sent later
            state["agents_from"] = pause.clock()
        # The runs sent as traces of their own carry their model calls, which a turn then leaves out
        run_traces_from = None if config.capture_mode == "metadata" else number(state.get("agents_from"))
        builder = Builder(path, Capture(config.capture_mode, secrets=(config.emet_key,)), run_traces_from, sent_in_agents(state))
        skipped: List[str] = []

        def attempt(build: Callable[[], Made]) -> Optional[Made]:
            """Builds one turn or addition. One that cannot be built is recorded and left out, so the rest is still sent."""
            try:
                return build()
            except Exception as error:  # noqa: BLE001 - the transcript format is not a contract
                skipped.append(type(error).__name__)
                storage.log(root, f"turn skipped {type(error).__name__}")
                # A reader of the session's own file must not take a turn that was never sent for a clean one
                pending.append(root, session_id, {"skipped": storage.now(), "reason": type(error).__name__})
                return None

        entries, end = transcript.read_entries(path, int(state.get("offset") or 0))
        head, turns = transcript.split_turns(entries)
        offset = end
        sent = sent_turns(state)
        later = started_later(turns, ended_turn, sent)
        if later is not None:
            # The next turn can hold an answer already while it still runs; read it again at its own Stop
            offset = turns[later][0][0]
            turns = turns[:later]
        # The last turn may still be running, or its prompt still waiting for an answer; read it again next time
        elif turns and (not turn_ended or not transcript.answered(turns[-1])):
            offset = turns[-1][0][0]
            turns = turns[:-1]
        elif turns and transcript.copied(turns[-1]):
            # The session can still add to the last turn of the copy; read it again next time
            offset = turns[-1][0][0]
        # A forked session's file starts as a copy of another session's turns, which that session sent
        # Counted once, when the place moves past them: the last one can be read again
        passed = sum(1 for turn in turns if transcript.copied(turn) and turn[0][0] < offset)
        turns = [turn for turn in turns if not transcript.copied(turn)]
        if transcript.copied(head):
            head = []

        # The poller's own record of its wakes, which a turn must follow to be taken for one a wake started
        handed = checks.handed_times(root, session_id) if turns else []
        # What send_agents skips below: nothing written in metadata mode, or before the change out of it, is sent
        cutoff = (
            pause.clock()
            if config.capture_mode == "metadata" or state.get("capture_mode") == "metadata"
            else number(state.get("agents_from"))
        )
        if head and state.get("last_trace"):
            tail = attempt(partial(envelope.for_tail, config, builder, session_id, state["last_trace"], head, "turn", cwd))
            if tail is not None:
                sender.send(tail[0])
        for turn in turns:
            # Slash commands and local shell escapes look like prompts but no model call answers them
            if not transcript.answered(turn):
                continue
            # Also one that cannot be built: its Stop has no turn left to send either way
            named = pending.plain(turn[0][1].get("promptId"))
            if named:
                sent = [item for item in sent if item != named] + [named]
            made = attempt(partial(envelope.for_turn, config, builder, session_id, turn, cwd, handed, cutoff))
            if made is None:
                # Whatever is added to this turn later must not join the turn before it
                state["last_trace"] = ""
                continue
            trace_id, envelopes = made
            sender.send(envelopes)
            state["last_trace"] = trace_id

        if config.capture_mode != "metadata":
            files = agent_files(root, path, hook_input, agent_hook)
            send_agents(root, config, builder, sender, state, path, session_id, cwd, files, drain)

        if passed:
            storage.log(root, f"fork copy not sent, turns: {passed}")
        state["offset"] = offset
        if sent:
            state["sent_turns"] = sent[-MAX_SENT_TURNS:]
        state[storage.VERSION_KEY] = STATE_VERSION
        forget(state, sender.refused(session_id))
        storage.write_json(state_file, state)
        update_status(root, config, sender.accepted, skipped, **last_error(sender))


def run_worker(mode: str, raw: bytes, environ: Mapping[str, str] = os.environ) -> None:
    root = storage.data_dir(environ)
    try:
        hook_input = storage.loads(raw or b"{}")
        if not isinstance(hook_input, dict):
            hook_input = {}
        if mode == "session-start" and hook_input.get("source") not in SAME_KEY_SOURCES:
            check_key(root, load_with_sign_in(environ))
        # Only a Stop names the turn it ended. When a session ends, every turn in the file is over
        ended_turn = hook_input.get("prompt_id") if mode == "stop" else None
        process(
            hook_input,
            environ,
            turn_ended=mode in TURN_END_MODES,
            ended_turn=ended_turn,
            agent_hook=mode == "subagent-stop",
            drain=mode == "session-end",
        )
    except Exception as error:  # noqa: BLE001 - an exporter failure must never reach the session
        storage.log(root, f"worker error {type(error).__name__}")


def main(argv: Optional[List[str]] = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    mode = argv[0] if argv else "stop"
    if mode == "worker":
        run_worker(argv[1] if len(argv) > 1 else "stop", sys.stdin.buffer.read())
        return 0
    if mode == WATCH_MODE:
        # The one mode that can exit with another code than 0, to wake Claude for a flagged report
        # Imported here, so the sender never loads the poller
        from . import watch

        return watch.run(sys.stdin.buffer.read())
    if mode == PROMPT_MODE:
        # Imported here, so the sender never loads the prompt hook
        from . import missed

        return missed.run(sys.stdin.buffer.read())
    if mode not in HOOK_MODES:
        return 0
    raw = sys.stdin.buffer.read()
    # Only checks that the plugin can send; the worker reads the sign-in
    config = load()
    if config.problem:
        with contextlib.suppress(OSError):
            update_status(storage.data_dir(), config)
        return 0
    try:
        spawn_worker(mode, raw)
    except Exception as error:  # noqa: BLE001 - a worker that cannot start must never break the hook
        with contextlib.suppress(Exception):
            storage.log(storage.data_dir(), f"worker start failed {type(error).__name__}")
    return 0
