"""What each trace says about its class and its place in the session: trace_role, initiator, agent and links."""

import json
import re

import pytest

from emet_claude import agents, commands, envelope, storage
from emet_claude import transcript as reader
from test_agents import agent_traces, hook, launching_turn


def agents_state_file(environ):
    return storage.data_dir(environ) / "state" / "session-1.json"


def run(transcript, environ):
    commands.process(transcript.hook_input(), environ, wait=0)


def turn_traces(emet):
    return [env for env in emet.envelopes if not env["trace_id"].startswith("agent-")]


def notice_text(task, call, result="done"):
    return (
        f"<task-notification>\n<task-id>{task}</task-id>\n<tool-use-id>{call}</tool-use-id>\n"
        f"<output-file>/tmp/tasks/{task}.output</output-file>\n<status>completed</status>\n"
        f'<summary>Agent "look around" finished</summary>\n<result>{result}</result>\n</task-notification>'
    )


def launch(trace_id):
    return {"kind": "launched_by", "trace_id": trace_id, "tool_call_id": "toolu_agent", "span_id": "tool.toolu_agent"}


def graph(env):
    return {key: env[key] for key in ("trace_role", "initiator", "agent", "links") if key in env}


@pytest.mark.parametrize(
    ("make", "expected"),
    [
        (lambda t: t.prompt("hi", "typed"), "person"),
        (lambda t: t.prompt("hi", "queued"), "person"),
        (lambda t: t.prompt("hi", "suggestion_accepted"), "person"),
        (lambda t: t.prompt("hi", "sdk"), "person"),
        (lambda t: t.prompt("hi", None), "person"),
        (lambda t: t.notice("<task-notification>x</task-notification>"), "notification"),
        (lambda t: t.meta_turn("run the check", "scheduled"), "schedule"),
        (lambda t: t.meta_turn("a message", "peer"), "automated"),
        (lambda t: t.prompt("This session is being continued", None, isCompactSummary=True), "system"),
    ],
)
def test_a_turn_says_who_started_it(transcript, environ, emet, make, expected):
    make(transcript)
    transcript.text("msg_1", "ok")
    run(transcript, environ)
    (sent,) = emet.envelopes
    assert (sent["trace_role"], sent["initiator"]) == ("turn", expected)
    assert "agent" not in sent and "links" not in sent


def test_a_turn_with_an_unknown_prompt_source_sends_no_initiator(transcript, environ, emet):
    transcript.prompt("hi", "from_a_newer_claude_code")
    transcript.text("msg_1", "ok")
    run(transcript, environ)
    (sent,) = emet.envelopes
    assert sent["trace_role"] == "turn" and "initiator" not in sent
    assert reader.initiator({"type": "user", "promptSource": "future"}, False) == ""
    assert reader.initiator({"type": "user", "promptSource": "sdk"}, False) == "person"
    assert reader.initiator({"type": "user"}, False) == "person"


def test_a_turn_a_wake_started_is_system():
    entry = {"type": "user", "promptSource": "system", "turnOrigin": "task_notification", "origin": {"kind": "task-notification"}}
    assert reader.initiator(entry, True) == "system"
    assert reader.initiator(entry, False) == "notification"


def test_every_batch_of_a_trace_carries_the_same_fields(transcript, environ, emet, monkeypatch):
    monkeypatch.setattr(envelope, "MAX_SPANS_PER_BATCH", 1)
    launching_turn(transcript)
    path = transcript.finished_subagent("a1", "toolu_agent", spawnDepth=1)
    hook(transcript, environ, path, "a1", "found it")
    batches = agent_traces(emet)
    assert len(batches) > 1
    assert len({json.dumps(graph(env), sort_keys=True) for env in batches}) == 1
    transcript.text("msg_done", "ok")
    run(transcript, environ)
    turns = turn_traces(emet)
    assert len(turns) > 1 and len({json.dumps(graph(env), sort_keys=True) for env in turns}) == 1


