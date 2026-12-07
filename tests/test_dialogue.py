"""A message is read in its conversation, and drafts are shown while an answer is still being checked."""
import dataclasses
import json
import threading
import time

import pytest
from fastapi.testclient import TestClient

from ipdr import agent, context, dialogue, lean, main, store
from ipdr.agent import Answer
from ipdr.db import QueryResult
from ipdr.llm import LLMConfig, LLMError, Turn
from tests.test_agent_loop import RANGE

LOCAL = LLMConfig(provider="ollama", model="m", base_url="http://x/v1")
CLAUDE = LLMConfig(provider="anthropic", model="claude-opus-5-5", api_key="k")


def user(text):
    return {"role": "user", "kind": "question", "content": text}


def result(understood, cols, rows, sql="SELECT 1 FROM wms_dist.ntc_ssl_log", **data):
    return {"role": "assistant", "kind": "result", "content": understood,
            "data": {"understood": understood, "title": understood, "sql": sql, "assumptions": [],
                     "result": {"columns": [{"name": c} for c in cols], "rows": rows, "row_count": len(rows)}, **data}}


USERS = result("Top 5 TikTok users in Karachi on 1 Nov 2026 by data volume", ["subscriber_id", "volume_mb"],
               [[f"92300000000{i}", 100 - i] for i in range(5)])
TURNS = [user("top 5 tiktok users in karachi on 1 nov"), USERS]


class Session:
    def __init__(self, texts):
        self.texts, self.sent = list(texts), []

    def send(self):
        t = self.texts.pop(0)
        if isinstance(t, Exception):
            raise t
        if getattr(self, "on_text", None):
            self.on_text(t)
        return Turn(t, [], "end")

    def add_user(self, text):
        self.sent.append(text)

    def add_tool_results(self, results):
        self.sent += [r[1] for r in results]


@pytest.fixture
def ai(monkeypatch):
    """Each call to the AI gets the next text; opened[i] = (system, tools, user message)."""
    opened = []

    def use(*texts):
        shared = Session(texts)

        def open_session(cfg, system, tools, message):
            opened.append((system, tools, message))
            return shared
        monkeypatch.setattr(agent.llm, "open_session", open_session)
        return shared
    use.opened = opened
    return use


# ---- reading -------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("text, want", [
    ("ROWS: all\nQUESTION: Top 5 users with ISP", ("Top 5 users with ISP", "all", True)),
    ("**ROWS:** none\n**QUESTION:** Top apps in Lahore", ("Top apps in Lahore", "none", True)),
    ("ROWS: new\nQUESTION: Total data in Pakistan", ("Total data in Pakistan", "new", False)),
    ("QUESTION: Top apps in Lahore", ("Top apps in Lahore", "none", True)),
    ("I think you mean Lahore", None),
    ("QUESTION: SELECT count() FROM records", None),
])
def test_parse(text, want):
    assert dialogue.parse(text) == want


@pytest.mark.parametrize("spec, want", [("all", [0, 1, 2]), ("none", None), ("new", None), ("2", [1]), ("1,3", [0, 2]),
                                        ("1-2", [0, 1]), ("9", None), ("", None), ("rows 2 and 3", [1, 2])])
def test_picked_rows(spec, want):
    assert dialogue.picked_rows(spec, 3) == want


def test_read_gives_the_complete_question_and_the_rows(ai):
    ai("ROWS: all\nQUESTION: Top 5 TikTok users in Karachi on 1 Nov 2026 with data volume and ISP")
    talk = dialogue.read("also their isp", TURNS, LOCAL, RANGE, "SYSTEM")
    assert talk.related and talk.resolved and talk.question.endswith("and ISP")
    assert talk.refs[0]["column"] == "subscriber_id" and len(talk.refs[0]["values"]) == 5
    assert talk.names["LAST_ROWS"].startswith("subscriber_id IN ('923000000000'")
    system, tools, message = ai.opened[0]
    assert system == "SYSTEM" and tools == []          # the cached data guide is reused
    assert "LAST QUESTION: Top 5 TikTok users" in message and message.rstrip().endswith("TASK: RESTATE")
    assert dialogue.RULES not in message               # the rules are in the cached guide already


def test_other_providers_get_the_rules_in_the_message(ai):
    ai("ROWS: none\nQUESTION: Top 5 TikTok users in Lahore on 1 Nov 2026")
    talk = dialogue.read("and lahore?", TURNS, CLAUDE, RANGE, "SYSTEM")
    system, _, message = ai.opened[0]
    assert system != "SYSTEM" and dialogue.RULES in message and "Lahore" in talk.question


def test_new_subject_leaves_the_conversation_behind(ai):
    ai("ROWS: new\nQUESTION: How many users in Quetta yesterday?")
    talk = dialogue.read("how many users in quetta yesterday", TURNS, LOCAL, RANGE, "S")
    assert not talk.related and talk.turns == [] and talk.refs == []


def test_ai_failure_falls_back_to_the_message_itself(ai):
    ai(LLMError("down"))
    talk = dialogue.read("and lahore?", TURNS, LOCAL, RANGE, "S")
    assert not talk.resolved and talk.question == "and lahore?" and talk.turns == TURNS


def test_a_clicked_choice_is_not_read_again(ai):
    ai()
    turns = TURNS + [user("top apps"), {"role": "assistant", "kind": "clarify", "content": "Most by what?", "data": {
        "choices": [{"label": "By data", "question": "top apps by data volume"}]}}]
    talk = dialogue.read("Top apps by data volume", turns, LOCAL, RANGE, "S")
    assert talk.question == "Top apps by data volume" and not ai.opened


@pytest.mark.parametrize("typed, ai_wrote, want", [
    ("vpn users in isb yesterday", "How many VPN users in Islamabad on 2026-11-08?", "How many VPN users in Islamabad on 9 Nov 2026?"),
    ("vpn users in isb yesterday", "How many VPN users in Islamabad yesterday?", "How many VPN users in Islamabad yesterday?"),
    ("now for last week", "Top apps in Lahore from 1 Nov to 7 Nov 2026", "Top apps in Lahore from 3 Nov to 9 Nov 2026"),
    ("and lahore?", "Top apps in Lahore on 1 Nov 2026", "Top apps in Lahore on 1 Nov 2026"),
    ("on 5 nov instead", "Top apps in Lahore on 5 Nov 2026", "Top apps in Lahore on 5 Nov 2026"),
])
def test_relative_periods_are_worked_out_by_the_app(typed, ai_wrote, want):
    assert dialogue.own_period(typed, ai_wrote, RANGE) == want


@pytest.mark.parametrize("q, sql, has, has_not", [
    ("How much data did TikTok upload in Multan", "SELECT VOLUME_GB AS volume_gb FROM records WHERE DAYS('2026-11-09') AND c2s_byte_num > 0",
     "round(sum(c2s_byte_num) / 1e9, 2) AS upload_gb", "s2c_byte_num"),
    ("top 5 downloaders yesterday", "SELECT subscriber_id, VOLUME_MB AS volume_mb FROM records WHERE IDENTIFIED GROUP BY subscriber_id ORDER BY sum(BYTES) DESC",
     "ORDER BY sum(s2c_byte_num) DESC", "c2s_byte_num"),
])
def test_only_one_direction(q, sql, has, has_not):
    from ipdr import shorthand
    got = agent.fix_direction(q, shorthand.expand(sql))
    assert has in got and has_not not in got


@pytest.mark.parametrize("q, sql", [
    ("uploads and downloads of tiktok", "SELECT VOLUME_GB FROM records"), ("share of upload in all data", "SELECT sum(BYTES) FROM records"),
    ("total uploads", "SELECT UPLOAD_GB, VOLUME_GB FROM records"), ("data of tiktok", "SELECT VOLUME_GB FROM records"),
])
def test_direction_is_left_alone(q, sql):
    from ipdr import shorthand
    assert agent.fix_direction(q, shorthand.expand(sql)) is None


@pytest.mark.parametrize("group", ["users", "1", "USERS"])
def test_grouping_by_the_measure_is_undone(group):
    from ipdr import shorthand
    sql = shorthand.expand(f"SELECT USERS AS users FROM records WHERE DAYS('2026-11-09') GROUP BY {group}")
    assert "GROUP BY" not in agent.fix_group_by_measure(sql)
    keep = shorthand.expand("SELECT CITY AS city, USERS AS users FROM records WHERE DAYS('2026-11-09') GROUP BY city")
    assert agent.fix_group_by_measure(keep) is None


def test_first_question_needs_no_reading(ai):
    ai()
    assert dialogue.read("top apps", [user("hi")], LOCAL, RANGE, "S").resolved and not ai.opened


