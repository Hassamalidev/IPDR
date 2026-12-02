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


def test_a_working_result_is_shown_as_a_draft_while_corrections_go_on(ai, database, monkeypatch):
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
    assert len(drafts) == 1 and drafts[0].plan["verification"]["status"] == "draft" and drafts[0].result.rows
    assert ans.result is not None and (ans.plan.get("verification") or {}).get("status") != "draft"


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
    assert "'923253047295', '03253047295'" in shorthand.expand("SELECT KM_FROM('0325-3047295') FROM records WHERE DAYS('2026-11-09')")
    with pytest.raises(shorthand.ShorthandError):
        shorthand.expand("SELECT KM_FROM('x')")
