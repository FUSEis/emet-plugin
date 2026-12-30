"""A subagent's run is sent as a trace of its own, built from the subagent's own file."""

import json
import os
from pathlib import Path

import pytest

from emet_claude import agents, checks, commands, pending, sessions, storage, transport, watch
from helpers import FILE_TIME, Clock, Transcript, links


def hook(transcript, environ, path, agent_id, message="", **fields):
    """Runs the worker of a SubagentStop, with the payload Claude Code 2.1.305 sends."""
    payload = {
        **transcript.hook_input(),
        "hook_event_name": "SubagentStop",
        "agent_id": agent_id,
        "agent_type": "Explore",
        "agent_transcript_path": str(path),
        "last_assistant_message": message,
        "stop_hook_active": False,
        **fields,
    }
    commands.run_worker("subagent-stop", json.dumps(payload).encode(), environ)


def sweep(transcript, environ):
    commands.process(transcript.hook_input(), environ, wait=0)


def root(environ):
    return storage.data_dir(environ)


def log(environ):
    return (root(environ) / "emet.log").read_text(encoding="utf-8")


def state(environ):
    return json.loads((root(environ) / "state" / "session-1.json").read_text(encoding="utf-8"))


def launching_turn(transcript, tool_id="toolu_agent", **extra):
    """A turn whose model call launched a subagent, still running."""
    prompt = transcript.prompt("research it")
    transcript.tool_use("msg_1", tool_id, "Agent", {"prompt": "dig", "run_in_background": True}, **extra)
    return prompt


def agent_traces(emet):
    return [env for env in emet.envelopes if env["trace_id"].startswith("agent-")]


def spans_of(envelopes):
    return [span for env in envelopes for span in env["spans"]]


def finals(spans):
    return [span for span in spans if span.get("is_final_output")]


def final_text(span):
    return span["payload"]["output_messages"][0]["parts"][0]["content"]


def test_a_finished_subagent_is_sent_as_a_trace_of_its_own_at_its_stop(transcript, environ, emet):
    prompt = launching_turn(transcript)
    path = transcript.finished_subagent("a1", "toolu_agent", "Find the config", "It is in settings.py", spawnDepth=1)
    hook(transcript, environ, path, "a1", "It is in settings.py")
    (sent,) = emet.envelopes
    assert sent["trace_id"].startswith("agent-a1-") and sent["trace_id"] != prompt["uuid"]
    assert sent["conversation_id"] == "session-1" and sent["session_ref"] == "session-1"
    assert sent["end"] is True and "conversation_title" not in sent
    root_span = next(span for span in sent["spans"] if span["kind"] == "agent")
    assert root_span["name"] == "invoke_agent Explore" and "parent_span_id" not in root_span
    assert root_span["attributes"] == {
        "gen_ai.agent.name": "Explore",
        "claude_code.agent_id": "a1",
        "gen_ai.agent.id": "a1",
        "claude_code.parent_tool_call_id": "toolu_agent",
        "claude_code.spawn_depth": 1,
        "claude_code.parent_trace_id": prompt["uuid"],
    }
    (final,) = finals(sent["spans"])
    assert final_text(final) == "It is in settings.py"
    assert final["payload"]["input_messages"][0]["parts"][0]["content"] == "Find the config"
    assert final["parent_span_id"] == root_span["span_id"]


def test_the_parent_turn_is_not_sent_by_the_stop_of_its_subagent(transcript, environ, emet):
    launching_turn(transcript)
    path = transcript.finished_subagent("a1", "toolu_agent")
    hook(transcript, environ, path, "a1", "found it")
    assert [env["trace_id"] for env in emet.envelopes] == [agent_traces(emet)[0]["trace_id"]]
    assert sessions.delivered(pending.lines(root(environ), "session-1"), emet.url) == []
    assert not [line for line in pending.lines(root(environ), "session-1") if "finished" in line]


def test_the_handback_report_is_the_final_answer(transcript, environ, emet):
    launching_turn(transcript)
    path = transcript.subagent("a1", "toolu_agent")
    transcript.agent_prompt(path, "Find the config")
    transcript.text("msg_s1", "Let me look.", path=path, isSidechain=True)
    transcript.handback(path, "The config is in settings.py", closing="Delivered.")
    hook(transcript, environ, path, "a1", "Delivered.")
    spans = spans_of(emet.envelopes)
    (final,) = finals(spans)
    assert final_text(final) == "The config is in settings.py"
    assert final["span_id"] == "model.msg_handback"
    # The closing word and the earlier text are no answer, and the handback call is still a tool span
    assert [span["span_id"] for span in spans if span["kind"] == "model" and not span["is_final_output"]] == [
        "model.msg_s1",
        "model.msg_handback_closing",
    ]
    assert "tool.toolu_msg_handback" in {span["span_id"] for span in spans}


def test_without_a_handback_the_last_text_is_the_final_answer(transcript, environ, emet):
    launching_turn(transcript)
    path = transcript.subagent("a1", "toolu_agent")
    transcript.agent_prompt(path, "Find the config")
    transcript.text("msg_s1", "Looking.", path=path, isSidechain=True)
    transcript.tool_use("msg_s2", "toolu_s2", "Grep", {"pattern": "config"}, path=path, isSidechain=True)
    transcript.tool_result("toolu_s2", "settings.py", path=path, isSidechain=True)
    transcript.text("msg_s3", "It is in settings.py", path=path, isSidechain=True)
    hook(transcript, environ, path, "a1", "It is in settings.py")
    (final,) = finals(spans_of(emet.envelopes))
    assert final["span_id"] == "model.msg_s3"


def test_a_resume_is_a_second_run_with_a_trace_of_its_own(transcript, environ, emet):
    launching_turn(transcript)
    path = transcript.finished_subagent("a1", "toolu_agent", answer="first answer")
    hook(transcript, environ, path, "a1", "first answer")
    transcript.agent_prompt(path, "The coordinator sent a message while you were working: check again")
    transcript.text("msg_again", "second answer", path=path, isSidechain=True, agentId="a1")
    hook(transcript, environ, path, "a1", "second answer")
    first, second = agent_traces(emet)
    assert first["trace_id"] != second["trace_id"]
    assert [final_text(finals(env["spans"])[0]) for env in (first, second)] == ["first answer", "second answer"]
    # The second run holds its own entries only
    assert {span["span_id"] for span in second["spans"]} == {"agent.a1", "model.msg_again"}
    # Nothing is sent twice
    hook(transcript, environ, path, "a1", "second answer")
    sweep(transcript, environ)
    assert len(agent_traces(emet)) == 2


def test_a_resume_written_as_a_meta_message_from_the_coordinator_is_a_run_too(transcript, environ, emet):
    launching_turn(transcript)
    path = transcript.finished_subagent("a1", "toolu_agent", answer="first answer")
    hook(transcript, environ, path, "a1", "first answer")
    prompt = "The coordinator sent a message while you were working:\ncheck again\n\nAddress this before continuing."
    transcript.agent_prompt(path, prompt, isMeta=True, origin={"kind": "coordinator"})
    transcript.text("msg_again", "second answer", path=path, isSidechain=True, agentId="a1")
    hook(transcript, environ, path, "a1", "second answer")
    first, second = agent_traces(emet)
    assert [final_text(finals(env["spans"])[0]) for env in (first, second)] == ["first answer", "second answer"]