def test_conversation_marks_the_last_answer_and_keeps_older_ones_short():
    turns = []
    for i in range(6):
        turns += [user(f"question {i}"), result(f"Answer {i}", ["app", "users"], [["A", 1], ["B", 2]], sql=f"SELECT {i}")]
    text = "\n".join(dialogue.conversation(turns, sql=True))
    assert "[6] LAST Person: question 5" in text and text.count("LAST") == 1
    assert "SELECT 5" in text and "SELECT 4" not in text
    assert "Answered: Answer 0" in text and text.count("with columns") == dialogue.DETAILED


def test_rows_of_an_answer_pick_the_column_the_message_points_at():
    msg = result("x", ["isp", "subscriber_id", "volume_mb"], [["Nayatel Pvt Ltd", "923000000001", 5]], sql="SELECT client_asn AS isp, subscriber_id, 1 FROM t")
    assert context.row_references(msg, [0], "show their isp")[0]["column"] == "subscriber_id"
    assert context.row_references(msg, [0], "users of this isp")[0]["column"] == "client_asn"


# ---- answering -----------------------------------------------------------------------------------------------------

@pytest.fixture
def conversation_on(monkeypatch):
    on = dataclasses.replace(agent.settings, conversation="on")
    monkeypatch.setattr(agent, "settings", on)


@pytest.fixture
def database(monkeypatch):
    ran = []

    def cached(sql, **kw):
        ran.append(sql)
        return QueryResult([{"name": "subscriber_id", "type": "String"}, {"name": "volume_mb", "type": "Float64"},
                            {"name": "isp", "type": "String"}],
                           [["923000000000", 100.5, "Zong"], ["923000000001", 90.5, "Jazz"]], 0.1, 10, 10)
    monkeypatch.setattr(agent.db, "cached_query", cached)
    return ran


FOLLOW_SQL = """```sql
SELECT subscriber_id, VOLUME_MB AS volume_mb, LIST_OF(client_asn) AS isp
FROM records
WHERE DAYS('2026-11-01') AND LAST_ROWS AND APP('tiktok')
GROUP BY subscriber_id ORDER BY sum(BYTES) DESC LIMIT 5
```
TITLE: Top TikTok users with ISP
NOTE: Data of each user, with the ISP."""


def test_follow_up_end_to_end(ai, conversation_on, database):
    ai("ROWS: all\nQUESTION: Show the top 5 TikTok users in Karachi on 1 Nov 2026 with data volume and ISP", FOLLOW_SQL)
    steps = []
    ans = agent.answer("also their isp", TURNS, LOCAL, RANGE, steps.append)
    assert steps[0] == "Reading the conversation" and ans.result is not None
    assert "subscriber_id IN ('923000000000'" in ans.plan["sql"] and "'2026-11-02 00:00:00'" in ans.plan["sql"]
    assert "LAST_ROWS" not in ans.plan["sql"] and ans.plan["understood"].startswith("Show the top 5 TikTok users")
    message = ai.opened[1][2]
    assert "LAST_ROWS is the condition" in message and "<conversation>" in message


def test_unrelated_question_gets_no_old_context(ai, conversation_on, database):
    ai("ROWS: new\nQUESTION: Show the top 5 users in Lahore on 9 Nov 2026 by data",
       FOLLOW_SQL.replace("DAYS('2026-11-01') AND LAST_ROWS AND APP('tiktok')", "DAYS('2026-11-09') AND IN_CITY('Lahore') AND IDENTIFIED"))
    agent.answer("top 5 users in lahore on 9 nov by data", TURNS, LOCAL, RANGE, lambda t: None)
    assert "<conversation>" not in ai.opened[1][2] and "TikTok users" not in ai.opened[1][2].split("<question>")[-1]


def test_correction_rounds_use_the_short_form(ai, conversation_on, database, monkeypatch):
    s = ai("UNDERSTOOD: x\n```sql\nSELECT APP('zzzqqq') FROM records WHERE DAYS('2026-11-09')\n```\nTITLE: t", FOLLOW_SQL.replace(
        "LAST_ROWS", "IDENTIFIED"))
    ans = agent.answer("show the top 5 tiktok users on 1 nov with their isp", [], LOCAL, RANGE, lambda t: None)
    assert ans.result is not None and "no app of that name" in s.sent[0]
    assert "submit" not in s.sent[0] and "run_sql" not in s.sent[0]


def test_a_repeated_failing_query_starts_afresh(ai, monkeypatch):
    from ipdr.db import QueryError
    good = FOLLOW_SQL.replace("LAST_ROWS", "IDENTIFIED")
    bad = good.replace("LIMIT 5", "LIMIT 7")

    def cached(sql, **kw):
        if "LIMIT 7" in sql:
            raise QueryError("Column loc is not under aggregate function")
        return QueryResult([{"name": "subscriber_id", "type": "String"}, {"name": "volume_mb", "type": "Float64"},
                            {"name": "isp", "type": "String"}], [["923000000000", 100.5, "Zong"]], 0.1, 10, 10)
    monkeypatch.setattr(agent.db, "cached_query", cached)
    ai(bad, bad, good)
    ans = agent.answer("show the top 5 tiktok users on 1 nov with isp", [], LOCAL, RANGE, lambda t: None)
    assert ans.result is not None and len(ai.opened) == 2 and "<failed_before>" in ai.opened[1][2]


def test_a_query_that_never_works_gives_up_quickly(ai, monkeypatch):
    from ipdr.db import QueryError
    bad = FOLLOW_SQL.replace("LAST_ROWS", "IDENTIFIED")

    def cached(sql, **kw):
        raise QueryError("no")
    monkeypatch.setattr(agent.db, "cached_query", cached)
    s = ai(*[bad] * 12)
    with pytest.raises(agent.AgentError):
        agent.answer("show the top 5 tiktok users on 1 nov with isp", [], LOCAL, RANGE, lambda t: None)
    assert len(s.texts) >= 7


def test_sql_is_started_before_the_reply_ends(conversation_on, monkeypatch):
    begun = threading.Event()
    monkeypatch.setattr(agent.db, "cached_query", lambda sql, **kw: begun.set() or QueryResult(
        [{"name": "subscriber_id", "type": "String"}, {"name": "volume_mb", "type": "Float64"}], [["923000000000", 5.5]], 0.1, 1, 1))

    class Slow(Session):
        def send(self):
            t = self.texts.pop(0)
            self.on_text(t[:t.index("TITLE")])
            assert begun.wait(5), "the query did not start while the title was being written"
            return Turn(t, [], "end")

    s = Slow([FOLLOW_SQL.replace("LAST_ROWS", "IDENTIFIED")])
    monkeypatch.setattr(agent.llm, "open_session", lambda *a: s)
    assert agent.answer("show the top 5 tiktok users on 1 nov with isp", [], LOCAL, RANGE, lambda t: None).result


def test_a_rejected_result_is_never_shown_as_a_draft(ai, database, monkeypatch):
    monkeypatch.setattr(agent, "settings", dataclasses.replace(agent.settings, time_budget=0))
    monkeypatch.setattr(agent, "period_mismatch", lambda q, sql, rng: None)
    flags = iter(["Not accepted yet: wrong."])
    monkeypatch.setattr(agent, "place_mismatch", lambda q, sql: next(flags, None))
    good = FOLLOW_SQL.replace("LAST_ROWS", "IDENTIFIED")
    ai(good, good.replace("with ISP", "and their ISP"))
    drafts = []
    monkeypatch.setattr(agent.time, "monotonic", lambda: 1.0)  # no time passes: the last-resort stop stays out
    real = agent._answer

    def later(*a, **kw):
        kw["started"] = 0.9
        return real(*a, **kw)
    monkeypatch.setattr(agent, "settings", dataclasses.replace(agent.settings, time_budget=0.1))
    monkeypatch.setattr(agent, "_answer", later)
    ans = agent.answer("show the top 5 tiktok users on 1 nov with isp", [], LOCAL, RANGE, lambda t: None, preview=drafts.append)
    # The first result was sent back by a check: it is not shown while the AI corrects it (2026-12-02: a 100% share was).
    assert drafts == []
    assert ans.result is not None and (ans.plan.get("verification") or {}).get("status") != "draft"


def test_a_result_that_passed_every_check_is_shown_while_the_ai_checks_it_once_more(ai, database, monkeypatch):
    monkeypatch.setattr(agent, "settings", dataclasses.replace(agent.settings, time_budget=0, review_pass="on"))
    monkeypatch.setattr(agent, "period_mismatch", lambda q, sql, rng: None)
    good = FOLLOW_SQL.replace("LAST_ROWS", "IDENTIFIED")
    ai(good, "confirm_answer")
    drafts = []
    ans = agent.answer("show the top 5 tiktok users on 1 nov with isp", [], LOCAL, RANGE, lambda t: None, preview=drafts.append)
    assert len(drafts) == 1 and drafts[0].plan["verification"]["status"] == "draft" and drafts[0].result.rows
    assert ans.result is not None


