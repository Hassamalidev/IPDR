"""Second opinion: result comparison, and the agree / disagree / failed flows with a fake model."""
from ipdr import agent, compare
from ipdr.agent import Answer
from ipdr.db import QueryResult
from ipdr.llm import LLMConfig, ToolCall, Turn

CFG = LLMConfig(provider="ollama", model="m", base_url="http://x/v1")
RANGE = {"first": "2026-10-11 09:41:00", "last": "2026-11-10 09:40:59", "last_full_day": "2026-11-09"}


def R(cols, rows):
    return QueryResult([{"name": c, "type": "String"} for c in cols], rows, 0.1, 1, 1)


# ---- compare ----------------------------------------------------------------------------------------------------

def test_same_value_in_other_units_and_rounding_agrees():
    assert compare.agree(R(["users"], [[243]]), R(["n"], [[243]]))[0]
    assert compare.agree(R(["volume_gb"], [[1183.93]]), R(["bytes"], [[1183934433277]]))[0]
    assert compare.agree(R(["share_pct"], [[3.81]]), R(["share"], [[0.038079]]))[0]
    assert compare.agree(R(["pct"], [[1.3]]), R(["pct"], [[1.2857814]]))[0]


def test_different_counts_disagree():
    ok, why = compare.agree(R(["users"], [[240]]), R(["users"], [[243]]))
    assert not ok and why == "one gave 240, the other 243"
    assert not compare.agree(R(["v"], [[1748]]), R(["v"], [[1515]]))[0]


def test_one_total_against_a_list_disagrees():
    ok, why = compare.agree(R(["users"], [[118748]]), R(["day", "users"], [["2026-11-03", 1], ["2026-11-04", 2]]))
    assert not ok and "row" in why


def test_rankings_compare_names_then_numbers():
    a = R(["city", "users"], [["Islamabad", 24293], ["Lahore", 23629], ["Karachi", 16487]])
    b = R(["client_location", "users", "connections"],
          [["Islamabad Pakistan", 24293, 9], ["Lahore Pakistan", 23629, 8], ["Karachi Pakistan", 16487, 7]])
    assert compare.agree(a, b)[0]
    c = R(["cid", "mb"], [["780716", 1084.56], ["387250", 924.87]])
    d = R(["cid", "lac", "bytes"], [["780716", "58857", 1084563241], ["235610", "22972", 994621682]])
    ok, why = compare.agree(c, d)
    assert not ok and "different rows" in why
    e = R(["app", "users"], [["TikTok", 10], ["Facebook", 9]])
    f = R(["app", "users"], [["TikTok", 12], ["Facebook", 9]])
    assert compare.agree(e, f)[1] == "same rows, different numbers"


# ---- flow ---------------------------------------------------------------------------------------------------------

def first_answer(rows):
    return Answer(plan={"understood": "u1", "sql": "SELECT 1", "explanation": ""}, sql="SELECT 1",
                  result=R(["users"], rows), steps=["Reading the question"], usage={"turns": 2})


def test_agreeing_second_query_marks_the_answer_checked(monkeypatch):
    seen = {}

    def fake_answer(q, turns, cfg, rng, step, cancel=None, extra_note="", **kw):
        seen["note"] = extra_note
        return Answer(plan={"understood": "u2", "sql": "SELECT 2"}, sql="SELECT 2", result=R(["n"], [[243]]),
                      usage={"turns": 3})

    monkeypatch.setattr(agent, "_answer", fake_answer)
    steps = []
    out = agent._second_opinion(first_answer([[243]]), "how many users crossed 500 MB yesterday", [], CFG, RANGE,
                                steps.append, None)
    assert out.plan["verification"]["status"] == "agreed"
    assert "independent" in seen["note"] and out.usage["turns"] == 5
    assert steps[-1] == "Second query agrees: same result"


def _then(*answers):
    """_answer gives these one after the other: the second query, then the third (an exception is raised)."""
    left = list(answers)

    def give(*a, **k):
        x = left.pop(0)
        if isinstance(x, Exception):
            raise x
        return x
    return give