def test_a_run_says_what_it_is_and_who_launched_it(transcript, environ, emet):
    prompt = launching_turn(transcript)
    path = transcript.finished_subagent("a1", "toolu_agent", "Find it", "found it", "general-purpose", spawnDepth=1)
    hook(transcript, environ, path, "a1", "found it")
    (sent,) = agent_traces(emet)
    key = re.sub(r"^agent-a1-", "", sent["trace_id"])
    assert graph(sent) == {
        "trace_role": "agent_run",
        "initiator": "agent",
        "agent": {"id": "a1", "name": "general-purpose", "run_id": key, "run_index": 0, "depth": 1},
        "links": [launch(prompt["uuid"])],
    }
    root_span = next(span for span in sent["spans"] if span["kind"] == "agent")
    assert root_span["attributes"]["gen_ai.agent.id"] == root_span["attributes"]["claude_code.agent_id"] == "a1"


def test_a_run_whose_launching_call_is_not_in_the_file_names_the_call_only(transcript, environ, emet):
    transcript.prompt("research it")
    path = transcript.finished_subagent("a1", "toolu_lost", spawnDepth=1)
    hook(transcript, environ, path, "a1", "found it")
    (sent,) = agent_traces(emet)
    assert sent["links"] == [{"kind": "launched_by", "tool_call_id": "toolu_lost"}]


def test_a_nested_run_is_launched_by_the_outer_run(transcript, environ, emet):
    launching_turn(transcript)
    outer = transcript.subagent("a1", "toolu_agent", spawnDepth=1)
    transcript.agent_prompt(outer, "Ask a helper")
    transcript.tool_use("msg_o1", "toolu_inner", "Agent", {"prompt": "echo"}, path=outer, isSidechain=True)
    inner = transcript.finished_subagent("a2", "toolu_inner", "echo", "nested answer", spawnDepth=2, parentAgentId="a1")
    transcript.tool_result("toolu_inner", "nested answer", path=outer, isSidechain=True)
    transcript.text("msg_o2", "The helper said: nested answer", path=outer, isSidechain=True)
    hook(transcript, environ, inner, "a2", "nested answer")
    hook(transcript, environ, outer, "a1", "The helper said: nested answer")
    nested, parent = agent_traces(emet)
    assert nested["agent"]["parent_agent_id"] == "a1" and nested["agent"]["depth"] == 2
    assert nested["links"] == [
        {
            "kind": "launched_by",
            "trace_id": parent["trace_id"],
            "agent_id": "a1",
            "tool_call_id": "toolu_inner",
            "span_id": "tool.toolu_inner",
        }
    ]
    assert "parent_agent_id" not in parent["agent"] and parent["links"][0]["kind"] == "launched_by" and "agent_id" not in parent["links"][0]


def nested_pair(transcript, environ):
    launching_turn(transcript)
    outer = transcript.subagent("a1", "toolu_agent", spawnDepth=1)
    transcript.agent_prompt(outer, "Ask a helper")
    transcript.tool_use("msg_o1", "toolu_inner", "Agent", {"prompt": "echo"}, path=outer, isSidechain=True)
    inner = transcript.finished_subagent("a2", "toolu_inner", "echo", "nested answer", spawnDepth=2, parentAgentId="a1")
    transcript.tool_result("toolu_inner", "nested answer", path=outer, isSidechain=True)
    transcript.text("msg_o2", "The helper said: nested answer", path=outer, isSidechain=True)
    return outer, inner


def test_a_forgotten_outer_run_was_sent_so_a_link_to_it_still_names_its_trace(transcript, environ, emet, monkeypatch):
    monkeypatch.setattr(commands, "MAX_TRACKED_AGENTS", 1)
    outer, inner = nested_pair(transcript, environ)
    hook(transcript, environ, outer, "a1", "The helper said: nested answer")
    parent = next(env for env in agent_traces(emet) if env["trace_id"].startswith("agent-a1-"))
    # Only one subagent is remembered, so the outer one is forgotten
    assert list(commands.agent_runs(json.loads(agents_state_file(environ).read_text(encoding="utf-8")))) == ["a2"]
    transcript.agent_prompt(inner, "again", isMeta=True, origin={"kind": "coordinator"})
    transcript.text("msg_again", "second answer", path=inner, isSidechain=True, agentId="a2")
    hook(transcript, environ, inner, "a2", "second answer")
    again = agent_traces(emet)[-1]
    assert again["links"] and all(link.get("trace_id") for link in again["links"] if link["kind"] == "launched_by")
    assert any(link.get("trace_id") == parent["trace_id"] for link in again["links"])