def test_lean_only_for_self_hosted():
    assert lean.enabled(LOCAL) and not lean.enabled(CLAUDE)


# ---- the page's stream ---------------------------------------------------------------------------------------------

def _plan(title):
    return {"status": "ok", "title": title, "understood": title, "sql": "SELECT 1", "explanation": "", "assumptions": [],
            "chart": {"type": "table", "x": "", "y": "", "series": ""}, "message": "", "choices": []}


def _rows():
    return QueryResult([{"name": "n", "type": "UInt64"}], [[1]], 0.1, 1, 1)


def _stream(client, monkeypatch, fake):
    monkeypatch.setattr(main, "data_range", lambda: RANGE)
    monkeypatch.setattr(main.llm, "check_config", lambda cfg: None)
    monkeypatch.setattr(agent, "answer", fake)
    r = client.post("/api/chat", json={"question": "top apps in karachi"})
    return [json.loads(x) for x in r.text.splitlines() if x.strip()]


def test_draft_then_final_is_one_message(monkeypatch):
    def fake(q, turns, cfg, rng, step, cancel, preview=None):
        preview(agent._draft(Answer(plan=_plan("Draft title"), sql="SELECT 1", result=_rows()), "Checking."))
        return Answer(plan=_plan("Final title"), sql="SELECT 1", result=_rows())

    with TestClient(main.app) as c:
        events = _stream(c, monkeypatch, fake)
        kinds = [e["type"] for e in events]
        assert kinds.count("draft") == 1 and kinds[-1] == "message"
        draft, final = next(e for e in events if e["type"] == "draft"), events[-1]
        assert draft["message"]["id"] == final["message"]["id"] and final["message"]["data"]["title"] == "Final title"
        cid = events[0]["id"]
        saved = [m for m in store.get_conversation(cid)["messages"] if m["role"] == "assistant"]
        assert len(saved) == 1 and saved[0]["data"]["title"] == "Final title"


@pytest.mark.parametrize("error", [agent.Cancelled(), agent.AgentError("AI went away"), RuntimeError("boom")])
def test_a_draft_survives_a_stopped_or_failed_check(monkeypatch, error):
    def fake(q, turns, cfg, rng, step, cancel, preview=None):
        preview(agent._draft(Answer(plan=_plan("Draft title"), sql="SELECT 1", result=_rows()), "Checking."))
        raise error

    with TestClient(main.app) as c:
        events = _stream(c, monkeypatch, fake)
        last = events[-1]["message"]
        assert last["kind"] == "result" and last["data"]["verification"]["status"] == "not_checked"
        saved = [m for m in store.get_conversation(events[0]["id"])["messages"] if m["role"] == "assistant"]
        assert len(saved) == 1 and saved[0]["kind"] == "result"