def test_a_third_query_settles_a_disagreement(monkeypatch):
    second = Answer(plan={"understood": "per person", "sql": "S2"}, sql="S2", result=R(["users"], [[243]]), usage={})
    third = Answer(plan={"sql": "S3"}, sql="S3", result=R(["n"], [[243]]), usage={})
    monkeypatch.setattr(agent, "_answer", _then(second, third))
    monkeypatch.setattr(agent.llm, "open_session", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no judge")))
    steps = []
    out = agent._second_opinion(first_answer([[240]]), "how many users crossed 500 MB yesterday", [], CFG, RANGE,
                                steps.append, None)
    assert out.result.rows == [[243]] and out.plan["verification"]["choice"] == "B"
    assert "third" in out.plan["verification"]["reason"] and "Writing a third query to settle it" in steps


def test_disagreement_is_judged_and_reported(monkeypatch):
    monkeypatch.setattr(agent, "_answer", _then(
        Answer(plan={"understood": "per person", "sql": "SELECT count() FROM (SELECT ... HAVING ...)"}, sql="S2",
               result=R(["users"], [[243]]), usage={}),
        Answer(plan={"sql": "S3"}, sql="S3", result=R(["n"], [[7]]), usage={})))

    class Judge:
        def send(self):
            return Turn(text="", tool_calls=[ToolCall("1", "choose_answer",
                                                      {"choice": "B", "reason": "the limit is on each person's total"})])

        def add_user(self, t):
            pass

    monkeypatch.setattr(agent.llm, "open_session", lambda *a, **k: Judge())
    out = agent._second_opinion(first_answer([[240]]), "how many users crossed 500 MB yesterday", [], CFG, RANGE,
                                lambda t: None, None)
    assert out.result.rows == [[243]]
    v = out.plan["verification"]
    assert v["status"] == "disagreed" and v["choice"] == "B" and "each person's total" in v["note"]
    assert v["other_sql"] == "SELECT 1"
    assert out.steps[-1].startswith("Using the second query")


def test_undecided_judge_keeps_the_first_and_warns(monkeypatch):
    monkeypatch.setattr(agent, "_answer", _then(Answer(plan={"sql": "S2"}, sql="S2", result=R(["users"], [[1]]), usage={}),
                                                agent.AgentError("the third failed")))

    class Silent:
        def send(self):
            return Turn(text="hmm")

        def add_user(self, t):
            pass

    monkeypatch.setattr(agent.llm, "open_session", lambda *a, **k: Silent())
    out = agent._second_opinion(first_answer([[240]]), "how many users crossed 500 MB", [], CFG, RANGE,
                                lambda t: None, None)
    assert out.result.rows == [[240]] and out.plan["verification"]["status"] == "disagreed"
    assert "could not be decided" in out.plan["verification"]["note"]


def test_failed_second_query_keeps_the_answer(monkeypatch):
    def boom(*a, **k):
        raise agent.AgentError("no")

    monkeypatch.setattr(agent, "_answer", boom)
    out = agent._second_opinion(first_answer([[240]]), "how many users crossed 500 MB", [], CFG, RANGE,
                                lambda t: None, None)
    assert out.result.rows == [[240]] and out.plan["verification"]["status"] == "not_checked"


def test_only_risky_shapes_get_a_second_opinion(monkeypatch):
    import dataclasses
    monkeypatch.setattr(agent, "settings", dataclasses.replace(agent.settings, second_opinion="auto"))
    assert agent.second_opinion_wanted("how many users crossed 500 MB yesterday", CFG)
    assert agent.second_opinion_wanted("what share of data was youtube", CFG)
    assert agent.second_opinion_wanted("people who used netflix but not spotify", CFG)
    assert not agent.second_opinion_wanted("top apps in karachi yesterday", CFG)
    assert not agent.second_opinion_wanted("daily youtube users in lahore last week", CFG)


def test_warmup_only_for_self_hosted_default(monkeypatch):
    import dataclasses
    from ipdr import warmup
    monkeypatch.setattr(warmup, "settings", dataclasses.replace(warmup.settings, default_provider="anthropic",
                                                                default_base_url=""))
    assert not warmup.enabled() and warmup.warm("test") == {}
    monkeypatch.setattr(warmup, "settings", dataclasses.replace(warmup.settings, default_provider="ollama",
                                                                default_base_url="http://x/v1"))
    assert warmup.enabled()
