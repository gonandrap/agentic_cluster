"""Transcript usage (design 3.4 "Usage"; step 6: repeated message ids, `<synthetic>` entries)"""

import json

from cluster import transcript


def user(text):
    return {"type": "user", "message": {"role": "user", "content": text}}


def tool_result():
    return {"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "toolu_1", "content": "ok"}]}}


def assistant(mid, *, input=0, output=0, read=0, write=0, blocks=1, model="claude-opus-5-5"):
    """One API call written as the real transcript does: a line per content block, each
    repeating the id and the same usage"""
    usage = {"input_tokens": input, "output_tokens": output, "cache_read_input_tokens": read,
             "cache_creation_input_tokens": write}
    return [{"type": "assistant", "message": {"id": mid, "model": model, "role": "assistant",
                                              "content": [{"type": "text", "text": "."}],
                                              "usage": usage}} for _ in range(blocks)]


def write(path, *entries):
    with open(path, "a") as f:
        for e in entries:
            for line in e if isinstance(e, list) else [e]:
                f.write(json.dumps(line) + "\n")


def test_repeated_message_ids_count_once_and_synthetic_entries_not_at_all(tmp_path):
    path = tmp_path / "t.jsonl"
    write(path, user("start"),
          assistant("m1", input=2, write=6640, output=10, blocks=3),
          tool_result(),
          assistant("m2", input=1, read=6640, write=320, output=40, blocks=2),
          assistant("m-syn", model="<synthetic>", blocks=1))
    u = transcript.usage(path)
    assert u.api_calls == 2
    assert u.totals() == {"input": 3, "output": 50, "cache_read": 6640, "cache_write": 6960,
                          "api_calls": 2}
    assert u.start_context == 6642 and len(u.turns) == 1
    assert u.context_now == 1 + 6640 + 320 + 40


def test_api_error_entries_are_not_calls(tmp_path):
    path = tmp_path / "t.jsonl"
    err = assistant("m-err", model="<synthetic>")[0] | {"isApiErrorMessage": True}
    write(path, user("go"), err)
    assert transcript.usage(path).api_calls == 0


def test_wakes_are_turns_and_reading_is_incremental(tmp_path):
    path = tmp_path / "t.jsonl"
    write(path, user("start"), assistant("a", input=2, write=6640),
          assistant("b", input=1, read=6640, write=320))
    first = transcript.usage(path)
    assert first.last_wake is not None
    assert first.start_context == 6642 and first.last_wake.api_calls == 2
    write(path, user("<task-notification><status>completed</status></task-notification>"),
          assistant("c", input=4, read=6965, write=420, blocks=2),
          user("Stop hook feedback:\nno"),  # continues the same turn
          assistant("d", input=1, read=7389))
    later = transcript.usage(path, first.offset)
    assert later.from_offset == first.offset and later.start_context is None
    assert [t.started_by for t in later.turns] == ["notification"]
    wake = later.last_wake
    assert wake is not None
    assert (wake.api_calls, wake.first_call_reads, wake.last_call_reads) == (2, 7389, 7390)
    assert transcript.usage(path, later.offset).api_calls == 0


def test_lines_before_the_first_prompt_continue_an_earlier_turn(tmp_path):
    path = tmp_path / "t.jsonl"
    write(path, user("start"), assistant("a", input=1))
    offset = transcript.usage(path).offset
    write(path, assistant("b", input=2), user("Continue from where you left off. Note: this "
          "session was automatically restarted after its process exited unexpectedly; ..."),
          assistant("c", input=3))
    u = transcript.usage(path, offset)
    assert [(t.started_by, t.api_calls) for t in u.turns] == [("continued", 1), ("restart", 1)]


def test_a_partial_last_line_waits_and_a_missing_file_is_empty(tmp_path):
    path = tmp_path / "t.jsonl"
    write(path, user("start"), assistant("a", input=1))
    with open(path, "a") as f:
        f.write('{"type": "assistant", "mess')
    u = transcript.usage(path)
    assert u.api_calls == 1 and u.offset < path.stat().st_size
    assert transcript.usage(tmp_path / "none.jsonl", 10).api_calls == 0


def test_a_rewritten_shorter_file_is_read_from_the_start(tmp_path):
    path = tmp_path / "t.jsonl"
    write(path, user("start"), assistant("a", input=5))
    u = transcript.usage(path, 10_000)
    assert u.from_offset == 0 and u.start_context == 5