def test_a_run_launched_by_an_outer_run_that_was_never_sent_names_the_agent_but_no_trace(transcript, environ):
    outer, inner = nested_pair(transcript, environ)
    _, turns = reader.split_turns(reader.read_entries(transcript.path, 0)[0])
    meta = agents.meta_of(inner)
    (nested,) = agents.runs_of(inner, meta, reader.read_subagent(transcript.path, inner)[0])
    (parent,) = agents.runs_of(outer, agents.meta_of(outer), reader.read_subagent(transcript.path, outer)[0])
    sent = agents.run_links(transcript.path, nested, turns, parent.started - 1)
    assert sent[0]["trace_id"] == parent.trace_id and sent[0]["span_id"] == "tool.toolu_inner"
    for cutoff in (parent.started, parent.started + 1):
        (unsent,) = agents.run_links(transcript.path, nested, turns, cutoff)
        assert unsent == {"kind": "launched_by", "agent_id": "a1", "tool_call_id": "toolu_inner"}
    assert agents.run_links(transcript.path, nested, turns) == sent, "no cutoff means every run was sent"


def test_a_resume_by_a_run_that_was_never_sent_names_the_agent_but_no_trace(transcript, environ):
    launching_turn(transcript)
    path = transcript.finished_subagent("a1", "toolu_agent", answer="first answer", spawnDepth=1)
    sender = transcript.subagent("a2", "toolu_b", spawnDepth=1)
    transcript.agent_prompt(sender, "Ask the first agent again")
    transcript.tool_use("msg_s", "toolu_send", "SendMessage", {"to": "a1", "message": "check again"}, path=sender, isSidechain=True)
    transcript.tool_result("toolu_send", "{}", path=sender, isSidechain=True, tool_use_result={"success": True, "resumedAgentId": "a1"})
    transcript.text("msg_s2", "asked", path=sender, isSidechain=True)
    transcript.agent_prompt(path, "The coordinator sent a message while you were working:\ncheck again")
    transcript.text("msg_again", "second answer", path=path, isSidechain=True, agentId="a1")
    _, turns = reader.split_turns(reader.read_entries(transcript.path, 0)[0])
    runs = agents.runs_of(path, agents.meta_of(path), reader.read_subagent(transcript.path, path)[0])
    again = next(item for item in runs if item.index == 1)
    (parent,) = agents.runs_of(sender, agents.meta_of(sender), reader.read_subagent(transcript.path, sender)[0])
    (sent,) = agents.run_links(transcript.path, again, turns, parent.started - 1)
    assert (sent["kind"], sent["trace_id"], sent["agent_id"]) == ("resumed_by", parent.trace_id, "a2")
    (unsent,) = agents.run_links(transcript.path, again, turns, parent.started)
    assert unsent == {"kind": "resumed_by", "agent_id": "a2", "tool_call_id": "toolu_send"}


def test_a_nested_run_sent_after_a_switch_out_of_metadata_mode_names_no_trace_of_the_outer_run_that_was_not_sent(
    transcript, environ, emet, clock
):
    outer, inner = nested_pair(transcript, environ)
    (nested,) = agents.runs_of(inner, agents.meta_of(inner), reader.read_subagent(transcript.path, inner)[0])
    (parent,) = agents.runs_of(outer, agents.meta_of(outer), reader.read_subagent(transcript.path, outer)[0])
    assert parent.started < nested.started
    environ["CLAUDE_PLUGIN_OPTION_CAPTURE_MODE"] = "metadata"
    run(transcript, environ)
    # The first run after the switch sets the time before which no run is sent: between the two
    environ["CLAUDE_PLUGIN_OPTION_CAPTURE_MODE"] = "sanitized"
    clock.now = (parent.started + nested.started) / 2
    hook(transcript, environ, inner, "a2", "nested answer")
    hook(transcript, environ, outer, "a1", "The helper said: nested answer")
    (sent,) = agent_traces(emet)
    assert sent["agent"]["id"] == "a2"
    assert sent["links"] == [{"kind": "launched_by", "agent_id": "a1", "tool_call_id": "toolu_inner"}]