def test_same_query_at_the_same_time_runs_once(monkeypatch):
    from ipdr.db import ClickHouse
    db, calls = ClickHouse(), []

    def query(sql, **kw):
        calls.append(sql)
        time.sleep(0.3)
        return _rows()
    monkeypatch.setattr(db, "query", query)
    sql = f"SELECT {time.time()}"
    out = []
    ts = [threading.Thread(target=lambda: out.append(db.cached_query(sql))) for _ in range(3)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(out) == 3 and len(calls) == 1


# ---- the right person (2026-12-01: "TXF23365423" was answered for row 1 of the last answer) --------------------------

LIST = result("Top 3 TikTok users in Islamabad from 11 Oct to 9 Nov 2026 by data volume", ["subscriber_id", "volume_mb"],
              [["923152697104", 583.8], ["TXF23365423", 400.0], ["923086873828", 300.0]],
              sql="SELECT subscriber_id FROM wms_dist.ntc_ssl_log WHERE start_time >= toUnixTimestamp('2026-10-11 00:00:00', "
                  "'Asia/Karachi') AND start_time < toUnixTimestamp('2026-11-10 00:00:00', 'Asia/Karachi')")
LIST_TURNS = [user("top 3 tiktok users in islamabad in the last 30 days"), LIST]


def test_a_named_person_beats_the_row_the_ai_picked(ai):
    ai('ROWS: 1\nQUESTION: What is the address and ISP of the user "TXF23365423"?')
    talk = dialogue.read('tell adress and isp of this user "TXF23365423"', LIST_TURNS, LOCAL, RANGE, "S")
    assert talk.refs == [] and "923152697104" not in talk.question
    assert "from 11 Oct to 9 Nov 2026" in talk.question       # the dates of the list, not the default week


def test_a_named_person_in_the_restated_question_counts_too(ai):
    ai('ROWS: 1\nQUESTION: Address of the user "TXF23365423" with data volume from 11 Oct to 9 Nov 2026')
    assert dialogue.read("also the data volume of this user", LIST_TURNS, LOCAL, RANGE, "S").refs == []


def test_a_picked_person_is_named_in_the_question(ai):
    ai("ROWS: 2\nQUESTION: What is the address of the second user of the last answer?")
    talk = dialogue.read("address of the second one", LIST_TURNS, LOCAL, RANGE, "S")
    assert talk.refs[0]["values"] == ["TXF23365423"] and "(subscriber TXF23365423)" in talk.question


WRONG = """```sql
SELECT subscriber_id, LIST_OF(loc) AS address FROM records
WHERE DAYS('2026-10-11', '2026-11-09') AND subscriber_id IN ('923152697104') GROUP BY subscriber_id
```
TITLE: Address"""


def test_a_query_about_somebody_else_is_never_shown(ai, conversation_on, monkeypatch):
    def cached(sql, **kw):
        who = "TXF23365423" if "TXF23365423" in sql else "923152697104"
        return QueryResult([{"name": "subscriber_id", "type": "String"}, {"name": "address", "type": "String"}],
                           [[who, "House 1"]], 0.1, 1, 1)
    monkeypatch.setattr(agent.db, "cached_query", cached)
    monkeypatch.setattr(agent, "settings", dataclasses.replace(agent.settings, time_budget=0.0001))
    s = ai('ROWS: 1\nQUESTION: What is the address of the user "TXF23365423"?', WRONG, WRONG.replace("923152697104", "TXF23365423"))
    drafts = []
    ans = agent.answer('address of this user "TXF23365423"', LIST_TURNS, LOCAL, RANGE, lambda t: None, preview=drafts.append)
    assert ans.result.rows == [["TXF23365423", "House 1"]] and "somebody else" in s.sent[0]
    assert all("923152697104" not in str(d.result.rows) for d in drafts)


def test_a_model_that_insists_on_somebody_else_gets_no_answer(ai, conversation_on, monkeypatch):
    monkeypatch.setattr(agent.db, "cached_query", lambda sql, **kw: QueryResult(
        [{"name": "subscriber_id", "type": "String"}, {"name": "address", "type": "String"}], [["923152697104", "x"]], 0.1, 1, 1))
    ai('ROWS: none\nQUESTION: What is the car colour of the user "TXF23365423"?', *[WRONG] * 14)
    with pytest.raises(agent.AgentError):
        agent.answer('car colour of "TXF23365423"', LIST_TURNS, LOCAL, RANGE, lambda t: None)


@pytest.mark.parametrize("typed, ai_wrote, want", [
    ("and in gujranwala", "How many people used Snapchat in Multan and in Gujranwala from 3 Nov to 9 Nov 2026?",
     "How many people used Snapchat in Gujranwala from 3 Nov to 9 Nov 2026?"),
    ("and lahore?", "Top 10 apps in Karachi and Lahore on 9 Nov 2026", "Top 10 apps in Lahore on 9 Nov 2026"),
    ("compare with lahore", "Top 10 apps in Karachi and Lahore", "Top 10 apps in Karachi and Lahore"),
    ("also lahore", "Top 10 apps in Karachi and Lahore", "Top 10 apps in Karachi and Lahore"),
    ("and lahore?", "Top 10 apps in Lahore on 9 Nov", "Top 10 apps in Lahore on 9 Nov"),
])
def test_another_city_replaces_the_last_one(typed, ai_wrote, want):
    assert dialogue.one_place(typed, ai_wrote) == want


def test_an_alias_does_not_hide_a_column():
    from ipdr import shorthand, sql_guard
    sql = shorthand.expand("SELECT subscriber_id, LIST_OF(loc) AS loc, LIST_OF(geo) AS geo, KM_FROM('TXF23365423') AS km FROM records "
                           "WHERE DAYS('2026-11-09') AND IDENTIFIED AND IN_CITY('Lahore') GROUP BY subscriber_id ORDER BY geo, km LIMIT 10")
    new = agent.fix_shadowing_alias(sql)
    assert "AS address" in new and "AS coordinates" in new and "AS km" in new and "ORDER BY coordinates, km" in new
    sql_guard.check(new)
    by_km = shorthand.expand("SELECT subscriber_id, LIST_OF(geo) AS geo FROM records WHERE DAYS('2026-11-09') GROUP BY subscriber_id "
                             "ORDER BY KM_FROM('TXF23365423') ASC LIMIT 10")
    new = agent.fix_shadowing_alias(by_km)
    assert "AS coordinates" in new and "anyIf(geo, geo != '')" in new.split("ORDER BY")[1] and "coordinates" not in new.split("ORDER BY")[1]
    sql_guard.check(new)
    fine = shorthand.expand("SELECT subscriber_id, LIST_OF(geo) AS coordinates FROM records WHERE DAYS('2026-11-09') GROUP BY subscriber_id")
    assert agent.fix_shadowing_alias(fine) is None


@pytest.mark.parametrize("typed, limited", [("which of them used tiktok the most", True), ("who among these is on zong", True),
                                            ("out of these columns keep two", False), ("only for these dates", False)])
def test_of_them_means_the_rows(ai, typed, limited):
    ai("ROWS: none\nQUESTION: Which of the 3 users of the last answer used TikTok the most from 11 Oct to 9 Nov 2026?")
    assert bool(dialogue.read(typed, LIST_TURNS, LOCAL, RANGE, "S").refs) == limited


def test_lists_of_people_keep_identified_people_before_running():
    from ipdr import shorthand
    def run(where, q="top 10 users"):
        return agent.fix_people_list(q, shorthand.expand(f"SELECT subscriber_id, VOLUME_MB AS v FROM records WHERE DAYS('2026-11-09'){where} "
                                                         "GROUP BY subscriber_id ORDER BY v DESC LIMIT 10"))
    assert "position(subscriber_id, '_') = 0" in run("") and "position(subscriber_id, '_') = 0" in run(" AND subscriber_id != 'A1'")
    for where in (" AND IDENTIFIED", " AND subscriber_id = 'A1'", " AND IN_CITY('Lahore')", " AND imei = '1'",
                  " AND IDENTIFIED AND subscriber_id != 'A1'"):
        assert run(where) is None, where
    assert run("", "top unidentified users") is None


def test_the_distance_is_shown():
    from ipdr import shorthand, sql_guard
    sql = shorthand.expand("SELECT subscriber_id, LIST_OF(loc) AS address FROM records WHERE DAYS('2026-11-09') AND IDENTIFIED "
                           "GROUP BY subscriber_id ORDER BY KM_FROM('TXF23365423') ASC, subscriber_id LIMIT 10")
    new = agent.fix_show_distance(sql)
    assert "AS km" in new and "ORDER BY km ASC, subscriber_id" in new and agent.fix_show_distance(new) is None
    sql_guard.check(new)


def test_most_is_not_ranked_by_distance():
    from ipdr import shorthand, sql_guard
    near = shorthand.expand("SELECT subscriber_id, VOLUME_MB AS volume_mb, KM_FROM('TXF23365423') AS km FROM records WHERE DAYS('2026-11-09') "
                            "AND IDENTIFIED AND APP('tiktok') GROUP BY subscriber_id ORDER BY km LIMIT 10")
    new = agent.fix_rank_not_distance("which of them used tiktok the most", near)
    assert "ORDER BY sum(c2s_byte_num + s2c_byte_num) DESC" in new
    sql_guard.check(new)
    assert agent.fix_rank_not_distance("the nearest 10 with the most data", near) is None
    assert agent.fix_rank_not_distance("list 10 more near him", near) is None
    assert agent.fix_rounded_order(near) is None or "greatCircleDistance" not in agent.fix_rounded_order(near).split("ORDER BY")[1]


def test_nearby_people():
    from ipdr import shorthand
    sql = shorthand.expand("SELECT subscriber_id, KM_FROM('TXF23365423') AS km FROM records WHERE DAYS('2026-11-09') AND IDENTIFIED "
                           "AND subscriber_id != 'TXF23365423' GROUP BY subscriber_id ORDER BY km LIMIT 10")
    assert "greatCircleDistance" in sql and agent.wrong_person('10 users near "TXF23365423"', sql) is None
    assert "KM_FROM('TXF23365423')" in shorthand.compress(sql)
    near = shorthand.expand("SELECT KM_FROM('0325-3047295') FROM records WHERE DAYS('2026-11-09')")
    assert "('03253047295')" in near and "923253047295" not in near
    with pytest.raises(shorthand.ShorthandError):
        shorthand.expand("SELECT KM_FROM('x')")


@pytest.mark.parametrize("q, about_one", [
    ("Which apps did the heaviest WhatsApp user in Lahore use most yesterday, by data?", True),
    ("what sites did the top tiktok user visit", True),
    ("at which hours was the biggest netflix user online", True),
    ("which apps does the first user use", True),
    ("For the heaviest Tiktok user in Quetta on 1 nov, what were their top apps by data?", True),
    ("what are the top netflix user's favourite websites", True),
    ("the heaviest youtube user in multan, which hours was he online", True),
    ("top 5 tiktok users and their address", False),
    ("Which 5 cities had the highest average data per user yesterday?", False),
    ("which apps have the highest data per user", False),
    ("which isp has the highest number of users", False),
    ("which city has the top user", True),
    ("top 10 whatsapp users in lahore", False),
    ("who is the heaviest whatsapp user in lahore", False),
    ("which apps do the heaviest users use", False),
])
def test_questions_about_the_top_person(q, about_one):
    assert agent.asks_about_top_person(q) == about_one
    if about_one:
        assert not agent.wants_subscriber_list(q)


def test_a_list_of_people_is_sent_back_for_a_question_about_one():
    from ipdr import shorthand
    q = "Which apps did the heaviest WhatsApp user in Lahore use most yesterday, by data?"
    wrong = shorthand.expand("SELECT subscriber_id, VOLUME_MB AS v FROM records WHERE DAYS('2026-11-09') AND IDENTIFIED AND "
                             "IN_CITY('Lahore') AND APP('whatsapp') GROUP BY subscriber_id ORDER BY sum(BYTES) DESC LIMIT 10")
    right = shorthand.expand("SELECT APP_NAME AS app, VOLUME_MB AS v FROM records WHERE DAYS('2026-11-09') AND subscriber_id = (SELECT "
                             "subscriber_id FROM records WHERE DAYS('2026-11-09') AND IN_CITY('Lahore') AND IDENTIFIED AND APP('whatsapp') "
                             "GROUP BY subscriber_id ORDER BY sum(BYTES) DESC LIMIT 1) GROUP BY app ORDER BY sum(BYTES) DESC")
    assert "ONE person" in agent.top_person_shape(q, wrong) and agent.top_person_shape(q, right) is None


def test_a_question_about_the_top_person_must_pick_the_person():
    from ipdr import shorthand
    q = "Which apps did the heaviest WhatsApp user in Lahore use most yesterday, by data?"
    everyone = shorthand.expand("SELECT APP_NAME AS app, VOLUME_GB AS v FROM records WHERE DAYS('2026-11-09') AND IN_CITY('Lahore') "
                                "AND APP('whatsapp') GROUP BY app ORDER BY sum(BYTES) DESC LIMIT 10")
    assert "ONE person" in agent.top_person_shape(q, everyone)
    named = shorthand.expand("SELECT APP_NAME AS app FROM records WHERE DAYS('2026-11-09') AND subscriber_id = '923001234567' GROUP BY app")
    assert agent.top_person_shape(q, named) is None


def test_the_top_person_is_picked_by_the_app_and_shown_with_everything():
    from ipdr import shorthand, sql_guard
    q = "What are the top websites of the heaviest Instagram user in Multan yesterday, by connections?"
    sql = shorthand.expand("SELECT requested_server AS website, count() AS connections FROM records WHERE DAYS('2026-11-09') AND "
                           "IN_CITY('Multan') AND APP('instagram') AND IDENTIFIED AND subscriber_id = (SELECT subscriber_id FROM records "
                           "WHERE DAYS('2026-11-09') AND IN_CITY('Multan') AND APP('instagram') AND IDENTIFIED GROUP BY subscriber_id "
                           "ORDER BY sum(BYTES) DESC LIMIT 1) GROUP BY website ORDER BY connections DESC LIMIT 10")
    new = agent.fix_top_person_outer(q, sql)
    outer, inner = new.split("subscriber_id = (", 1)
    assert "Instagram" not in outer and "Instagram" in inner
    sql_guard.check(new)
    assert agent.fix_top_person_outer("their instagram websites, of the heaviest instagram user", sql) is None
    sites = agent.fix_site_ranking(new)
    assert "requested_server != ''" in sites and agent.fix_site_ranking(sites) is None
    sql_guard.check(sites)


def test_a_share_inside_its_own_filter_is_sent_back():
    from ipdr import shorthand
    hundred = shorthand.expand("SELECT subscriber_id, round(100 * sumIf(BYTES, APP('youtube')) / sum(BYTES), 2) AS pct FROM records "
                               "WHERE DAYS('2026-11-09') AND IN_CITY('Lahore') AND IDENTIFIED AND APP('youtube') GROUP BY subscriber_id "
                               "ORDER BY sumIf(BYTES, APP('youtube')) DESC LIMIT 3")
    assert "100%" in agent.share_inside_its_filter(hundred)
    right = shorthand.expand("SELECT subscriber_id, round(100 * sumIf(BYTES, APP('youtube')) / sum(BYTES), 2) AS pct FROM records "
                             "WHERE DAYS('2026-11-09') AND IN_CITY('Lahore') AND subscriber_id IN (SELECT subscriber_id FROM records WHERE "
                             "DAYS('2026-11-09') AND IN_CITY('Lahore') AND IDENTIFIED AND APP('youtube') GROUP BY subscriber_id ORDER BY "
                             "sum(BYTES) DESC LIMIT 3) GROUP BY subscriber_id")
    assert agent.share_inside_its_filter(right) is None


def test_connections_named_as_people_are_counted_as_people():
    from ipdr import shorthand, sql_guard
    q = "How many people used a VPN on 5 november, and what share of all users is that?"
    sql = shorthand.expand("SELECT countIf(KIND('vpn_proxy')) AS vpn_users, round(100 * countIf(KIND('vpn_proxy')) / USERS, 2) AS share_pct "
                           "FROM records WHERE DAYS('2026-11-05')")
    new = agent.fix_people_counted_as_rows(q, sql)
    assert "countIf" not in new and new.count(
        "uniqExactIf(subscriber_id, position(subscriber_id, '_') = 0 AND ((app_category = 'Tunneling' AND app_label NOT IN") == 2
    sql_guard.check(new)
    conns = shorthand.expand("SELECT countIf(KIND('vpn_proxy')) AS vpn_connections FROM records WHERE DAYS('2026-11-05')")
    assert agent.fix_people_counted_as_rows(q, conns) is None
    assert agent.fix_people_counted_as_rows("how many vpn connections were there", sql) is None


def test_cities_by_average_need_enough_people_even_with_the_ais_own_having():
    from ipdr import shorthand, sql_guard
    q = "Which 3 cities had the highest average data per user on 5 november?"
    sql = shorthand.expand("SELECT CITY AS city, round(sumIf(BYTES, IDENTIFIED) / USERS / 1e6, 2) AS avg_mb_per_user FROM records "
                           "WHERE DAYS('2026-11-05') AND endsWith(loc, ' Pakistan') GROUP BY city HAVING city NOT IN ('Pakistan') "
                           "ORDER BY (sum(BYTES) / USERS / 1e6) DESC LIMIT 3")
    new = agent.fix_city_ranking(q, sql)
    assert "HAVING city NOT IN ('Pakistan') AND uniqExactIf(subscriber_id, position(subscriber_id, '_') = 0) >= 100" in new
    assert agent.fix_city_ranking(q, new) is None
    sql_guard.check(new)


def test_a_share_of_all_data_yesterday():
    q = "What share of all data in Karachi yesterday was used by Jazz users?"
    assert agent.question_period(q, RANGE)[1].isoformat() == "2026-11-09"
    one = QueryResult([{"name": "share_pct", "type": "Float64"}], [[12.33]], 0.1, 1, 1)
    assert agent.ranking_as_total(q, one) is None
    assert agent.ranking_as_total("which app is used the most by jazz users", one) is not None
    assert agent.question_period("total traffic in all data", RANGE)[0] != "no period"


# ---- unseen-question test 2026-12-02: checks that were too eager, and new ones -----------------------------------------

@pytest.mark.parametrize("q, people", [
    ("Count of connections from TELENOR subscribers in Abbottabad on 6th november", False),
    ("how many connections did stormfiber users make in Gujranwala", False),
    ("hyderabad users of instagram who never used imo on 6th november, how many?", True),
    ("how many people used tiktok yesterday", True),
])
def test_people_or_connections(q, people):
    assert agent.asks_people_count(q) == people


def test_checks_that_overrode_right_answers():
    one = QueryResult([{"name": "users", "type": "UInt64"}], [[412]], 0.1, 1, 1)
    many = QueryResult([{"name": "app", "type": "String"}, {"name": "users", "type": "UInt64"}], [["TikTok", 412], ["Facebook", 412]], 0.1, 1, 1)
    assert agent.total_as_list("Give me the 10 biggest apps by number of users in Abbottabad yesterday", many) is None
    assert not agent.wants_subscriber_list("share of sialkot users who used twitter last week")
    assert agent.question_period("How much of all data used in Sukkur on 6th november went to Snapchat (percent)?", RANGE) is None
    from ipdr import shorthand
    users = shorthand.expand("SELECT USERS AS users FROM records WHERE DAYS('2026-11-06') AND ISP('telenor')")
    assert "CONNECTIONS" in agent.connections_answered_as_people("Count of connections from TELENOR subscribers in Abbottabad", users)


def test_new_checks():
    from ipdr import shorthand
    q = "average data per twitter user in Quetta last week in MB"
    everyone = shorthand.expand("SELECT round(sumIf(BYTES, APP('twitter')) / USERS / 1e6, 2) AS mb FROM records WHERE DAYS('2026-11-03', '2026-11-09') AND IN_CITY('Quetta')")
    assert "per twitter user" in agent.per_app_user_denominator(q, everyone)
    own = shorthand.expand("SELECT round(sumIf(BYTES, IDENTIFIED) / USERS / 1e6, 2) AS mb FROM records WHERE DAYS('2026-11-03', '2026-11-09') AND IN_CITY('Quetta') AND APP('twitter')")
    assert agent.per_app_user_denominator(q, own) is None
    overlap = shorthand.expand("SELECT (sumIf(BYTES, DAYS('2026-11-03', '2026-11-09')) - sumIf(BYTES, DAYS('2026-11-02', '2026-11-08'))) AS x FROM records WHERE DAYS('2026-11-02', '2026-11-09')")
    assert "overlap" in agent.two_periods_overlap(overlap)
    good = shorthand.expand("SELECT (sumIf(BYTES, DAYS('2026-11-03', '2026-11-09')) - sumIf(BYTES, DAYS('2026-10-27', '2026-11-02'))) AS x FROM records WHERE DAYS('2026-10-27', '2026-11-09')")
    assert agent.two_periods_overlap(good) is None
    rows = shorthand.expand("SELECT round(100 * sumIf(IDENTIFIED, APP('chatgpt')) / sum(IDENTIFIED), 2) AS pct FROM records WHERE DAYS('2026-11-09') AND IN_CITY('Sialkot')")
    assert "PEOPLE" in agent.people_share_as_rows("Out of all subscribers in Sialkot on 9 november, what % used Chatgpt?", rows)
    assert shorthand.expand("AREA") == "trim(splitByString(', ', loc)[3])" and shorthand.compress("trim(splitByString(', ', loc)[3])") == "AREA"


def test_app_groups_around_a_subquery():
    from ipdr import shorthand, sql_guard
    sql = shorthand.expand("SELECT app_label AS app, VOLUME_MB AS v FROM records WHERE DAYS('2026-11-03') AND subscriber_id = (SELECT subscriber_id "
                           "FROM records WHERE DAYS('2026-11-03') AND IDENTIFIED AND APP('imo') GROUP BY subscriber_id ORDER BY sum(BYTES) DESC LIMIT 1) "
                           "GROUP BY app ORDER BY sum(BYTES) DESC LIMIT 10")
    new = agent.fix_app_groups(sql, "for the top imo user, what were their top apps by data")
    assert new and "multiIf(" in new.split("FROM")[0] and "(SELECT subscriber_id" in new
    sql_guard.check(new)



def test_one_average_not_one_row_per_person():
    from ipdr import shorthand, sql_guard
    q = "average connections per user in Sialkot in the last 3 days"
    sql = shorthand.expand("SELECT round(count() / USERS, 2) AS avg_connections_per_user FROM records WHERE DAYS('2026-11-07', '2026-11-09') "
                           "AND IN_CITY('Sialkot') AND IDENTIFIED GROUP BY subscriber_id")
    new = agent.fix_average_grouped_per_person(q, sql)
    assert "GROUP BY" not in new
    sql_guard.check(new)
    listing = shorthand.expand("SELECT subscriber_id, count() AS c FROM records WHERE DAYS('2026-11-09') GROUP BY subscriber_id")
    assert agent.fix_average_grouped_per_person(q, listing) is None
    assert agent.fix_average_grouped_per_person("average connections per user by city", sql) is None



def test_never_used_b_is_checked_over_all_records():
    from ipdr import shorthand, sql_guard
    sql = shorthand.expand("SELECT count() AS users FROM (SELECT subscriber_id FROM records WHERE DAYS('2026-11-03') AND IDENTIFIED "
                           "AND IN_CITY('Sargodha') AND APP('snapchat') GROUP BY subscriber_id HAVING countIf(APP('imo')) = 0)")
    new = agent.fix_negation_inside_filter(sql)
    inner_where = new.split("GROUP BY")[0]
    assert "SnapChat" not in inner_where and "countIf(app_label IN ('SnapChat'" in new and "= 0" in new
    sql_guard.check(new)
    assert agent.fix_negation_inside_filter(new) is None


def test_the_unit_asked_for_is_shown():
    from ipdr import shorthand
    sql = shorthand.expand("SELECT round(sumIf(BYTES, APP('instagram') AND IDENTIFIED) / USERS, 2) AS avg_mb_per_user FROM records "
                           "WHERE DAYS('2026-10-28') AND IN_CITY('Multan')")
    new = agent.fix_named_unit("average data per instagram user in Multan on 28 october in MB", sql)
    assert "/ 1e6, 2) AS avg_mb_per_user" in new and agent.fix_named_unit("average data per user in MB", new) is None


def test_background_stays_in_category_rankings():
    from ipdr import shorthand
    sql = agent.expand_macros(shorthand.expand("SELECT app_category AS category, VOLUME_GB AS v FROM records WHERE DAYS('2026-11-09') AND "
                              "IN_CITY('Sialkot') AND app_label NOT IN BACKGROUND_LABELS GROUP BY category ORDER BY sum(BYTES) DESC LIMIT 5"))
    assert "NOT IN" not in agent.fix_background_outside_app_ranking("top 5 categories of apps by data in sialkot", sql)
    apps = agent.expand_macros(shorthand.expand("SELECT APP_NAME AS app, VOLUME_GB AS v FROM records WHERE DAYS('2026-11-09') AND "
                               "app_label NOT IN BACKGROUND_LABELS GROUP BY app ORDER BY sum(BYTES) DESC LIMIT 5"))
    assert agent.fix_background_outside_app_ranking("top 5 apps by data", apps) is None


def test_per_app_user_divides_by_that_apps_users():
    from ipdr import shorthand, sql_guard
    q = "average data per instagram user in Multan on 28 october in MB"
    sql = shorthand.expand("SELECT round(sumIf(BYTES, APP('instagram') AND IDENTIFIED) / USERS / 1e6, 2) AS avg_mb_per_user FROM records "
                           "WHERE DAYS('2026-10-28') AND IN_CITY('Multan')")
    new = agent.fix_per_app_user(q, sql)
    assert new.split("FROM")[0].count("app_label") == 0 and "AND app_label IN ('Instagram'" in new
    assert agent.per_app_user_denominator(q, new) is None
    sql_guard.check(new)


def test_a_share_of_people_needs_people_in_the_numerator():
    from ipdr import shorthand
    q = "share of sukkur users who used snapchat in the last 3 days"
    wrong = shorthand.expand("SELECT round(100 * sumIf(1, APP('snapchat')) / USERS, 2) AS share_pct FROM records WHERE DAYS('2026-11-07', '2026-11-09') AND IN_CITY('Sukkur')")
    assert "PEOPLE" in agent.people_share_as_rows(q, wrong)
    right = shorthand.expand("SELECT round(100 * USERS_IF(APP('snapchat')) / USERS, 2) AS share_pct FROM records WHERE DAYS('2026-11-07', '2026-11-09') AND IN_CITY('Sukkur')")
    assert agent.people_share_as_rows(q, right) is None



def test_count_of_groups_and_upload_share():
    from ipdr import shorthand, sql_guard
    sql = shorthand.expand("SELECT COUNT(DISTINCT CITY) AS city_count FROM records WHERE DAYS('2026-10-28') AND APP('spotify') "
                           "AND endsWith(loc, ' Pakistan') GROUP BY CITY HAVING USERS > 100")
    new = agent.fix_count_of_groups(sql)
    assert new.startswith("SELECT count() AS city_count") and "HAVING" in new
    sql_guard.check(new)
    q = "upload share of twitter data last week"
    wrong = shorthand.expand("SELECT round(100 * sumIf(BYTES, APP('twitter')) / sum(BYTES), 2) AS share_pct FROM records WHERE DAYS('2026-11-03', '2026-11-09')")
    assert "upload" in agent.updown_share_missing(q, wrong)
    right = shorthand.expand("SELECT round(100 * sum(c2s_byte_num) / sum(BYTES), 2) AS p FROM records WHERE DAYS('2026-11-03', '2026-11-09') AND APP('twitter')")
    assert agent.updown_share_missing(q, right) is None
    assert agent.updown_share_missing("what share of data was twitter", wrong) is None


def test_compare_keeps_both_places():
    last = "How many connections were blocked in Quetta for Instagram from 3 Nov to 9 Nov 2026?"
    got = dialogue.both_places("how does islamabad compare?",
                               "How many connections were blocked in Islamabad for Instagram from 3 Nov to 9 Nov 2026?", last)
    assert "in Quetta and Islamabad" in got and got.endswith("each city separately?")
    same = "How many connections were blocked in Islamabad for Instagram from 3 Nov to 9 Nov 2026?"
    assert dialogue.both_places("and islamabad?", same, last) == same
    both = "Blocked connections in Quetta and Islamabad"
    assert dialogue.both_places("compare it with islamabad", both, last) == both + ", each city separately"
    shown = "Blocked connections in Quetta and Islamabad, each city separately"
    assert dialogue.both_places("compare it with islamabad", shown, last) == shown


def test_clock_window_ends_before_the_last_hour():
    from ipdr import shorthand
    sql = shorthand.expand("SELECT count() FROM records WHERE DAYS('2026-11-05') AND HOUR BETWEEN 20 AND 23")
    new = agent.fix_hour_window_end("top ports on 5 November from 20 to 23 o'clock", sql)
    assert ">= 20 AND" in new and "< 23" in new and "BETWEEN" not in new
    assert ">= 12" in agent.fix_hour_window_end("between 12:00 and 16:00", sql.replace("20 AND 23", "12 AND 16"))
    assert agent.fix_hour_window_end("hours 20 to 23", sql) is None


def test_invented_city_on_first_question_is_caught():
    from ipdr import shorthand
    sql = shorthand.expand("SELECT subscriber_id FROM records WHERE DAYS('2026-10-20') AND IN_CITY('Lahore') AND APP('tiktok')")
    assert agent.unasked_place("top 5 subscribers for tiktok on 20 october by upload", sql, [])
    assert agent.unasked_place("top 5 tiktok subscribers in lahore on 20 october", sql, []) is None


def test_a_message_without_dates_keeps_the_last_dates():
    turns = [{"role": "user", "content": "x"},
             {"role": "assistant", "kind": "result", "content": "",
              "data": {"sql": "SELECT 1 FROM t WHERE start_time >= toDateTime('2026-10-20 00:00:00', 'Asia/Karachi') "
                              "AND start_time < toDateTime('2026-10-21 00:00:00', 'Asia/Karachi')", "understood": "x"}}]
    dr = {"first_day": "2026-10-15", "last_day": "2026-11-09"}
    got = dialogue.carried_period("Top 3 TikTok users in Rawalpindi from 3 to 9 November 2026", turns, dr, "make it top 3")
    assert "November" not in got and "20 Oct" in got
    kept = "Top 3 TikTok users in Rawalpindi from 3 to 9 November 2026"
    assert dialogue.carried_period(kept, turns, dr, "go back to my first question") == kept
    assert dialogue.carried_period(kept, turns, dr, "last week instead") == kept


def test_pinned_people_measure_only_the_app_asked():
    from ipdr import shorthand
    sql = shorthand.expand("SELECT subscriber_id, VOLUME_MB AS volume_mb FROM records WHERE DAYS('2026-10-20') AND IDENTIFIED "
                           "AND (APP('tiktok') OR APP('whatsapp')) AND subscriber_id IN ('923646872781', 'fiber10126658') "
                           "GROUP BY subscriber_id ORDER BY sum(BYTES) DESC LIMIT 5")
    new = agent.fix_pinned_people_app("Which of the top 5 TikTok subscribers used WhatsApp the most by data volume?",
                                      "which of them used whatsapp the most by data volume", sql)
    assert "WhatsAPP" in new and "TikTok" not in new
    new2 = agent.fix_pinned_people_app("Which of the top 5 TikTok subscribers used Netflix the most?", "", sql.replace(
        "'WhatsAPP', 'WhatsAPP_Web', 'WhatsApp_Login', 'WhatsApp_VoIP'", "'WhatsAPP', 'WhatsAPP_Web', 'WhatsApp_Login', 'WhatsApp_VoIP'"))
    assert new2 is None or "TikTok" not in new2
    assert agent.fix_pinned_people_app("x", "y", sql.replace("AND subscriber_id IN ('923646872781', 'fiber10126658') ", "")) is None


def test_and_app_means_instead():
    c = "What is the data volume per hour of the day in Multan for Facebook and WhatsApp from 3 Nov to 9 Nov 2026?"
    got = dialogue.one_app("and whatsapp?", c)
    assert "Facebook" not in got and "WhatsApp" in got
    assert dialogue.one_app("compare with whatsapp", c) == c
    assert dialogue.one_app("and imo?", "Users of Facebook in Lahore") == "Users of Facebook in Lahore"


def test_ranked_by_download_shows_download():
    from ipdr import shorthand
    sql = agent.expand_macros(shorthand.expand(
        "SELECT APP_NAME AS app, VOLUME_GB AS volume_gb FROM records WHERE DAYS('2026-11-01') AND app_label NOT IN "
        "BACKGROUND_LABELS GROUP BY app ORDER BY sum(s2c_byte_num) DESC LIMIT 10"))
    new = agent.fix_show_sort_direction(sql)
    assert "AS download_gb" in new and agent.fix_show_sort_direction(new) is None


def test_empty_filter_of_an_old_ranking_is_dropped():
    from ipdr import shorthand
    sql = shorthand.expand("SELECT AREA AS area, count() AS c FROM records WHERE client_asn != '' AND DAYS('2026-11-01') "
                           "AND block_type > 0 AND IN_CITY('Quetta') GROUP BY area ORDER BY c DESC LIMIT 10")
    new = agent.fix_stale_empty_filter(sql)
    assert "client_asn" not in new and "WHERE start_time" in new
    isp = shorthand.expand("SELECT ISP_NAME AS isp, count() AS c FROM records WHERE client_asn != '' AND DAYS('2026-11-01') GROUP BY isp")
    assert agent.fix_stale_empty_filter(isp) is None


def test_per_day_on_one_day_is_not_a_ranking():
    from ipdr.db import QueryResult
    r = QueryResult(columns=[{"name": "day", "type": "Date"}, {"name": "volume_gb", "type": "Float64"}],
                    rows=[["2026-10-20", 61.5]], elapsed_s=0.1, rows_read=1, bytes_read=1)
    assert agent.ranking_as_total("Data volume per day in Karachi for Facebook on 20 October 2026", r) is None
    one = QueryResult(columns=[{"name": "volume_gb", "type": "Float64"}], rows=[[61.5]], elapsed_s=0.1, rows_read=1, bytes_read=1)
    assert agent.ranking_as_total("which app is used most in karachi", one)


def test_per_day_replaces_per_hour():
    c = "Number of connections per hour of the day in Multan for WhatsApp from 7 Nov to 9 Nov 2026, per day"
    got = dialogue.one_series("per day please", c)
    assert "hour" not in got and "per day" in got
    back = dialogue.one_series("per hour of the day please", "Upload per day for YouTube, broken down per hour of the day")
    assert "per day" not in back and "per hour" in back
    assert dialogue.one_series("and lahore?", c) == c


def test_follow_up_keeps_what_it_does_not_change():
    last = "How many connections were there in Karachi for Netflix on 1 Nov 2026, only on PTCL?"
    got = dialogue.kept_filters("now for all of pakistan", "How many connections were there in all of Pakistan for Netflix on 1 Nov 2026?", last)
    assert "PTCL" in got
    last = "How many connections were there on 5 November 2026 from 0 to 6 o'clock?"
    got = dialogue.kept_filters("break it down per hour of the day", "Connections on 5 November 2026, per hour of the day", last)
    assert "from 0 to 6 o'clock" in got
    dates = "Top apps from 3 to 9 November 2026"
    assert dialogue.kept_filters("and lahore?", "Top apps in Lahore from 3 to 9 November 2026", dates) == "Top apps in Lahore from 3 to 9 November 2026"
    blocked = "Blocked connections for Imo in Kasur on 2 Nov 2026"
    plain = "Number of connections (all) for Imo in Kasur on 2 Nov 2026"
    assert dialogue.kept_filters("now the number of connections", plain, blocked) == plain
    assert "blocked" in dialogue.kept_filters("now in lahore", "Connections for Imo in Lahore on 2 Nov 2026", blocked)
    new_isp = "Top 5 apps on Zong in Lahore"
    assert dialogue.kept_filters("only on zong", new_isp, "Top 5 apps on Jazz in Lahore") == new_isp


def test_first_question_is_the_first_answer():
    turns = [{"role": "user", "content": "a"},
             {"role": "assistant", "kind": "result", "content": "", "data": {"understood": "Users in Peshawar for Instagram on 1 Nov"}},
             {"role": "user", "content": "b"},
             {"role": "assistant", "kind": "result", "content": "", "data": {"understood": "Users in Karachi"}}]
    assert dialogue.first_question(turns) == "Users in Peshawar for Instagram on 1 Nov"
    assert dialogue._FIRST.search("go back to my first question, but on 5 november")


def test_only_the_breakdown_asked_for():
    from ipdr import shorthand
    sql = shorthand.expand("SELECT DAY AS day, HOUR AS hour_of_day, count() AS c FROM records WHERE DAYS('2026-11-07', '2026-11-09') "
                           "GROUP BY day, hour_of_day ORDER BY day, hour_of_day")
    new = agent.fix_extra_series("Connections per hour of the day in the last 3 days", sql)
    assert "toDate(" not in new.split("FROM")[0] and "GROUP BY hour_of_day" in new
    assert "GROUP BY day" in agent.fix_extra_series("Connections per day from 7 to 9 Nov", sql)
    assert agent.fix_extra_series("peak hour per day from 7 to 9 Nov", sql) is None
    assert agent.fix_extra_series("connections per hour on the busiest day", sql) is None


def test_compare_shows_each_city_not_their_sum():
    from ipdr import shorthand
    sql = shorthand.expand("SELECT sum(blocked_connections) AS total FROM ( SELECT CITY AS city, count() AS blocked_connections FROM "
                           "records WHERE DAYS('2026-11-09') AND (IN_CITY('Quetta') OR IN_CITY('Faisalabad')) AND block_type > 0 GROUP BY city )")
    new = agent.fix_sum_over_groups("Blocked connections in Quetta and Faisalabad on 9 November, each city separately", sql)
    assert new.startswith("SELECT") and "sum(blocked" not in new and "GROUP BY city" in new
    assert agent.fix_sum_over_groups("total blocked connections in Quetta and Faisalabad together", sql) is None


def test_order_follows_the_measure_after_by():
    from ipdr import shorthand
    sql = shorthand.expand("SELECT AREA AS area, count() AS connections, UPLOAD_KB AS up FROM records WHERE DAYS('2026-11-02') "
                           "GROUP BY area ORDER BY sum(c2s_byte_num) DESC LIMIT 10") if "UPLOAD_KB" in shorthand.GUIDE else shorthand.expand(
        "SELECT AREA AS area, count() AS connections, round(sum(c2s_byte_num) / 1e3, 2) AS up FROM records WHERE DAYS('2026-11-02') "
        "GROUP BY area ORDER BY sum(c2s_byte_num) DESC LIMIT 10")
    new = agent.fix_order_by_named_measure("Top 10 areas by number of connections, with upload volume", sql)
    assert "ORDER BY count() DESC" in new
    assert agent.fix_order_by_named_measure("Top 10 areas by upload, with connections", sql) is None


def test_server_ports_in_a_city_are_the_people_city():
    from ipdr import shorthand
    sql = shorthand.expand("SELECT server_port, count() AS c FROM records WHERE DAYS('2026-11-07') AND server_location = 'Islamabad Pakistan' GROUP BY server_port")
    assert agent._server_words_on_client_columns("top 5 server ports in islamabad by data usage", sql)


def test_a_new_question_takes_no_old_filters():
    last = "Data volume per hour of the day for Netflix in the last 3 days, only for Zong users"
    new = "Top 3 websites in Karachi on 5 November by data usage"
    assert dialogue.kept_filters("top 3 websites in karachi on 5 november by data usage", new, last) == new
    assert dialogue._FIRST.search("show the top 5 isps for the first one by connections") is None


def test_unasked_server_location_is_dropped():
    from ipdr import shorthand
    sql = shorthand.expand("SELECT server_port AS port, count() AS c FROM records WHERE DAYS('2026-11-03') AND IN_CITY('Hyderabad') "
                           "AND server_location = 'Hyderabad Pakistan' GROUP BY port")
    new = agent.fix_unasked_server_location("Top 10 server ports in Hyderabad by connections", sql)
    assert "server_location" not in new and "Hyderabad Pakistan" in new
    assert agent.fix_unasked_server_location("connections to servers located in Hyderabad", sql) is None
    assert agent.fix_unasked_server_location("traffic to foreign servers", sql) is None


def test_near_someone_searches_everyone_else():
    from ipdr import shorthand
    sql = shorthand.expand("SELECT subscriber_id, KM_FROM('139053upf') AS km FROM records WHERE DAYS('2026-11-09') AND "
                           "subscriber_id IN ('139053upf') GROUP BY subscriber_id ORDER BY km LIMIT 5")
    new = shorthand.compress(agent.fix_near_excludes_the_person("5 users nearest to subscriber 139053upf", sql))
    assert "subscriber_id NOT IN ('139053upf') AND IDENTIFIED" in new
    two = shorthand.expand("SELECT subscriber_id, KM_FROM('923008524924') AS km FROM records WHERE DAYS('2026-11-01') AND "
                           "subscriber_id IN ('923008524924', '03008524924') GROUP BY subscriber_id")
    assert "NOT IN ('923008524924', '03008524924')" in agent.fix_near_excludes_the_person("users near the first one", two)


def test_hours_of_activity_all_apps_together():
    from ipdr import shorthand
    sql = shorthand.expand("SELECT toStartOfHour(LOCAL_TIME) AS hour, APP_NAME AS app, count() AS c FROM records WHERE "
                           "DAYS('2026-11-02') AND subscriber_id = 'LVXC97183820' GROUP BY hour, app ORDER BY hour")
    new = shorthand.compress(agent.fix_hours_of_activity("at which hours was he active, all apps, connections per hour", sql))
    assert new.startswith("SELECT HOUR AS hour, count()") and "GROUP BY hour ORDER" in new


def test_the_third_one_is_a_follow_up():
    last = "Top 10 ISPs for YouTube on 1 Nov 2026 by number of connections"
    got = dialogue.kept_filters("show the top 5 websites for the third one by connections",
                                "Top 5 websites for CMPak Limited on 1 Nov 2026 by connections", last)
    assert "youtube" in got.lower()


def test_shown_app_names_become_stored_labels():
    new = agent.fix_family_names_in_filter("SELECT 1 FROM t WHERE app_label IN ('TikTok', 'YouTube', 'WhatsApp') AND x = 1")
    assert "'Youtube_QUIC_Video'" in new and "'WhatsAPP'" in new and "'YouTube'" not in new
    assert agent.fix_family_names_in_filter("SELECT 1 FROM t WHERE app_label = 'Facebook'") is None


def test_a_total_counts_background_traffic():
    from ipdr import shorthand
    sql = agent.expand_macros(shorthand.expand(
        "SELECT count() AS c FROM records WHERE app_label NOT IN BACKGROUND_LABELS AND DAYS('2026-11-03') AND ISP('Nayatel')"))
    new = agent.fix_background_outside_app_ranking("overall total number of connections in Rawalpindi on Nayatel", sql)
    assert new and "NOT IN" not in new
    assert agent.fix_background_outside_app_ranking("total connections of all apps on Nayatel", sql) is None


def test_another_isp_replaces_the_last_one():
    got = dialogue.one_isp("and for stormfiber?", "Users per hour in all of Pakistan, only for Nayatel and StormFiber users and YouTube?")
    assert "Nayatel" not in got and "StormFiber" in got
    assert dialogue.one_isp("compare with zong", "Users on Jazz and Zong") == "Users on Jazz and Zong"


def test_rows_only_when_the_message_points_at_them():
    assert dialogue.ordinal_pick("all in all, top 5 apps of the first one by data volume") == 1
    assert dialogue.ordinal_pick("go back to my first question") is None
    for t in ("sort by data", "only the blocked connections", "what is the overall total with these filters"):
        assert not (dialogue._POINTER.search(t) or dialogue._THEM.search(t))
    for t in ("also their imsi", "address of this user", "show these users on the map", "which of them used imo"):
        assert dialogue._POINTER.search(t) or dialogue._THEM.search(t)


def test_relative_period_removes_the_old_dates():
    dr = {"first": "2026-10-11 09:41:00", "last": "2026-11-10 09:40:59", "last_full_day": "2026-11-09"}
    got = dialogue.own_period("yesterday instead", "Top 10 WhatsApp users in Islamabad from 5 November yesterday by data.", dr)
    assert "5 November" not in got and "9 Nov" in got


def test_new_breakdown_swaps_the_old_one():
    got = dialogue.one_series("break it down per day", "Download in Hyderabad on 20 October, per hour of the day?")
    assert "hour" not in got and "per day" in got


def test_sql_takes_the_written_dates():
    from ipdr import shorthand
    sql = shorthand.expand("SELECT CITY AS city FROM records WHERE DAYS('2026-11-08') GROUP BY city")
    assert "DAYS('2026-11-09')" in shorthand.compress(agent.fix_written_dates("Top 5 cities by upload on 9 Nov 2026", sql))
    assert agent.fix_written_dates("top cities since 1 November", sql) is None
    assert agent.fix_written_dates("upload on 9 Nov compared with the day before", sql) is None


def test_per_day_answered_per_hour_is_swapped():
    from ipdr import shorthand
    sql = shorthand.expand("SELECT HOUR AS hour_of_day, count() AS c FROM records WHERE DAYS('2026-10-20') GROUP BY hour_of_day ORDER BY hour_of_day")
    new = shorthand.compress(agent.fix_extra_series("connections in Hyderabad on 20 October, per day", sql))
    assert new.startswith("SELECT DAY AS day") and "GROUP BY day ORDER BY day" in new


def test_and_x_drops_the_unnamed_app_from_the_or():
    from ipdr import shorthand
    sql = shorthand.expand("SELECT AREA AS area, USERS AS users FROM records WHERE DAYS('2026-11-09') AND "
                           "(APP('netflix') OR APP('snapchat')) GROUP BY area ORDER BY users DESC LIMIT 10")
    got = shorthand.compress(agent.fix_unnamed_app_in_or("Top 10 areas by people for Snapchat", "and snapchat?", sql))
    assert "APP('snapchat')" in got and "netflix" not in got
    assert agent.fix_unnamed_app_in_or("users of netflix or snapchat", "", sql) is None
    assert "both" not in dialogue.one_app("and snapchat?", "Top areas by people, considering both Snapchat traffic.")


def test_shown_column_is_the_measure_named_after_by():
    from ipdr import shorthand
    sql = shorthand.expand("SELECT app_category AS category, sum(s2c_byte_num) AS download_volume, count() AS connections "
                           "FROM records WHERE DAYS('2026-11-09') GROUP BY category ORDER BY sum(BYTES) DESC LIMIT 3")
    got = agent.fix_shown_named_measure("Top 3 app categories in Multan by data volume", sql)
    assert "AS data_gb" in got and "download_volume" not in got
    assert agent.fix_shown_named_measure("Top 3 categories by data volume with the download", sql) is None


def test_per_day_after_one_total_adds_no_other_grouping():
    from ipdr import shorthand
    old = shorthand.expand("SELECT count() AS connections FROM records WHERE DAYS('2026-10-20') AND block_type > 0")
    new = shorthand.expand("SELECT server_asn AS server_owner, DAY AS day, count() AS connections FROM records WHERE "
                           "DAYS('2026-10-20') AND block_type > 0 GROUP BY server_owner, day ORDER BY day, count() DESC")
    turns = [{"role": "assistant", "kind": "result", "data": {"sql": old}}]
    got = shorthand.compress(agent.fix_series_keeps_shape("break it down per day", new, turns))
    assert "server" not in got and "GROUP BY day" in got
    assert agent.fix_series_keeps_shape("top apps per day", new, turns) is None


def test_share_of_all_data_keeps_the_last_dates():
    dr = {"first": "2026-10-11 09:41:00", "last": "2026-11-10 09:40:59", "last_full_day": "2026-11-09"}
    sql = ("SELECT 1 FROM t WHERE start_time >= toUnixTimestamp('2026-11-02 00:00:00', 'Asia/Karachi') AND "
           "start_time < toUnixTimestamp('2026-11-07 00:00:00', 'Asia/Karachi')")
    turns = [{"role": "assistant", "kind": "result", "data": {"sql": sql}}]
    got = dialogue.carried_period("What share of all data in Islamabad is the Snapchat download?", turns, dr,
                                  "what share of all data in islamabad is that")
    assert "2 Nov to 6 Nov" in got
    assert "Nov" not in dialogue.carried_period("Total download over all time?", turns, dr, "what about all time")


def test_own_place_and_dates_make_a_new_question():
    got = dialogue.kept_filters("number of connections per hour of the day in karachi from 2 to 6 november",
                                "Number of connections per hour of the day in Karachi from 2 to 6 November 2026",
                                "How many blocked connections in Sialkot for Snapchat from 2 to 6 November")
    assert "snapchat" not in got.lower() and "blocked" not in got