def test_a_nested_subagent_is_a_trace_of_its_own_and_nothing_is_sent_twice(transcript, environ, emet):
    prompt = launching_turn(transcript)
    outer = transcript.subagent("a1", "toolu_agent", spawnDepth=1)
    transcript.agent_prompt(outer, "Ask a helper")
    transcript.tool_use("msg_o1", "toolu_inner", "Agent", {"prompt": "echo"}, path=outer, isSidechain=True)
    inner = transcript.finished_subagent("a2", "toolu_inner", "echo", "nested answer", spawnDepth=2, parentAgentId="a1")
    transcript.tool_result("toolu_inner", "nested answer", path=outer, isSidechain=True)
    transcript.text("msg_o2", "The helper said: nested answer", path=outer, isSidechain=True)
    hook(transcript, environ, inner, "a2", "nested answer")
    hook(transcript, environ, outer, "a1", "The helper said: nested answer")
    nested, parent = agent_traces(emet)
    assert nested["trace_id"].startswith("agent-a2-") and parent["trace_id"].startswith("agent-a1-")
    ids = [span["span_id"] for env in (nested, parent) for span in env["spans"]]
    assert len(ids) == len(set(ids)) and not [span for span in parent["spans"] if span["span_id"] == "agent.a2"]
    assert "model.msg_a2_answer" in {span["span_id"] for span in nested["spans"]}
    assert "model.msg_a2_answer" not in {span["span_id"] for span in parent["spans"]}
    assert [final_text(finals(env["spans"])[0]) for env in (nested, parent)] == ["nested answer", "The helper said: nested answer"]
    attributes = next(span for span in nested["spans"] if span["kind"] == "agent")["attributes"]
    assert attributes["claude_code.spawn_depth"] == 2 and attributes["claude_code.parent_agent_id"] == "a1"
    # Both lead to the turn that started the chain
    assert attributes["claude_code.parent_trace_id"] == prompt["uuid"]
    assert next(span for span in parent["spans"] if span["kind"] == "agent")["attributes"]["claude_code.parent_trace_id"] == prompt["uuid"]


def test_the_parent_turn_keeps_its_inline_subagent_span(transcript, environ, emet):
    transcript.prompt("research it")
    transcript.tool_use("msg_1", "toolu_agent", "Agent", {"prompt": "dig"})
    path = transcript.finished_subagent("a1", "toolu_agent", answer="found it")
    hook(transcript, environ, path, "a1", "found it")
    transcript.tool_result("toolu_agent", "found it")
    transcript.text("msg_2", "The agent found it.")
    sweep(transcript, environ)
    turn = next(env for env in emet.envelopes if not env["trace_id"].startswith("agent-"))
    ids = {span["span_id"] for span in turn["spans"]}
    # The run's own trace carries its model call
    assert {"agent.a1", "tool.toolu_agent"} <= ids and "model.msg_a1_answer" not in ids
    assert [span["span_id"] for span in finals(turn["spans"])] == ["model.msg_2"]


def test_a_subagent_the_hook_missed_is_sent_by_a_later_run(transcript, environ, emet):
    launching_turn(transcript)
    transcript.finished_subagent("a1", "toolu_agent", answer="found it")
    sweep(transcript, environ)
    (sent,) = agent_traces(emet)
    assert final_text(finals(sent["spans"])[0]) == "found it"
    sweep(transcript, environ)
    assert len(agent_traces(emet)) == 1


def test_a_subagent_that_is_still_going_is_not_swept(transcript, environ, emet, clock):
    launching_turn(transcript)
    path = transcript.subagent("a1", "toolu_agent")
    transcript.agent_prompt(path, "dig")
    transcript.tool_use("msg_s1", "toolu_s1", "Grep", {"pattern": "x"}, path=path, isSidechain=True)
    sweep(transcript, environ)
    # Its last words, before the call that is still coming in the same message
    transcript.text("msg_s2", "Halfway there.", path=path, isSidechain=True)
    os.utime(path, (clock.now, clock.now))
    sweep(transcript, environ)
    assert agent_traces(emet) == []
    clock.advance(agents.SETTLE_S + 1)
    sweep(transcript, environ)
    assert len(agent_traces(emet)) == 1


def test_a_subagent_whose_meta_says_it_has_not_finished_is_not_swept(transcript, environ, emet):
    launching_turn(transcript)
    transcript.finished_subagent("a1", "toolu_agent", finished=False)
    sweep(transcript, environ)
    assert agent_traces(emet) == []


def test_the_hook_sends_a_run_the_file_does_not_show_finished_with_the_last_message_it_names(transcript, environ, emet):
    launching_turn(transcript)
    path = transcript.subagent("a1", "toolu_agent")
    transcript.agent_prompt(path, "dig")
    transcript.tool_use("msg_s1", "toolu_s1", "Grep", {"pattern": "x"}, path=path, isSidechain=True)
    transcript.tool_result("toolu_s1", "found x", path=path, isSidechain=True)
    # Claude Code has not written the final message to the file yet
    hook(transcript, environ, path, "a1", "The answer is x")
    (final,) = finals(spans_of(emet.envelopes))
    assert final_text(final) == "The answer is x"


@pytest.mark.parametrize("meta", [None, {}, {"agentType": "prompt_suggestion"}, {"toolUseId": ""}, {"toolUseId": 5}])
def test_an_agent_claude_code_runs_for_itself_is_not_sent(transcript, environ, emet, meta):
    launching_turn(transcript)
    path = transcript.finished_subagent("a1", "toolu_agent")
    meta_file = path.with_name("agent-a1.meta.json")
    meta_file.unlink() if meta is None else meta_file.write_text(json.dumps(meta))
    hook(transcript, environ, path, "a1", "found it")
    sweep(transcript, environ)
    assert agent_traces(emet) == []


def test_a_file_that_cannot_be_read_costs_that_subagent_and_not_the_turn(transcript, environ, emet):
    launching_turn(transcript)
    path = transcript.finished_subagent("a1", "toolu_agent")
    path.unlink()
    # Nothing a hook can read: a folder where the file is
    path.mkdir()
    transcript.tool_result("toolu_agent", "found it")
    transcript.text("msg_2", "Here it is.")
    hook(transcript, environ, path, "a1", "found it")
    commands.run_worker("stop", json.dumps(transcript.hook_input()).encode(), environ)
    assert [env["trace_id"] for env in emet.envelopes if env["trace_id"].startswith("agent-")] == []
    assert len(emet.envelopes) == 1
    assert "subagent skipped, its file cannot be read or is a link" in log(environ)
    assert "worker error" not in log(environ)