def resumed_agent(transcript, environ, message="check again", result=True):
    """A turn launches a subagent, which answers; a later turn resumes it with SendMessage."""
    first = launching_turn(transcript)
    path = transcript.finished_subagent("a1", "toolu_agent", answer="first answer", spawnDepth=1)
    hook(transcript, environ, path, "a1", "first answer")
    transcript.text("msg_1b", "waiting")
    resuming = transcript.prompt("ask it again")
    transcript.tool_use("msg_2", "toolu_send", "SendMessage", {"to": "a1", "message": message})
    if result:
        transcript.tool_result("toolu_send", "{}", tool_use_result={"success": True, "resumedAgentId": "a1"})
    transcript.agent_prompt(path, f"The coordinator sent a message while you were working:\n{message}")
    transcript.text("msg_again", "second answer", path=path, isSidechain=True, agentId="a1")
    hook(transcript, environ, path, "a1", "second answer")
    return first, resuming


def test_a_resumed_run_is_resumed_by_the_message_that_resumed_it(transcript, environ, emet):
    first, resuming = resumed_agent(transcript, environ)
    original, again = agent_traces(emet)
    assert original["agent"]["run_index"] == 0 and again["agent"]["run_index"] == 1
    assert original["links"][0] == {
        "kind": "launched_by",
        "trace_id": first["uuid"],
        "tool_call_id": "toolu_agent",
        "span_id": "tool.toolu_agent",
    }
    # One parent link only: the server keeps one launched_by or resumed_by for a trace
    assert again["links"] == [
        {"kind": "resumed_by", "trace_id": resuming["uuid"], "tool_call_id": "toolu_send", "span_id": "tool.toolu_send"}
    ]


def test_a_resumed_run_with_no_message_found_for_sure_keeps_the_launch(transcript, environ, emet):
    first, _ = resumed_agent(transcript, environ)
    path = transcript.folder / "subagents" / "agent-a1.jsonl"
    transcript.agent_prompt(path, "Something else wrote this: unrelated")
    transcript.text("msg_third", "third answer", path=path, isSidechain=True, agentId="a1")
    hook(transcript, environ, path, "a1", "third answer")
    third = agent_traces(emet)[2]
    assert third["agent"]["run_index"] == 2
    assert third["links"] == [launch(first["uuid"])]


def test_a_resume_written_as_a_meta_message_from_the_coordinator_is_a_run_too(transcript, environ, emet):
    launching_turn(transcript)
    path = transcript.finished_subagent("a1", "toolu_agent", answer="first answer", spawnDepth=1)
    hook(transcript, environ, path, "a1", "first answer")
    resuming = transcript.prompt("ask it again")
    transcript.tool_use("msg_2", "toolu_send", "SendMessage", {"to": "a1", "message": "check again"})
    transcript.tool_result("toolu_send", "{}", tool_use_result={"success": True, "resumedAgentId": "a1"})
    prompt = "The coordinator sent a message while you were working:\ncheck again\n\nAddress this before continuing."
    transcript.agent_prompt(path, prompt, isMeta=True, origin={"kind": "coordinator"})
    transcript.text("msg_again", "second answer", path=path, isSidechain=True, agentId="a1")
    hook(transcript, environ, path, "a1", "second answer")
    original, again = agent_traces(emet)
    assert again["agent"]["run_index"] == 1 and again["links"][0]["trace_id"] == resuming["uuid"]
    assert final_text_of(again) == "second answer" and final_text_of(original) == "first answer"


def final_text_of(env):
    (final,) = [span for span in env["spans"] if span.get("is_final_output")]
    return final["payload"]["output_messages"][0]["parts"][0]["content"]


