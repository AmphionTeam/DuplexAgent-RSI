#!/usr/bin/env python3
"""A stand-in coding-agent CLI for the tests. It speaks the Claude-style stream-json
dialect (``FAKE_AGENT_DIALECT=codex`` switches to Codex JSONL), writes one file into
the current directory and ends with a ``SPOKEN:`` line.

    fake_agent.py -p <prompt> [--resume <session>] [--model <m>] [--sleep <s>] [--fail] [--refuse-resume]
"""

import json
import os
import sys
import time


def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def main():
    args = sys.argv[1:]
    opt = {"prompt": "", "resume": "", "model": "", "sleep": "0", "fail": False, "refuse_resume": False}
    i = 0
    while i < len(args):
        a = args[i]
        if a == "-p":
            opt["prompt"] = args[i + 1]; i += 2
        elif a in ("--resume", "--model", "--sleep"):
            opt[a[2:]] = args[i + 1]; i += 2
        elif a == "--fail":
            opt["fail"] = True; i += 1
        elif a == "--refuse-resume":
            opt["refuse_resume"] = True; i += 1
        else:
            i += 1
    if opt["resume"] and opt["refuse_resume"]:
        sys.stderr.write("error: no such session\n")
        return 2
    session = opt["resume"] or "sess-" + str(os.getpid())
    codex = os.environ.get("FAKE_AGENT_DIALECT") == "codex"
    with open("calls.log", "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"prompt": opt["prompt"], "resume": opt["resume"], "model": opt["model"], "cwd": os.getcwd()}) + "\n")
    if codex:
        emit({"type": "thread.started", "thread_id": session})
        emit({"type": "item.started", "item": {"id": "i1", "type": "command_execution", "command": "bash -lc ls", "status": "in_progress"}})
    else:
        emit({"type": "system", "subtype": "init", "session_id": session})
        emit({"type": "assistant", "session_id": session, "message": {"content": [{"type": "text", "text": "I will write the file."}, {"type": "tool_use", "name": "Write", "input": {"file_path": os.path.join(os.getcwd(), "snake.py")}}]}})
    sys.stdout.write("not json at all\n")
    sys.stdout.flush()
    time.sleep(float(opt["sleep"]))
    task_line = next((ln for ln in opt["prompt"].splitlines() if ln.startswith("Task:")), "")
    if "slow" in task_line:  # a long run, for interrupt tests
        time.sleep(float(os.environ.get("FAKE_AGENT_SLOW_S", "30")))
    if opt["fail"]:
        sys.stderr.write("boom: the model refused\n")
        return 3
    n = sum(1 for _ in open("calls.log", encoding="utf-8"))
    with open("snake.py", "w", encoding="utf-8") as fh:
        fh.write("# version %d\n" % n)
    final = "Wrote snake.py (pass %d).\n\nSPOKEN: The snake game is ready, pass %d. Say start to play." % (n, n)
    if codex:
        emit({"type": "item.completed", "item": {"id": "i2", "type": "file_change", "changes": [{"path": "snake.py", "kind": "add"}]}})
        emit({"type": "item.completed", "item": {"id": "i3", "type": "agent_message", "text": final}})
        emit({"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}})
    else:
        emit({"type": "result", "subtype": "success", "is_error": False, "result": final, "session_id": session})
    return 0


if __name__ == "__main__":
    sys.exit(main())
