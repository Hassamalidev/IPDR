"""Three independently written queries per question, settled by vote."""
import threading
import time

import pytest

from ipdr import agent
from ipdr.agent import Answer
from ipdr.db import QueryResult


def res(rows, cols=("value",)):
    return QueryResult([{"name": c} for c in cols], rows, len(rows), 1, 1)


def ans(sql, rows, cols=("value",)):
    return Answer(plan={"status": "ok", "sql": sql, "understood": sql, "title": sql, "chart": {}}, sql=sql,
                  result=res(rows, cols), steps=["Reading the question"], usage={"input": 10, "output": 1})


def script(monkeypatch, by_brief: dict, delays: dict | None = None, seen: list | None = None):
    """by_brief: attempt index -> Answer or Exception (attempt i uses ATTEMPT_BRIEFS[i])."""
    def fake(question, turns, cfg, data_range, step, cancel=None, extra_note="", turn_limit=None, **kw):
        i = agent.ATTEMPT_BRIEFS.index(extra_note)
        if seen is not None:
            seen.append(i)
        end = time.time() + (delays or {}).get(i, 0)
        while time.time() < end:
            if cancel is not None and cancel.is_set():
                raise agent.Cancelled()
            time.sleep(0.01)
        out = by_brief[i]
        if isinstance(out, Exception):
            raise out
        return out
    monkeypatch.setattr(agent, "_answer", fake)


def vote(n=3, cancel=None):
    steps = []
    out = agent._vote("q", [], None, {}, steps.append, cancel, n)
    return out, steps


def test_two_that_agree_win_and_the_third_is_stopped(monkeypatch):
    script(monkeypatch, {0: ans("A", [[1463.95]]), 1: ans("B", [[1463.95]]), 2: ans("C", [[298120.71]])},
           delays={2: 5})
    started = time.time()
    out, steps = vote()
    assert out.plan["sql"] == "A" and out.plan["verification"]["status"] == "agreed"
    assert time.time() - started < 2, "the third attempt was waited for although two already agreed"
    assert out.usage["input"] == 20


def test_the_majority_beats_the_first_attempt(monkeypatch):
    # attempt 1 sums packets; attempts 2 and 3 count connections
    script(monkeypatch, {0: ans("A pkt", [[298120.71]]), 1: ans("B", [[1463.95]]), 2: ans("C", [[1463.95]])})
    out, _ = vote()
    assert out.plan["sql"] == "B" and out.result.rows == [[1463.95]]


def test_units_do_not_count_as_disagreement(monkeypatch):
    script(monkeypatch, {0: ans("A", [[1.5]], ("gb",)), 1: ans("B", [[1500.0]], ("mb",)), 2: ans("C", [[9.0]])})
    out, _ = vote()
    assert out.plan["sql"] == "A"


def test_no_majority_rule_breakers_lose(monkeypatch):
    script(monkeypatch, {0: ans("A", [[1954.7]], ("share_pct",)), 1: ans("B", [[100.0]], ("share_pct",)),
                         2: ans("C", [[11.75]], ("share_pct",))})
    monkeypatch.setattr(agent, "sql_issues", lambda q, sql, turns=None: [])
    judged = []
    monkeypatch.setattr(agent, "_judge", lambda q, a, b, cfg, why: (judged.append((a.plan["sql"], b.plan["sql"])) or ("A", "fits")))
    out = agent._vote("what percentage of jazz users used tiktok", [], None, {}, lambda s: None, None, 3)
    # A is impossible (above 100%), so the judge only chooses between B and C
    assert judged == [("B", "C")] and out.plan["sql"] == "B"
    assert out.plan["verification"]["status"] == "disagreed"


def test_failed_attempts_do_not_stop_the_vote(monkeypatch):
    script(monkeypatch, {0: RuntimeError("model timeout"), 1: ans("B", [[7]]), 2: ans("C", [[7]])})
    out, _ = vote()
    assert out.plan["sql"] == "B" and out.plan["verification"]["status"] == "agreed"


def test_one_result_only_is_marked_not_checked(monkeypatch):
    clar = Answer(plan={"status": "clarify", "message": "which city?"}, steps=[], usage={})
    script(monkeypatch, {0: ans("A", [[7]]), 1: clar, 2: RuntimeError("x")})
    out, _ = vote()
    assert out.plan["sql"] == "A" and out.plan["verification"]["status"] == "not_checked"


def test_no_results_returns_the_first_attempts_reply(monkeypatch):
    clar = Answer(plan={"status": "clarify", "message": "which city?"}, steps=[], usage={})
    other = Answer(plan={"status": "cannot_answer", "message": "no"}, steps=[], usage={})
    script(monkeypatch, {0: clar, 1: other, 2: other})
    out, _ = vote()
    assert out.plan["status"] == "clarify"


def test_stop_button_stops_every_attempt(monkeypatch):
    script(monkeypatch, {i: ans(str(i), [[i]]) for i in range(3)}, delays={0: 5, 1: 5, 2: 5})
    cancel = threading.Event()
    threading.Timer(0.3, cancel.set).start()
    started = time.time()
    with pytest.raises(agent.Cancelled):
        vote(cancel=cancel)
    assert time.time() - started < 2


def test_each_attempt_gets_its_own_brief(monkeypatch):
    seen = []
    script(monkeypatch, {i: ans(str(i), [[i]]) for i in range(3)}, seen=seen)
    vote()
    assert sorted(seen) == [0, 1, 2] and len(set(agent.ATTEMPT_BRIEFS)) == 3


def test_slow_attempts_are_not_waited_for_forever(monkeypatch):
    monkeypatch.setattr(agent, "VOTE_WAIT_SECONDS", 0.3)
    script(monkeypatch, {0: ans("A", [[1]]), 1: ans("B", [[2]]), 2: ans("C", [[3]])}, delays={1: 10, 2: 10})
    started = time.time()
    out, _ = vote()
    assert out.plan["sql"] == "A" and out.plan["verification"]["status"] == "not_checked"
    assert time.time() - started < 3


def test_extra_attempts_get_fewer_rounds(monkeypatch):
    limits = {}

    def fake(question, turns, cfg, data_range, step, cancel=None, extra_note="", turn_limit=None, **kw):
        limits[agent.ATTEMPT_BRIEFS.index(extra_note)] = turn_limit
        return ans("x", [[1]])
    monkeypatch.setattr(agent, "_answer", fake)
    vote()
    assert limits[0] is None and limits[1] == limits[2] == agent.EXTRA_ATTEMPT_TURNS


def test_nested_counts_and_metric_names_are_repaired():
    assert agent._fix_nested_count("SELECT sum(count()) / u FROM t") == "SELECT count() / u FROM t"
    assert agent._fix_nested_count("SELECT sumIf(count(), position(subscriber_id, '_') = 0) / u FROM t") == \
        "SELECT countIf(position(subscriber_id, '_') = 0) / u FROM t"
    out = agent.fix_metrics_prefix("SELECT round(count() / metrics.users, 2) AS avg FROM t")
    assert " AS users" not in out and "uniqExactIf(" in out
    assert agent.fix_metrics_prefix("SELECT metrics.users FROM t").startswith("SELECT uniqExactIf(")
    assert " AS users" in agent.fix_metrics_prefix("SELECT metrics.users FROM t")