def test_a_message_found_by_its_result_alone_still_resumes_the_run(transcript, environ, emet):
    first = launching_turn(transcript)
    path = transcript.finished_subagent("a1", "toolu_agent", answer="first answer", spawnDepth=1)
    hook(transcript, environ, path, "a1", "first answer")
    resuming = transcript.prompt("ask it by name")
    transcript.tool_use("msg_2", "toolu_send", "SendMessage", {"to": "helper", "message": "check again"})
    transcript.tool_result("toolu_send", "{}", tool_use_result={"success": True, "resumedAgentId": "a1"})
    transcript.agent_prompt(path, "The coordinator sent a message while you were working:\ncheck again")
    transcript.text("msg_again", "second answer", path=path, isSidechain=True, agentId="a1")
    hook(transcript, environ, path, "a1", "second answer")
    assert agent_traces(emet)[1]["links"][0]["trace_id"] == resuming["uuid"] != first["uuid"]


def test_a_message_sent_to_another_agent_does_not_resume_this_one(transcript, environ, emet):
    first = launching_turn(transcript)
    path = transcript.finished_subagent("a1", "toolu_agent", answer="first answer", spawnDepth=1)
    hook(transcript, environ, path, "a1", "first answer")
    transcript.prompt("ask someone else")
    transcript.tool_use("msg_2", "toolu_send", "SendMessage", {"to": "a9", "message": "check again"})
    transcript.tool_result("toolu_send", "{}", tool_use_result={"success": True, "resumedAgentId": "a9"})
    transcript.agent_prompt(path, "The coordinator sent a message while you were working:\ncheck again")
    transcript.text("msg_again", "second answer", path=path, isSidechain=True, agentId="a1")
    hook(transcript, environ, path, "a1", "second answer")
    assert agent_traces(emet)[1]["links"] == [launch(first["uuid"])]


def background_agent(transcript, environ, emet):
    launching = launching_turn(transcript)
    transcript.text("msg_wait", "It runs in the background")
    path = transcript.finished_subagent("a1", "toolu_agent", answer="all done", spawnDepth=1)
    hook(transcript, environ, path, "a1", "all done")
    return launching, path


def test_a_notification_turn_delivers_the_run_it_relays(transcript, environ, emet):
    launching, _ = background_agent(transcript, environ, emet)
    notice = transcript.notice(notice_text("a1", "toolu_agent"))
    transcript.text("msg_relay", "The agent said all done")
    run(transcript, environ)
    (agent,) = agent_traces(emet)
    relay = next(env for env in turn_traces(emet) if env["trace_id"] == notice["uuid"])
    assert relay["initiator"] == "notification" and relay["trace_role"] == "turn"
    assert relay["links"] == [{"kind": "delivers", "trace_id": agent["trace_id"], "agent_id": "a1"}]
    assert next(env for env in turn_traces(emet) if env["trace_id"] == launching["uuid"])["initiator"] == "person"
    assert "links" not in next(env for env in turn_traces(emet) if env["trace_id"] == launching["uuid"])


def test_a_notification_that_names_no_run_for_sure_sends_no_link(transcript, environ, emet):
    background_agent(transcript, environ, emet)
    for task, call in (("a1", "toolu_other"), ("a-unknown", "toolu_agent"), ("a1", "")):
        transcript.notice(notice_text(task, call))
        transcript.text(f"msg_{task}{call}", "ok")
    run(transcript, environ)
    relays = [env for env in turn_traces(emet) if env["initiator"] == "notification"]
    assert len(relays) == 3 and not [env for env in relays if "links" in env]


def test_a_prompt_that_quotes_a_notification_delivers_nothing(transcript, environ, emet):
    background_agent(transcript, environ, emet)
    transcript.prompt(notice_text("a1", "toolu_agent"), "typed")
    transcript.text("msg_quote", "ok")
    run(transcript, environ)
    assert all("links" not in env for env in turn_traces(emet))


def test_a_notification_before_the_run_ended_delivers_nothing(transcript, environ, emet):
    launching_turn(transcript)
    transcript.text("msg_wait", "waiting")
    transcript.notice(notice_text("a1", "toolu_agent"))
    transcript.text("msg_early", "ok")
    path = transcript.finished_subagent("a1", "toolu_agent", answer="late", spawnDepth=1)
    hook(transcript, environ, path, "a1", "late")
    run(transcript, environ)
    assert all("links" not in env for env in turn_traces(emet))


