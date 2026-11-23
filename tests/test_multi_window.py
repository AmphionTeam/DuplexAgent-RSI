"""Several agent windows at once: names, the status board, targeting and holds."""

from __future__ import annotations

from pathlib import Path

from duplexagent.backends.agents.windows import WindowRegistry, label_of
from test_agent_windows import calls_in, fake_backend, run_until


def test_windows_are_named_by_what_they_make_and_by_spoken_number(tmp_path):
    assert label_of("你能开一个新的窗口吗？做一个2048小游戏。") == "2048小游戏"
    assert label_of("在2048这个小窗口里面加一个需求，做俄罗斯方块小游戏。") == "俄罗斯方块小游戏"
    assert label_of("build a slow snake game") == "slow snake game"
    # a vague first object gives way to the named one; the question about a thing is not its name
    assert label_of("帮我写一份小代码，做一个俄罗斯方块小游戏") == "俄罗斯方块小游戏"
    assert label_of("帮我查一下PhD 的算法原理课程应该怎么学") == "PhD 的算法原理课程"
    reg = WindowRegistry(tmp_path / "w.json")
    for _ in range(3):
        reg.open(agent="a", workspace=tmp_path)
    said = {t: (w.n if (w := reg.by_number(t)) else None) for t in ("停掉窗口2", "2号窗口怎么样", "第三个窗口", "window two", "开一个窗口", "two windows", "在2048窗口加俄罗斯方块", "窗口一直没反应")}
    assert said == {"停掉窗口2": 2, "2号窗口怎么样": 2, "第三个窗口": 3, "window two": 2, "开一个窗口": None, "two windows": None, "在2048窗口加俄罗斯方块": None, "窗口一直没反应": None}


async def two_running_windows(rig_factory, tmp_path, **answers):
    backend, agent = fake_backend(tmp_path)
    rig = await rig_factory(answers={"route": "agent", "window": "new", "control": "aside", "preempt": "aside", **answers}, backend=backend)
    await rig.say("build a slow snake game")
    await rig.call("spawn_task", objective="build a slow snake game")
    snake = rig.ledger.latest()
    assert await run_until(rig, lambda: agent.windows.get(1) is not None and agent.windows.get(1).state == "running")
    await rig.say("open a new window and build a slow 2048 game")
    await rig.call("spawn_task", objective="build a slow 2048 game", window="new")
    game = rig.ledger.latest()
    assert game.task_id != snake.task_id
    assert await run_until(rig, lambda: agent.windows.get(2) is not None and agent.windows.get(2).state == "running")
    return rig, agent, snake, game


async def test_status_board_names_every_window_and_the_spoken_number_wins(rig_factory, tmp_path):
    rig, agent, snake, game = await two_running_windows(rig_factory, tmp_path)
    # one status call shows both windows with number and topic, the asked one first
    await rig.say("how is the snake game going")
    await rig.call("task_status", task_id=snake.task_id)
    reply = rig.sent("handoff_result", origin="hold")[-1].payload
    assert reply["task_id"] == snake.task_id and reply["window"] == "window 1 (slow snake game)"
    board = reply["board"]
    assert board[0].get("asked") and board[0]["window"] == "window 1 (slow snake game)"
    assert {r["window"] for r in board} == {"window 1 (slow snake game)", "window 2 (slow 2048 game)"} and all(r["state"] == "working" for r in board)
    # the model passes window 1's id, the user said window 2: window 2 stops, window 1 keeps going
    await rig.say("stop window 2")
    await rig.call("cancel_task", task_id=snake.task_id)
    assert rig.ledger.get(game.task_id).status == "cancelled" and rig.ledger.get(snake.task_id).active
    assert "cancel_window_named_in_speech" in rig.rows("module", "decision")[-1]["repairs"]
    # what the judgments are shown names the window of each task
    task_lines = [r for r in rig.transport.calls if "[window 1 (slow snake game)]" in str(r)]
    assert task_lines or rig.decisions("intake.named") == []