def test_a_run_that_cannot_be_built_is_skipped_once(transcript, environ, emet):
    launching_turn(transcript)
    path = transcript.subagent("a1", "toolu_agent")
    transcript.agent_prompt(path, "dig", timestamp="")
    transcript.text("msg_s1", "found it", path=path, isSidechain=True, timestamp="")
    hook(transcript, environ, path, "a1", "found it")
    sweep(transcript, environ)
    assert agent_traces(emet) == []
    assert "private" not in json.dumps(emet.envelopes)
    assert log(environ).count("subagent skipped Unreadable") == 1
    assert "skipped_turns" not in json.loads((root(environ) / "status.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("named", ["outside", "other-name", "deeper"])
def test_the_path_a_hook_names_is_not_trusted(transcript, environ, emet, tmp_path, named):
    launching_turn(transcript)
    transcript.finished_subagent("a1", "toolu_agent", answer="found it")
    target = {
        "outside": tmp_path / "elsewhere" / "agent-a1.jsonl",
        "other-name": transcript.folder / "subagents" / "agent-zz.jsonl",
        "deeper": transcript.folder / "subagents" / "deeper" / "agent-a1.jsonl",
    }[named]
    target.parent.mkdir(exist_ok=True)
    target.write_text(
        json.dumps({"type": "assistant", "message": {"id": "m", "content": [{"type": "text", "text": "the private words"}]}}) + "\n"
    )
    # The sweep sends the subagent's own file, whatever the hook says
    hook(transcript, environ, target, "a1", "found it")
    assert "private" not in json.dumps(emet.envelopes)
    assert "subagent skipped, its file is outside the session's folder or is a link" in log(environ)
    (sent,) = agent_traces(emet)
    assert final_text(finals(sent["spans"])[0]) == "found it"


@links
def test_a_subagent_file_that_is_a_link_is_not_read(transcript, environ, emet, tmp_path):
    launching_turn(transcript)
    path = transcript.finished_subagent("a1", "toolu_agent", answer="the private finding")
    outside = tmp_path / "outside.jsonl"
    outside.write_bytes(path.read_bytes())
    path.unlink()
    path.symlink_to(outside)
    hook(transcript, environ, path, "a1", "the private finding")
    sweep(transcript, environ)
    assert agent_traces(emet) == []
    assert "private" not in json.dumps(emet.envelopes)
    assert "subagent skipped" in log(environ)


@links
def test_a_subagents_folder_that_is_a_link_is_not_read(transcript, environ, emet, tmp_path):
    launching_turn(transcript)
    path = transcript.finished_subagent("a1", "toolu_agent", answer="the private finding")
    elsewhere = tmp_path / "elsewhere"
    path.parent.rename(elsewhere)
    path.parent.symlink_to(elsewhere, target_is_directory=True)
    hook(transcript, environ, path, "a1", "the private finding")
    sweep(transcript, environ)
    assert agent_traces(emet) == []
    assert "private" not in json.dumps(emet.envelopes)


def test_a_subagent_file_with_a_second_name_is_not_read(transcript, environ, emet, tmp_path):
    launching_turn(transcript)
    path = transcript.finished_subagent("a1", "toolu_agent", answer="the private finding")
    other = tmp_path / "other.jsonl"
    other.write_bytes(path.read_bytes())
    path.unlink()
    try:
        os.link(other, path)
    except (OSError, NotImplementedError):
        pytest.skip("no hard links here")
    hook(transcript, environ, path, "a1", "the private finding")
    sweep(transcript, environ)
    assert agent_traces(emet) == []
    assert "private" not in json.dumps(emet.envelopes)


def test_no_subagent_trace_is_sent_in_metadata_mode(transcript, environ, emet):
    environ["CLAUDE_PLUGIN_OPTION_CAPTURE_MODE"] = "metadata"
    launching_turn(transcript)
    path = transcript.finished_subagent("a1", "toolu_agent")
    hook(transcript, environ, path, "a1", "found it")
    sweep(transcript, environ)
    assert agent_traces(emet) == []
    assert "private" not in json.dumps(emet.envelopes)
    # A later change of mode does not send what ended before it
    environ["CLAUDE_PLUGIN_OPTION_CAPTURE_MODE"] = "sanitized"
    sweep(transcript, environ)
    assert agent_traces(emet) == []
    assert "private" not in json.dumps(emet.envelopes)


def test_a_trace_emet_refused_is_not_sent_again(transcript, environ, emet):
    emet.statuses = [400]
    launching_turn(transcript)
    path = transcript.finished_subagent("a1", "toolu_agent")
    hook(transcript, environ, path, "a1", "found it")
    (refused,) = pending.refused(root(environ), "session-1")
    assert refused.startswith("agent-a1-")
    sweep(transcript, environ)
    hook(transcript, environ, path, "a1", "found it")
    assert len([env for env in emet.envelopes if env["trace_id"] == refused]) == 1
    assert [line for line in pending.lines(root(environ), "session-1") if "agent_id" in line] == []


def test_the_state_file_remembers_a_bounded_number_of_subagents_and_forgotten_ones_are_not_sent_again(
    transcript, environ, emet, monkeypatch
):
    monkeypatch.setattr(commands, "MAX_TRACKED_AGENTS", 3)
    launching_turn(transcript)
    for number in range(5):
        path = transcript.finished_subagent(f"a{number}", "toolu_agent", answer=f"answer {number}")
        hook(transcript, environ, path, f"a{number}", f"answer {number}")
    assert len(agent_traces(emet)) == 5
    assert list(state(environ)["agent_runs"]) == ["a2", "a3", "a4"]
    sweep(transcript, environ)
    sweep(transcript, environ)
    assert len(agent_traces(emet)) == 5


def test_the_runs_remembered_of_one_subagent_are_bounded(transcript, environ, emet, monkeypatch):
    monkeypatch.setattr(commands, "MAX_TRACKED_RUNS", 2)
    launching_turn(transcript)
    path = transcript.finished_subagent("a1", "toolu_agent", answer="answer 0")
    hook(transcript, environ, path, "a1", "answer 0")
    for number in (1, 2, 3):
        transcript.agent_prompt(path, f"again {number}")
        transcript.text(f"msg_r{number}", f"answer {number}", path=path, isSidechain=True, agentId="a1")
        hook(transcript, environ, path, "a1", f"answer {number}")
    assert len(agent_traces(emet)) == 4
    assert len(state(environ)["agent_runs"]["a1"]["runs"]) == 2


def test_runs_trimmed_from_the_remembered_keys_are_not_sent_again(transcript, environ, emet, monkeypatch):
    monkeypatch.setattr(commands, "MAX_TRACKED_RUNS", 2)
    launching_turn(transcript)
    path = transcript.finished_subagent("a1", "toolu_agent", answer="answer 0")
    hook(transcript, environ, path, "a1", "answer 0")
    for number in (1, 2, 3):
        transcript.agent_prompt(path, f"again {number}")
        transcript.text(f"msg_r{number}", f"answer {number}", path=path, isSidechain=True, agentId="a1")
        hook(transcript, environ, path, "a1", f"answer {number}")
    saved = state(environ)
    del saved["agent_runs"]["a1"]["size"]
    (root(environ) / "state" / "session-1.json").write_text(json.dumps(saved), encoding="utf-8")
    sweep(transcript, environ)
    assert len(agent_traces(emet)) == 4


def test_a_meta_file_that_is_not_a_plain_file_is_not_read(transcript, environ, tmp_path):
    launching_turn(transcript)
    path = transcript.finished_subagent("a1", "toolu_agent")
    meta = agents.meta_path(path)
    assert agents.meta_of(path) is not None
    other = tmp_path / "other.json"
    other.write_bytes(meta.read_bytes())
    meta.unlink()
    try:
        os.link(other, meta)
    except (OSError, NotImplementedError):
        pytest.skip("no hard links here")
    assert agents.meta_of(path) is None
    meta.unlink()
    try:
        os.mkfifo(meta)
    except (OSError, AttributeError):
        pytest.skip("no named pipes here")
    assert agents.meta_of(path) is None


def test_a_state_file_of_the_first_version_is_read_and_the_subagents_finished_by_then_are_not_sent(transcript, environ, emet, clock):
    launching_turn(transcript)
    transcript.finished_subagent("a1", "toolu_agent", answer="sent with its turn")
    sweep(transcript, environ)
    for_old = state(environ)
    # As 0.2.0 wrote it
    saved = {key: value for key, value in for_old.items() if key not in ("agent_runs", "agents_from")}
    clock.now = start_of(transcript)
    saved.update(v=1, agents={"a1": {"path": "/x", "trace_id": "t", "parent_span_id": "agent.a1", "offset": 3}})
    (root(environ) / "state" / "session-1.json").write_text(json.dumps(saved))
    emet.requests.clear()
    sweep(transcript, environ)
    assert agent_traces(emet) == []
    assert "private" not in json.dumps(emet.envelopes)
    after = state(environ)
    assert after["v"] == commands.STATE_VERSION == 2 and "agents" not in after
    later = transcript.finished_subagent("a2", "toolu_agent", answer="a new one")
    hook(transcript, environ, later, "a2", "a new one")
    assert [env["trace_id"][:9] for env in emet.envelopes] == ["agent-a2-"]


def test_agent_traces_are_never_polled_never_newer_and_never_use_a_slot(transcript, environ, emet, clock):
    root_ = root(environ)
    endpoint = environ["CLAUDE_PLUGIN_OPTION_ENDPOINT"]
    turn = "0f0e6c6e-4a8e-4d47-9b4c-3c9f2f1d8a11"
    pending.append(
        root_, "session-1", {"trace_uuid": turn, "at": storage.now(clock.now), "endpoint": endpoint, "ended": "2026-10-20T10:00:01.000Z"}
    )
    for number in range(1, 8):
        pending.note(
            root_,
            "session-1",
            f"{number:08x}-1111-4111-8111-111111111111",
            endpoint,
            "",
            ended="2026-10-20T10:30:00.000Z",
            agent_id=f"a{number}",
        )
    lines = pending.lines(root_, "session-1")
    assert [trace.trace_uuid for trace in sessions.delivered(lines, endpoint)] == [turn]
    assert sessions.delivered(lines, endpoint, by_plugin=True) == []
    (trace,) = sessions.delivered(lines, endpoint)
    # An agent trace that ended after the turn does not make a newer turn
    assert sessions.newer_trace(root_, endpoint, "session-1", trace) is False
    assert watch.unchecked(root_, type("C", (), {"endpoint": endpoint})(), "session-1", checks.TIMED_OUT) == [trace]


def test_an_agent_trace_line_is_written_for_the_trace_the_sender_delivered(transcript, environ, emet):
    launching_turn(transcript)
    path = transcript.finished_subagent("a1", "toolu_agent")
    hook(transcript, environ, path, "a1", "found it")
    (line,) = [item for item in pending.lines(root(environ), "session-1") if "trace_uuid" in item]
    assert line["agent_id"] == "a1" and line["trace_uuid"] == emet.trace_uuids[agent_traces(emet)[0]["trace_id"]]
    assert "prompt_id" not in line and "started_by" not in line


def test_the_trace_ids_of_two_runs_never_equal_a_turn_id(transcript, environ, emet):
    first = Transcript(transcript.path.parent, "session-9")
    assert first.session_id != transcript.session_id
    run = agents.Run("a1", Path("agent-a1.jsonl"), {}, [(0, {"uuid": "1234abcd-0000"})])
    assert run.trace_id == "agent-a1-1234abcd-0000"
    assert agents.Run("a1", Path("x"), {}, [(7, {})]).key == "at7"


def test_a_run_lost_to_a_send_that_raised_is_sent_by_a_later_run_and_the_ones_sent_are_not(transcript, environ, emet, monkeypatch):
    launching_turn(transcript)
    path = transcript.finished_subagent("a1", "toolu_agent", answer="answer 0")
    hook(transcript, environ, path, "a1", "answer 0")
    transcript.agent_prompt(path, "again")
    transcript.text("msg_r1", "answer 1", path=path, isSidechain=True, agentId="a1")
    real = transport.Sender.send
    calls = []

    def broken(self, envelopes):
        calls.append(1)
        raise RuntimeError("send broke")

    monkeypatch.setattr(transport.Sender, "send", broken)
    hook(transcript, environ, path, "a1", "answer 1")
    assert len(agent_traces(emet)) == 1 and "subagent send failed RuntimeError" in log(environ)
    monkeypatch.setattr(transport.Sender, "send", real)
    sweep(transcript, environ)
    assert len(agent_traces(emet)) == 2
    sweep(transcript, environ)
    assert len(agent_traces(emet)) == 2


def test_a_stop_with_no_message_sends_the_last_text_in_the_subagents_own_file(transcript, environ, emet):
    launching_turn(transcript)
    path = transcript.subagent("a1", "toolu_agent")
    transcript.agent_prompt(path, "dig")
    transcript.text("msg_s1", "The answer is x", path=path, isSidechain=True)
    transcript.tool_use("msg_s2", "toolu_s2", "Grep", {"pattern": "x"}, path=path, isSidechain=True)
    transcript.tool_result("toolu_s2", "found x", path=path, isSidechain=True)
    hook(transcript, environ, path, "a1", "")
    (final,) = finals(spans_of(emet.envelopes))
    assert final_text(final) == "The answer is x"


def test_a_stop_with_no_message_and_no_text_sends_nothing_and_logs_once(transcript, environ, emet):
    launching_turn(transcript)
    path = transcript.subagent("a1", "toolu_agent")
    transcript.agent_prompt(path, "secret task")
    transcript.tool_use("msg_s1", "toolu_s1", "Grep", {"pattern": "x"}, path=path, isSidechain=True)
    transcript.tool_result("toolu_s1", "found x", path=path, isSidechain=True)
    hook(transcript, environ, path, "a1", "")
    sweep(transcript, environ)
    assert agent_traces(emet) == []
    assert log(environ).count("subagent stopped with no answer") == 1
    assert "secret task" not in log(environ)


def test_the_type_and_ids_in_a_meta_file_are_checked_and_capped(transcript, environ, emet):
    launching_turn(transcript)
    path = transcript.finished_subagent("a1", "toolu_agent", agent_type="x" * 500, parentAgentId="p" * 200)
    hook(transcript, environ, path, "a1", "found it")
    (root_span,) = [span for span in spans_of(emet.envelopes) if span["kind"] == "agent"]
    assert root_span["name"] == "invoke_agent subagent"
    assert "gen_ai.agent.name" not in root_span["attributes"] and "claude_code.parent_agent_id" not in root_span["attributes"]
    odd = transcript.finished_subagent("a2", "bad id\n" * 3, agent_type="evil\ntype")
    hook(transcript, environ, odd, "a2", "found it")
    second = [span for span in spans_of(emet.envelopes) if span["kind"] == "agent"][1]
    assert second["name"] == "invoke_agent subagent"
    assert "claude_code.parent_tool_call_id" not in second["attributes"]


def test_one_validated_agent_id_is_used_in_the_trace_id_and_the_root_span(transcript, environ, emet):
    launching_turn(transcript)
    long = "a" * agents.AGENT_ID_MAX
    path = transcript.finished_subagent(long, "toolu_agent")
    hook(transcript, environ, path, long, "found it")
    (sent,) = agent_traces(emet)
    assert sent["trace_id"].startswith(f"agent-{long}-")
    assert any(span["span_id"] == f"agent.{long}" for span in sent["spans"])
    too_long = "b" * (agents.AGENT_ID_MAX + 1)
    other = transcript.finished_subagent(too_long, "toolu_agent")
    hook(transcript, environ, other, too_long, "found it")
    sweep(transcript, environ)
    assert len(agent_traces(emet)) == 1


def test_two_runs_whose_uuids_share_their_first_characters_have_different_trace_ids(transcript, environ, emet):
    one = agents.Run("a1", Path("agent-a1.jsonl"), {}, [(0, {"uuid": "12345678-aaaa-4000-8000-000000000001"})])
    two = agents.Run("a1", Path("agent-a1.jsonl"), {}, [(9, {"uuid": "12345678-bbbb-4000-8000-000000000002"})])
    assert one.trace_id != two.trace_id
    # Within the limit of the server and of the plugin's plain ids
    longest = agents.Run("a" * agents.AGENT_ID_MAX, Path("x"), {}, [(0, {"uuid": "u" * 500})])
    assert len(longest.trace_id) <= 100 and pending.plain(longest.trace_id)


def test_the_answer_the_hook_names_wins_over_an_older_answer_the_file_ends_in(transcript, environ, emet):
    launching_turn(transcript)
    path = transcript.finished_subagent("a1", "toolu_agent", answer="old answer")
    hook(transcript, environ, path, "a1", "new answer")
    (final,) = finals(spans_of(emet.envelopes))
    assert final_text(final) == "new answer"


def test_the_hook_sends_a_run_an_earlier_missed_hook_left_and_the_newer_run_with_its_own_answer(transcript, environ, emet):
    launching_turn(transcript)
    path = transcript.finished_subagent("a1", "toolu_agent", answer="answer 0")
    # No hook for the first run: the subagent was resumed first
    transcript.agent_prompt(path, "again")
    transcript.text("msg_r1", "answer 1", path=path, isSidechain=True, agentId="a1")
    hook(transcript, environ, path, "a1", "answer 1")
    first, second = agent_traces(emet)
    assert [final_text(finals(env["spans"])[0]) for env in (first, second)] == ["answer 0", "answer 1"]
    sweep(transcript, environ)
    hook(transcript, environ, path, "a1", "answer 1")
    assert len(agent_traces(emet)) == 2


def start_of(transcript):
    """The second the transcript's next entry gets, as a time for the fake clock."""
    return 1_792_490_400.0 + transcript.clock


def test_content_written_in_metadata_mode_is_never_sent_after_the_mode_changes(transcript, environ, emet, clock):
    launching_turn(transcript)
    environ["CLAUDE_PLUGIN_OPTION_CAPTURE_MODE"] = "metadata"
    clock.now = start_of(transcript)
    sweep(transcript, environ)
    # A run starts in metadata mode and is still going when the mode changes
    path = transcript.subagent("a1", "toolu_agent")
    transcript.agent_prompt(path, "private task")
    transcript.tool_use("msg_s1", "toolu_s1", "Grep", {"pattern": "x"}, path=path, isSidechain=True)
    clock.now = start_of(transcript) + 1
    environ["CLAUDE_PLUGIN_OPTION_CAPTURE_MODE"] = "sanitized"
    sweep(transcript, environ)
    transcript.tool_result("toolu_s1", "private result", path=path, isSidechain=True)
    transcript.text("msg_s2", "private answer", path=path, isSidechain=True, agentId="a1")
    clock.now = start_of(transcript) + 1
    hook(transcript, environ, path, "a1", "private answer")
    clock.advance(agents.SETTLE_S + 1)
    sweep(transcript, environ)
    assert agent_traces(emet) == []
    assert "private" not in json.dumps(emet.envelopes)
    # A run that starts after the change is sent
    transcript.agent_prompt(path, "public task")
    transcript.text("msg_s3", "public answer", path=path, isSidechain=True, agentId="a1")
    clock.now = start_of(transcript) + 1
    hook(transcript, environ, path, "a1", "public answer")
    (sent,) = agent_traces(emet)
    assert final_text(finals(sent["spans"])[0]) == "public answer" and "private" not in json.dumps(emet.envelopes)


def test_a_subagent_record_that_is_not_a_mapping_is_read_as_empty_and_logged(transcript, environ, emet):
    launching_turn(transcript)
    path = transcript.finished_subagent("a1", "toolu_agent")
    hook(transcript, environ, path, "a1", "found it")
    file = root(environ) / "state" / "session-1.json"
    for damaged in (["a1"], "a1", 5):
        saved = state(environ)
        saved["agent_runs"] = damaged
        file.write_text(json.dumps(saved), encoding="utf-8")
        hook(transcript, environ, path, "a1", "found it")
        assert isinstance(state(environ)["agent_runs"], dict)
    assert "worker error" not in log(environ) and "subagent record reset" in log(environ)
    # A record of one subagent with damaged runs is read as having none
    saved = state(environ)
    saved["agent_runs"]["a1"]["runs"] = 7
    file.write_text(json.dumps(saved), encoding="utf-8")
    hook(transcript, environ, path, "a1", "found it")
    assert "worker error" not in log(environ)


def test_a_session_end_sends_every_finished_run_and_other_hooks_at_most_the_cap(transcript, environ, emet, monkeypatch):
    monkeypatch.setattr(commands, "MAX_SWEPT_RUNS", 2)
    launching_turn(transcript)
    for number in range(5):
        transcript.finished_subagent(f"a{number}", "toolu_agent", answer=f"answer {number}")
    sweep(transcript, environ)
    assert len(agent_traces(emet)) == 2
    # The next hook of the session, such as a resumed session's start, takes the next ones
    sweep(transcript, environ)
    assert len(agent_traces(emet)) == 4
    commands.run_worker("session-end", json.dumps(transcript.hook_input()).encode(), environ)
    assert len(agent_traces(emet)) == 5
    for number in range(5, 9):
        transcript.finished_subagent(f"a{number}", "toolu_agent", answer=f"answer {number}")
    commands.run_worker("session-end", json.dumps(transcript.hook_input()).encode(), environ)
    assert len(agent_traces(emet)) == 9


def nested_session(transcript, environ):
    """A turn that launched a subagent, which called a tool and launched one of its own. Every file is finished."""
    transcript.prompt("research it")
    transcript.tool_use("msg_1", "toolu_agent", "Agent", {"prompt": "dig"})
    outer = transcript.subagent("a1", "toolu_agent")
    transcript.agent_prompt(outer, "dig")
    transcript.tool_use("msg_o1", "toolu_o1", "Grep", {"pattern": "x"}, path=outer, isSidechain=True)
    transcript.tool_result("toolu_o1", "found x", path=outer, isSidechain=True)
    transcript.tool_use("msg_o2", "toolu_inner", "Agent", {"prompt": "echo"}, path=outer, isSidechain=True)
    inner = transcript.subagent("a2", "toolu_inner", spawnDepth=2, parentAgentId="a1")
    transcript.agent_prompt(inner, "echo")
    transcript.tool_use("msg_i1", "toolu_i1", "Read", {"file": "y"}, path=inner, isSidechain=True)
    transcript.tool_result("toolu_i1", "y text", path=inner, isSidechain=True)
    transcript.text("msg_a2_answer", "nested answer", path=inner, isSidechain=True)
    transcript.tool_result("toolu_inner", "nested answer", path=outer, isSidechain=True)
    transcript.text("msg_o3", "The helper said: nested answer", path=outer, isSidechain=True)
    return outer, inner


def finish_nested_session(transcript, environ, outer, inner):
    hook(transcript, environ, inner, "a2", "nested answer")
    hook(transcript, environ, outer, "a1", "The helper said: nested answer")
    transcript.tool_result("toolu_agent", "The helper said: nested answer")
    transcript.text("msg_2", "The agent found it.")
    sweep(transcript, environ)


def turn_trace(emet):
    return next(env for env in emet.envelopes if not env["trace_id"].startswith("agent-"))


def test_the_model_calls_of_a_subagent_are_in_the_trace_of_its_run_and_not_in_the_turn(transcript, environ, emet):
    outer, inner = nested_session(transcript, environ)
    finish_nested_session(transcript, environ, outer, inner)
    turn = turn_trace(emet)
    ids = {span["span_id"] for span in turn["spans"]}
    # The report is checked against the tool spans, which stay, nested ones too
    assert {"agent.a1", "agent.a2", "tool.toolu_o1", "tool.toolu_i1", "tool.toolu_inner", "model.msg_2"} <= ids
    assert not [
        span for span in turn["spans"] if span["kind"] == "model" and span["span_id"] != "model.msg_1" and span["span_id"] != "model.msg_2"
    ]
    # No span is left under a parent that is not sent
    assert [span["span_id"] for span in turn["spans"] if span.get("parent_span_id") not in ids | {None}] == []
    # Every model call is sent once in all, with its usage
    models = [span["response_id"] for span in spans_of(emet.envelopes) if span["kind"] == "model"]
    assert sorted(models) == sorted(set(models))
    assert {"msg_o1", "msg_o2", "msg_o3", "msg_i1", "msg_a2_answer"} <= set(models)
    assert len(agent_traces(emet)) == 2


def test_the_turn_keeps_the_model_calls_of_a_subagent_in_metadata_mode_where_no_run_is_sent(transcript, environ, emet):
    environ["CLAUDE_PLUGIN_OPTION_CAPTURE_MODE"] = "metadata"
    outer, inner = nested_session(transcript, environ)
    finish_nested_session(transcript, environ, outer, inner)
    (turn,) = emet.envelopes
    assert {"model.msg_o1", "model.msg_o2", "model.msg_o3", "model.msg_i1", "model.msg_a2_answer"} <= {
        span["span_id"] for span in turn["spans"]
    }


def test_the_turn_keeps_the_model_calls_of_a_run_that_started_before_the_cutoff_and_leaves_out_a_later_one(
    transcript, environ, emet, clock
):
    environ["CLAUDE_PLUGIN_OPTION_CAPTURE_MODE"] = "metadata"
    transcript.prompt("research it")
    transcript.tool_use("msg_1", "toolu_agent", "Agent", {"prompt": "dig"})
    path = transcript.finished_subagent("a1", "toolu_agent", answer="first answer")
    clock.now = start_of(transcript)
    # A hook that fires while the turn is still going sends no turn
    commands.process(transcript.hook_input(), environ, wait=0, turn_ended=False)
    # Changed out of metadata mode: the run before is never sent, the one after is
    environ["CLAUDE_PLUGIN_OPTION_CAPTURE_MODE"] = "sanitized"
    clock.now = start_of(transcript)
    commands.process(transcript.hook_input(), environ, wait=0, turn_ended=False)
    transcript.agent_prompt(path, "again", isMeta=True, origin={"kind": "coordinator"})
    transcript.text("msg_again", "second answer", path=path, isSidechain=True)
    clock.now = start_of(transcript) + 1
    hook(transcript, environ, path, "a1", "second answer")
    transcript.tool_result("toolu_agent", "second answer")
    transcript.text("msg_2", "Done.")
    sweep(transcript, environ)
    ids = {span["span_id"] for span in turn_trace(emet)["spans"]}
    assert "model.msg_a1_answer" in ids and "model.msg_again" not in ids
    models = [span["response_id"] for span in spans_of(emet.envelopes) if span["kind"] == "model"]
    assert sorted(models) == sorted(set(models)) and {"msg_a1_answer", "msg_again"} <= set(models)
    assert len(agent_traces(emet)) == 1


def test_the_turn_keeps_the_model_calls_of_a_subagent_whose_id_the_sender_refuses(transcript, environ, emet):
    long_id = "a" * (agents.AGENT_ID_MAX + 1)
    transcript.prompt("research it")
    transcript.tool_use("msg_1", "toolu_agent", "Agent", {"prompt": "dig"})
    transcript.finished_subagent(long_id, "toolu_agent", answer="found it")
    transcript.tool_result("toolu_agent", "found it")
    transcript.text("msg_2", "Done.")
    sweep(transcript, environ)
    assert agent_traces(emet) == []
    assert f"model.msg_{long_id}_answer" in {span["span_id"] for span in turn_trace(emet)["spans"]}


def test_the_turn_keeps_the_model_calls_of_a_subagent_whose_meta_file_the_sender_refuses(transcript, environ, emet):
    transcript.prompt("research it")
    transcript.tool_use("msg_1", "toolu_agent", "Agent", {"prompt": "dig"})
    path = transcript.finished_subagent("a1", "toolu_agent", answer="found it")
    path.with_name("agent-a1.meta.json").write_text(json.dumps({"toolUseId": "toolu_agent", "pad": "x" * agents.MAX_META_BYTES}))
    transcript.tool_result("toolu_agent", "found it")
    transcript.text("msg_2", "Done.")
    sweep(transcript, environ)
    assert agent_traces(emet) == []
    assert "model.msg_a1_answer" in {span["span_id"] for span in turn_trace(emet)["spans"]}


def test_the_files_a_transcript_writes_have_a_time_that_does_not_depend_on_the_day_the_test_runs(transcript):
    path = transcript.subagent("a1", "toolu_agent")
    transcript.agent_prompt(path, "dig")
    transcript.text("msg_s1", "found it", path=path, isSidechain=True)
    assert path.stat().st_mtime == FILE_TIME
    # Quiet by the fake clock, and not newer than anything a test sets the clock to
    assert Clock().now - FILE_TIME > agents.SETTLE_S


def test_a_file_is_quiet_once_it_has_been_still_for_the_settle_time(transcript, environ, emet, clock):
    launching_turn(transcript)
    path = transcript.finished_subagent("a1", "toolu_agent")
    os.utime(path, (clock.now - agents.SETTLE_S + 1, clock.now - agents.SETTLE_S + 1))
    sweep(transcript, environ)
    assert agent_traces(emet) == []
    os.utime(path, (clock.now - agents.SETTLE_S, clock.now - agents.SETTLE_S))
    sweep(transcript, environ)
    assert len(agent_traces(emet)) == 1


def test_a_run_that_ends_in_a_handback_is_finished_for_the_sweep(transcript, environ, emet):
    launching_turn(transcript)
    path = transcript.subagent("a1", "toolu_agent")
    transcript.agent_prompt(path, "dig")
    transcript.text("msg_s1", "Let me look.", path=path, isSidechain=True)
    transcript.handback(path, "The config is in settings.py", closing=None)
    sweep(transcript, environ)
    (sent,) = agent_traces(emet)
    assert final_text(finals(sent["spans"])[0]) == "The config is in settings.py"


def test_a_stop_with_no_message_after_a_handback_sends_the_report_handed_back(transcript, environ, emet):
    launching_turn(transcript)
    path = transcript.subagent("a1", "toolu_agent")
    transcript.agent_prompt(path, "dig")
    transcript.handback(path, "The config is in settings.py", closing="Delivered.")
    hook(transcript, environ, path, "a1", "")
    (final,) = finals(spans_of(emet.envelopes))
    assert final_text(final) == "The config is in settings.py"
    sweep(transcript, environ)
    assert len(agent_traces(emet)) == 1


def test_a_resume_after_a_handback_with_no_closing_word_is_a_second_run(transcript, environ, emet):
    launching_turn(transcript)
    path = transcript.subagent("a1", "toolu_agent")
    transcript.agent_prompt(path, "dig")
    transcript.handback(path, "first report", message_id="msg_h1", closing=None)
    transcript.agent_prompt(path, "check again", isMeta=True, origin={"kind": "coordinator"})
    transcript.handback(path, "second report", message_id="msg_h2", closing=None)
    sweep(transcript, environ)
    first, second = agent_traces(emet)
    assert [final_text(finals(env["spans"])[0]) for env in (first, second)] == ["first report", "second report"]


def test_the_hook_of_one_run_does_not_give_its_answer_to_the_run_that_has_only_just_started(transcript, environ, emet):
    launching_turn(transcript)
    path = transcript.finished_subagent("a1", "toolu_agent", answer="ANSWER 1")
    transcript.agent_prompt(path, "check again", isMeta=True, origin={"kind": "coordinator"})
    hook(transcript, environ, path, "a1", "ANSWER 1")
    (first,) = agent_traces(emet)
    assert final_text(finals(first["spans"])[0]) == "ANSWER 1"
    assert "subagent stopped with no answer" not in log(environ)
    # The second run waits for its own hook
    transcript.text("msg_again", "ANSWER 2", path=path, isSidechain=True)
    hook(transcript, environ, path, "a1", "ANSWER 2")
    assert [final_text(finals(env["spans"])[0]) for env in agent_traces(emet)] == ["ANSWER 1", "ANSWER 2"]


def test_a_late_hook_of_one_run_does_not_give_its_answer_to_a_resumed_run_that_has_written_a_call(transcript, environ, emet):
    launching_turn(transcript)
    path = transcript.finished_subagent("a1", "toolu_agent", answer="ANSWER 1")
    transcript.agent_prompt(path, "check again", isMeta=True, origin={"kind": "coordinator"})
    transcript.tool_use("msg_again1", "toolu_again", "Grep", {"pattern": "x"}, path=path, isSidechain=True, agentId="a1")
    hook(transcript, environ, path, "a1", "ANSWER 1")
    (first,) = agent_traces(emet)
    assert final_text(finals(first["spans"])[0]) == "ANSWER 1"
    transcript.tool_result("toolu_again", "x found", path=path, isSidechain=True)
    transcript.text("msg_again2", "ANSWER 2", path=path, isSidechain=True, agentId="a1")
    hook(transcript, environ, path, "a1", "ANSWER 2")
    assert [final_text(finals(env["spans"])[0]) for env in agent_traces(emet)] == ["ANSWER 1", "ANSWER 2"]
    models = [span["response_id"] for span in spans_of(agent_traces(emet)) if span["kind"] == "model"]
    assert "msg_again2" in models


def test_a_resumed_run_that_gives_the_same_answer_is_sent_by_its_own_hook(transcript, environ, emet):
    launching_turn(transcript)
    path = transcript.finished_subagent("a1", "toolu_agent", answer="ANSWER 1")
    hook(transcript, environ, path, "a1", "ANSWER 1")
    transcript.agent_prompt(path, "check again", isMeta=True, origin={"kind": "coordinator"})
    transcript.text("msg_again", "ANSWER 1", path=path, isSidechain=True, agentId="a1")
    hook(transcript, environ, path, "a1", "ANSWER 1")
    assert len(agent_traces(emet)) == 2


def test_the_model_call_a_run_had_not_flushed_when_its_hook_sent_it_stays_in_the_turn(transcript, environ, emet):
    launching_turn(transcript)
    path = transcript.subagent("a1", "toolu_agent")
    transcript.agent_prompt(path, "dig")
    # Claude Code writes the last message after the hook has run
    hook(transcript, environ, path, "a1", "found it")
    (sent,) = agent_traces(emet)
    assert final_text(finals(sent["spans"])[0]) == "found it"
    transcript.text("msg_final", "found it", path=path, isSidechain=True, agentId="a1")
    transcript.tool_result("toolu_agent", "found it")
    transcript.text("msg_2", "Done.")
    sweep(transcript, environ)
    sweep(transcript, environ)
    models = [span["response_id"] for span in spans_of(emet.envelopes) if span["kind"] == "model"]
    assert models.count("msg_final") == 1 and len(agent_traces(emet)) == 1


def test_a_run_sent_in_sanitized_mode_is_not_counted_again_by_a_turn_sent_in_metadata_mode(transcript, environ, emet):
    launching_turn(transcript)
    path = transcript.finished_subagent("a1", "toolu_agent")
    hook(transcript, environ, path, "a1", "found it")
    environ["CLAUDE_PLUGIN_OPTION_CAPTURE_MODE"] = "metadata"
    transcript.tool_result("toolu_agent", "found it")
    transcript.text("msg_2", "Done.")
    sweep(transcript, environ)
    models = [span["response_id"] for span in spans_of(emet.envelopes) if span["kind"] == "model"]
    assert models.count("msg_a1_answer") == 1


def test_a_run_sent_before_a_period_in_metadata_mode_is_not_counted_again_when_the_mode_is_back(transcript, environ, emet):
    launching_turn(transcript)
    path = transcript.finished_subagent("a1", "toolu_agent")
    hook(transcript, environ, path, "a1", "found it")
    environ["CLAUDE_PLUGIN_OPTION_CAPTURE_MODE"] = "metadata"
    commands.process(transcript.hook_input(), environ, wait=0, turn_ended=False)
    environ["CLAUDE_PLUGIN_OPTION_CAPTURE_MODE"] = "sanitized"
    transcript.tool_result("toolu_agent", "found it")
    transcript.text("msg_2", "Done.")
    sweep(transcript, environ)
    models = [span["response_id"] for span in spans_of(emet.envelopes) if span["kind"] == "model"]
    assert models.count("msg_a1_answer") == 1


def test_forgetting_the_oldest_subagents_does_not_make_the_turn_count_their_model_calls_again(transcript, environ, emet, monkeypatch):
    monkeypatch.setattr(commands, "MAX_TRACKED_AGENTS", 2)
    transcript.prompt("research it")
    for number in range(4):
        transcript.tool_use(f"msg_t{number}", f"toolu_a{number}", "Agent", {"prompt": "dig"})
    for number in range(4):
        path = transcript.finished_subagent(f"a{number}", f"toolu_a{number}", answer=f"answer {number}")
        hook(transcript, environ, path, f"a{number}", f"answer {number}")
    for number in range(4):
        transcript.tool_result(f"toolu_a{number}", f"answer {number}")
    transcript.text("msg_2", "Done.")
    sweep(transcript, environ)
    assert list(state(environ)["agent_runs"]) == ["a2", "a3"] and state(environ).get("agents_from", 0) == 0
    models = [span["response_id"] for span in spans_of(emet.envelopes) if span["kind"] == "model"]
    assert sorted(models) == sorted(set(models))
    assert {f"msg_a{number}_answer" for number in range(4)} <= set(models)


def test_a_run_whose_opening_prompt_came_before_the_cutoff_is_left_to_the_turn(transcript, environ, emet, clock):
    launching_turn(transcript)
    path = transcript.subagent("a1", "toolu_agent")
    transcript.agent_prompt(path, "dig")
    # The mode changes out of metadata between the prompt and the first reply
    environ["CLAUDE_PLUGIN_OPTION_CAPTURE_MODE"] = "metadata"
    clock.now = start_of(transcript) + 0.5
    commands.process(transcript.hook_input(), environ, wait=0, turn_ended=False)
    environ["CLAUDE_PLUGIN_OPTION_CAPTURE_MODE"] = "sanitized"
    commands.process(transcript.hook_input(), environ, wait=0, turn_ended=False)
    transcript.text("msg_a", "found it", path=path, isSidechain=True, agentId="a1")
    clock.now = start_of(transcript) + 1
    hook(transcript, environ, path, "a1", "found it")
    transcript.tool_result("toolu_agent", "found it")
    transcript.text("msg_2", "Done.")
    sweep(transcript, environ)
    assert agent_traces(emet) == []
    assert "model.msg_a" in {span["span_id"] for span in turn_trace(emet)["spans"]}


def test_a_run_that_ends_in_thinking_is_not_taken_for_finished(transcript, environ, emet):
    launching_turn(transcript)
    path = transcript.subagent("a1", "toolu_agent")
    transcript.agent_prompt(path, "dig")
    transcript.assistant("msg_s1", [{"type": "thinking", "thinking": "hm"}], path=path, isSidechain=True)
    sweep(transcript, environ)
    assert agent_traces(emet) == []


def test_a_run_that_ends_in_a_sentence_before_a_call_is_not_taken_for_finished(transcript, environ, emet):
    launching_turn(transcript)
    path = transcript.subagent("a1", "toolu_agent")
    transcript.agent_prompt(path, "dig")
    transcript.assistant("msg_s1", [{"type": "text", "text": "Let me look."}], stop_reason="tool_use", path=path, isSidechain=True)
    sweep(transcript, environ)
    assert agent_traces(emet) == []


@pytest.mark.parametrize("finished", [False, None, 0])
def test_where_claude_code_writes_the_finished_field_a_run_is_swept_only_once_it_says_true(transcript, environ, emet, finished):
    launching_turn(transcript)
    transcript.finished_subagent("a1", "toolu_agent", finished=finished)
    sweep(transcript, environ)
    assert agent_traces(emet) == []


def test_a_run_whose_meta_says_it_finished_is_swept(transcript, environ, emet):
    launching_turn(transcript)
    transcript.finished_subagent("a1", "toolu_agent", finished=True)
    sweep(transcript, environ)
    assert len(agent_traces(emet)) == 1


def test_a_file_still_being_written_is_not_read_by_a_hook_that_is_not_its_own_except_at_the_end_of_the_session(
    transcript, environ, emet, clock, monkeypatch
):
    launching_turn(transcript)
    going = transcript.subagent("a1", "toolu_agent")
    transcript.agent_prompt(going, "dig")
    transcript.tool_use("msg_s1", "toolu_s1", "Grep", {"pattern": "x"}, path=going, isSidechain=True)
    os.utime(going, (clock.now, clock.now))
    transcript.finished_subagent("a2", "toolu_agent", answer="done")
    read = []
    real = commands.transcript.read_subagent
    monkeypatch.setattr(commands.transcript, "read_subagent", lambda session, path: read.append(path.name) or real(session, path))
    sweep(transcript, environ)
    assert read == ["agent-a2.jsonl"]
    read.clear()
    commands.run_worker("session-end", json.dumps(transcript.hook_input()).encode(), environ)
    assert "agent-a1.jsonl" in read


def test_a_subagent_file_that_cannot_be_parsed_costs_that_subagent_and_not_the_turn_or_the_others(transcript, environ, emet):
    transcript.prompt("research it")
    transcript.tool_use("msg_1", "toolu_agent", "Agent", {"prompt": "dig"})
    bad = transcript.subagent("a0", "toolu_orphan")
    transcript.agent_prompt(bad, "dig")
    # A message that is not an object
    transcript.write({"type": "assistant", "isSidechain": True, "message": "text"}, bad)
    transcript.finished_subagent("a1", "toolu_agent", answer="found it")
    transcript.tool_result("toolu_agent", "found it")
    transcript.text("msg_2", "Done.")
    sweep(transcript, environ)
    assert [env["trace_id"][:9] for env in agent_traces(emet)] == ["agent-a1-"]
    assert len(emet.envelopes) == 2
    assert "subagent skipped AttributeError, a0" in log(environ)
    assert state(environ)["offset"] > 0
    sweep(transcript, environ)
    assert len(emet.envelopes) == 2


def test_a_stop_with_no_message_prefers_the_report_handed_back_to_the_last_text(transcript, environ, emet):
    launching_turn(transcript)
    path = transcript.subagent("a1", "toolu_agent")
    transcript.agent_prompt(path, "dig")
    transcript.handback(path, "The config is in settings.py", closing="Let me double check.")
    transcript.tool_use("msg_s9", "toolu_s9", "Grep", {"pattern": "x"}, path=path, isSidechain=True)
    hook(transcript, environ, path, "a1", "")
    sent = {span["span_id"]: span for span in spans_of(emet.envelopes)}
    assert sent["model.final-a1"]["payload"]["output_messages"][0]["parts"][0]["content"] == "The config is in settings.py"


def test_a_nested_subagents_trace_line_says_it_is_nested_and_an_outer_one_does_not(transcript, environ, emet):
    outer, inner = nested_session(transcript, environ)
    finish_nested_session(transcript, environ, outer, inner)
    lines = {item["agent_id"]: item for item in pending.lines(root(environ), "session-1") if "agent_id" in item}
    assert lines["a2"]["nested"] is True and "nested" not in lines["a1"]
    # What the plugin sent Emet holds no such word: it is kept on this machine
    assert '"nested": true' not in json.dumps(emet.envelopes) and "plugin_local" not in json.dumps(emet.envelopes)


def test_a_subagent_is_nested_when_it_names_a_parent_agent_or_a_depth_over_one():
    assert agents.nested({"parentAgentId": "a1"}) and agents.nested({"spawnDepth": 2})
    assert not agents.nested({"spawnDepth": 1}) and not agents.nested({}) and not agents.nested({"parentAgentId": "x" * 100})
    assert not agents.nested({"spawnDepth": True}) and not agents.nested({"spawnDepth": "2"})