def test_the_notification_of_a_resumed_run_names_the_run_the_message_started(transcript, environ, emet):
    resumed_agent(transcript, environ)
    transcript.text("msg_2b", "asked")
    transcript.notice(notice_text("a1", "toolu_send", "second answer"))
    transcript.text("msg_relay", "It said second answer")
    transcript.notice(notice_text("a1", "toolu_agent", "first answer"))
    transcript.text("msg_relay2", "old news")
    run(transcript, environ)
    original, again = agent_traces(emet)
    second, third = [env for env in turn_traces(emet) if env["initiator"] == "notification"]
    assert second["links"] == [{"kind": "delivers", "trace_id": again["trace_id"], "agent_id": "a1"}]
    # The first call's run ended before this notice too, and is the one that call started
    assert third["links"] == [{"kind": "delivers", "trace_id": original["trace_id"], "agent_id": "a1"}]


def test_a_notice_naming_an_earlier_call_than_the_one_that_resumed_the_run_delivers_nothing(transcript, environ, emet):
    launching_turn(transcript)
    path = transcript.finished_subagent("a1", "toolu_agent", answer="first answer", spawnDepth=1)
    hook(transcript, environ, path, "a1", "first answer")
    for number in (1, 2):
        transcript.prompt(f"ask it again, time {number}")
        transcript.tool_use(f"msg_s{number}", f"toolu_send{number}", "SendMessage", {"to": "a1", "message": "check again"})
        transcript.tool_result(f"toolu_send{number}", "{}", tool_use_result={"success": True, "resumedAgentId": "a1"})
    transcript.agent_prompt(path, "The coordinator sent a message while you were working:\ncheck again")
    transcript.text("msg_again", "second answer", path=path, isSidechain=True, agentId="a1")
    hook(transcript, environ, path, "a1", "second answer")
    transcript.notice(notice_text("a1", "toolu_send1", "second answer"))
    transcript.text("msg_relay1", "ok")
    transcript.notice(notice_text("a1", "toolu_send2", "second answer"))
    transcript.text("msg_relay2", "ok")
    run(transcript, environ)
    _, again = agent_traces(emet)
    first, second = [env for env in turn_traces(emet) if env["initiator"] == "notification"]
    assert again["links"][0]["tool_call_id"] == "toolu_send2"
    assert "links" not in first, "the run was resumed by the second call, not the first"
    assert second["links"] == [{"kind": "delivers", "trace_id": again["trace_id"], "agent_id": "a1"}]


def test_one_notice_relaying_two_runs_delivers_both(transcript, environ, emet):
    background_agent(transcript, environ, emet)
    other = transcript.finished_subagent("a2", "toolu_b", answer="also done", spawnDepth=1)
    hook(transcript, environ, other, "a2", "also done")
    transcript.notice(notice_text("a1", "toolu_agent") + "\n" + notice_text("a2", "toolu_b"))
    transcript.text("msg_relay", "both")
    run(transcript, environ)
    relay = next(env for env in turn_traces(emet) if env["initiator"] == "notification")
    assert [link["agent_id"] for link in relay["links"]] == ["a1", "a2"] and {link["kind"] for link in relay["links"]} == {"delivers"}


def test_metadata_mode_sends_no_delivers_link_since_no_run_trace_is_sent(transcript, environ, emet):
    environ["CLAUDE_PLUGIN_OPTION_CAPTURE_MODE"] = "metadata"
    background_agent(transcript, environ, emet)
    transcript.notice(notice_text("a1", "toolu_agent"))
    transcript.text("msg_relay", "ok")
    run(transcript, environ)
    assert [env["initiator"] for env in emet.envelopes] == ["person", "notification"] and all("links" not in env for env in emet.envelopes)


def test_a_notice_that_cannot_be_read_still_sends_the_turn(transcript, environ, emet, monkeypatch):
    background_agent(transcript, environ, emet)

    def broken(*args):
        raise ValueError("boom")

    monkeypatch.setattr(agents, "deliveries", broken)
    transcript.notice(notice_text("a1", "toolu_agent"))
    transcript.text("msg_relay", "ok")
    run(transcript, environ)
    relay = next(env for env in turn_traces(emet) if env["initiator"] == "notification")
    assert "links" not in relay