async def test_a_cancel_naming_one_window_leaves_the_other(rig_factory, tmp_path):
    rig, agent, snake, game = await two_running_windows(rig_factory, tmp_path)
    await rig.say("stop the 2048 one")
    await rig.call("cancel_task")
    assert rig.ledger.get(game.task_id).status == "cancelled" and rig.ledger.get(snake.task_id).active
    named = rig.transport.calls[-1]
    assert "[window 2 (slow 2048 game)]" in str(named["questions"]) or "[window 2 (slow 2048 game)]" in named["state"]


async def test_a_change_of_mind_guessed_without_a_call_keeps_a_windows_work(rig_factory, tmp_path):
    """"Add Tetris in the 2048 window" read as dropping the snake game: the snake window's
    work is held for a moment, then kept, because no call stopped it."""
    rig, agent, snake, game = await two_running_windows(rig_factory, tmp_path, preempt="replace", named="latest")
    await rig.say("forget the snake, I want a chess game instead")
    assert {r["task_id"] for r in rig.rows("task", "delivery_held")} == {snake.task_id}  # only the one it names
    await rig.advance(5000)
    assert rig.ledger.get(snake.task_id).active and rig.ledger.get(game.task_id).active
    released = rig.rows("task", "hold_released")
    assert released and released[-1]["reason"] == "agent_window_kept" and not rig.rows("task", "replace_nudged")


async def test_a_change_for_a_window_the_frontend_never_handed_on_is_asked_for(rig_factory, tmp_path):
    """Measured: the voice said "好，让窗口 2 的 2048 加上新需求" and called nothing."""
    rig, agent, snake, game = await two_running_windows(rig_factory, tmp_path, preempt="refine", named="latest", idle="request")
    await rig.say("in the 2048 one, add a high score")
    assert {r["task_id"] for r in rig.rows("task", "delivery_held")} >= {game.task_id}
    await rig.advance(9000)
    nudged = rig.rows("task", "refine_nudged")
    assert nudged and nudged[-1]["window"] == "window 2 (slow 2048 game)"
    sent = rig.sent("request_response", origin="hold")[-1]
    assert "window 2 (slow 2048 game)" in sent.instructions and "refine_task" in sent.instructions


async def test_no_nudge_once_the_user_has_gone_on_or_named_no_window(rig_factory, tmp_path):
    """Measured: a nudge for words the user had already moved past made the voice say
    "我查一下" twice; one for "我想让后台的Agent来做" pinned a change on window 4."""
    rig, agent, snake, game = await two_running_windows(rig_factory, tmp_path, preempt="refine", named="latest", idle="request")
    await rig.say("in the 2048 one, add a high score")
    await rig.say("and how is the snake doing")
    await rig.call("task_status", task_id=snake.task_id)
    await rig.advance(9000)
    assert not rig.rows("task", "refine_nudged") and rig.rows("task", "nudge_skipped")
    rig2, _, _, _ = await two_running_windows(rig_factory, tmp_path / "b", preempt="refine", named="latest", idle="request")
    await rig2.say("I want it done by the agent")
    await rig2.advance(9000)
    assert not rig2.rows("task", "refine_nudged")


async def test_an_unnamed_follow_up_picks_among_several_windows(rig_factory, tmp_path):
    backend, agent = fake_backend(tmp_path)
    rig = await rig_factory(answers={"route": "agent", "window": "new", "window_pick": "window1"}, backend=backend)
    for objective in ("write a snake game", "write a todo page"):
        await rig.say(objective)
        await rig.call("spawn_task", objective=objective, **({"window": "new"} if "todo" in objective else {}))
        rec = rig.ledger.latest()
        assert await run_until(rig, lambda: rec.status == "delivered")
    assert len(agent.windows.windows) == 2
    await rig.say("add a pause button to the snake game")
    await rig.call("spawn_task", objective="add a pause button to the snake game")
    rec = rig.ledger.latest()
    assert await run_until(rig, lambda: rec.status == "delivered")
    row = rig.decisions("worker.window_pick")[-1]
    assert row["value"] == "window1" and "window2" in row["options"]
    assert len(calls_in(Path(agent.windows.get(1).workspace))) == 2 and len(agent.windows.windows) == 2