def test_a_run_whose_links_cannot_be_read_is_still_sent(transcript, environ, emet, monkeypatch):
    def broken(*args):
        raise ValueError("boom")

    monkeypatch.setattr(agents, "run_links", broken)
    launching_turn(transcript)
    path = transcript.finished_subagent("a1", "toolu_agent")
    hook(transcript, environ, path, "a1", "found it")
    (sent,) = agent_traces(emet)
    assert sent["trace_role"] == "agent_run" and "links" not in sent


def test_notified_reads_only_a_system_notice():
    text = "\n".join([notice_text("a1", "toolu_x"), notice_text("a1", "toolu_x"), notice_text("b2", "toolu_y")])
    notice = {"type": "user", "promptSource": "system", "turnOrigin": "task_notification", "message": {"content": text}}
    assert reader.notified(notice) == [("a1", "toolu_x"), ("b2", "toolu_y")]
    assert reader.notified({**notice, "promptSource": "typed"}) == []
    assert reader.notified({**notice, "turnOrigin": "human"}) == []
    assert reader.notified({**notice, "message": {"content": "<task-notification>\n<task-id>a b</task-id>"}}) == []


def test_a_short_message_found_inside_a_longer_prompt_does_not_resume_the_run(transcript, environ, emet):
    first = launching_turn(transcript)
    path = transcript.finished_subagent("a1", "toolu_agent", answer="first answer", spawnDepth=1)
    hook(transcript, environ, path, "a1", "first answer")
    transcript.prompt("ask it again")
    transcript.tool_use("msg_2", "toolu_send", "SendMessage", {"to": "a1", "message": "continue"})
    transcript.tool_result("toolu_send", "{}", tool_use_result={"success": True, "resumedAgentId": "a1"})
    transcript.agent_prompt(path, "The coordinator sent a message while you were working:\nplease continue with the plan")
    transcript.text("msg_again", "second answer", path=path, isSidechain=True, agentId="a1")
    hook(transcript, environ, path, "a1", "second answer")
    assert agent_traces(emet)[1]["links"] == [launch(first["uuid"])]


def test_a_resume_result_in_an_entry_with_several_results_belongs_to_none_of_them(transcript, environ, emet):
    first = launching_turn(transcript)
    path = transcript.finished_subagent("a1", "toolu_agent", answer="first answer", spawnDepth=1)
    hook(transcript, environ, path, "a1", "first answer")
    transcript.prompt("ask it by name")
    transcript.tool_use("msg_2", "toolu_send", "SendMessage", {"to": "helper", "message": "check again"})
    parts = [{"type": "tool_result", "tool_use_id": call, "content": "{}"} for call in ("toolu_send", "toolu_other")]
    transcript.write({"type": "user", "message": {"role": "user", "content": parts}, "toolUseResult": {"resumedAgentId": "a1"}})
    transcript.agent_prompt(path, "The coordinator sent a message while you were working:\ncheck again")
    transcript.text("msg_again", "second answer", path=path, isSidechain=True, agentId="a1")
    hook(transcript, environ, path, "a1", "second answer")
    assert agent_traces(emet)[1]["links"] == [launch(first["uuid"])]


def test_a_message_and_a_run_with_the_same_time_are_not_taken_for_cause_and_effect(transcript, environ, emet):
    first = launching_turn(transcript)
    path = transcript.finished_subagent("a1", "toolu_agent", answer="first answer", spawnDepth=1)
    hook(transcript, environ, path, "a1", "first answer")
    transcript.prompt("ask it again")
    at = "2026-10-20T11:00:00.000Z"
    transcript.tool_use("msg_2", "toolu_send", "SendMessage", {"to": "a1", "message": "check again"}, timestamp=at)
    transcript.tool_result("toolu_send", "{}", tool_use_result={"success": True, "resumedAgentId": "a1"})
    transcript.agent_prompt(path, "The coordinator sent a message while you were working:\ncheck again", timestamp=at)
    transcript.text("msg_again", "second answer", path=path, isSidechain=True, agentId="a1", timestamp="2026-10-20T11:00:05.000Z")
    hook(transcript, environ, path, "a1", "second answer")
    assert agent_traces(emet)[1]["links"] == [launch(first["uuid"])]


def test_a_notice_and_a_run_end_with_the_same_time_deliver_nothing(transcript, environ, emet):
    launching_turn(transcript)
    path = transcript.subagent("a1", "toolu_agent", spawnDepth=1)
    transcript.agent_prompt(path, "dig")
    answer = transcript.text("msg_a1_answer", "all done", path=path, isSidechain=True, agentId="a1")
    hook(transcript, environ, path, "a1", "all done")
    transcript.notice(notice_text("a1", "toolu_agent"), timestamp=answer["timestamp"])
    transcript.text("msg_relay", "ok")
    run(transcript, environ)
    assert all("links" not in env for env in turn_traces(emet))


def test_a_notice_after_a_switch_out_of_metadata_mode_delivers_no_run_that_was_never_sent(transcript, environ, emet):
    environ["CLAUDE_PLUGIN_OPTION_CAPTURE_MODE"] = "metadata"
    background_agent(transcript, environ, emet)
    environ["CLAUDE_PLUGIN_OPTION_CAPTURE_MODE"] = "full"
    transcript.notice(notice_text("a1", "toolu_agent"))
    transcript.text("msg_relay", "ok")
    run(transcript, environ)
    assert agent_traces(emet) == [] and all("links" not in env for env in emet.envelopes)


def test_two_messages_with_the_same_text_and_time_resume_nothing_for_sure(transcript, environ, emet):
    first = launching_turn(transcript)
    path = transcript.finished_subagent("a1", "toolu_agent", answer="first answer", spawnDepth=1)
    hook(transcript, environ, path, "a1", "first answer")
    at = "2026-10-20T11:00:00.000Z"
    for index in (1, 2):
        transcript.prompt("ask it again")
        transcript.tool_use(f"msg_s{index}", f"toolu_s{index}", "SendMessage", {"to": "a1", "message": "check again"}, timestamp=at)
        transcript.tool_result(f"toolu_s{index}", "{}", tool_use_result={"success": True, "resumedAgentId": "a1"})
    prompt = "The coordinator sent a message while you were working:\ncheck again"
    transcript.agent_prompt(path, prompt, timestamp="2026-10-20T11:00:01.000Z")
    transcript.text("msg_again", "second answer", path=path, isSidechain=True, agentId="a1", timestamp="2026-10-20T11:00:05.000Z")
    hook(transcript, environ, path, "a1", "second answer")
    assert agent_traces(emet)[1]["links"] == [launch(first["uuid"])]


def test_blanks_at_the_end_of_a_message_do_not_hide_the_resume():
    assert agents.carries("The coordinator sent a message:\ncheck again \n\nAddress this first.", "check again")
    assert not agents.carries("please check again", "check again")


def test_notices_of_other_tasks_do_not_use_up_the_links_of_a_turn(transcript, environ, emet):
    background_agent(transcript, environ, emet)
    others = [notice_text(f"b{index}", f"toolu_b{index}") for index in range(20)]
    notice = transcript.notice("\n".join([*others, notice_text("a1", "toolu_agent")]))
    transcript.text("msg_relay", "ok")
    run(transcript, environ)
    relay = next(env for env in turn_traces(emet) if env["trace_id"] == notice["uuid"])
    assert [item["agent_id"] for item in relay["links"]] == ["a1"]


def test_a_turn_never_has_more_links_than_one_batch_may_hold(transcript, environ, emet):
    launching_turn(transcript)
    for index in range(agents.LINKS_MAX + 2):
        path = transcript.finished_subagent(f"a{index}", f"toolu_{index}", answer="done", spawnDepth=1)
        hook(transcript, environ, path, f"a{index}", "done")
    notice = transcript.notice("\n".join(notice_text(f"a{index}", f"toolu_{index}") for index in range(agents.LINKS_MAX + 2)))
    transcript.text("msg_relay", "ok")
    run(transcript, environ)
    relay = next(env for env in turn_traces(emet) if env["trace_id"] == notice["uuid"])
    assert len(relay["links"]) == agents.LINKS_MAX
