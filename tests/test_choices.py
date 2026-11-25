"""Clickable choices: other readings of an answered question, and options for a clarifying question."""
from ipdr import agent

T = "wms_dist.ntc_ssl_log"
W = ("start_time >= toUnixTimestamp('2026-11-03 00:00:00', 'Asia/Karachi') AND start_time < "
     "toUnixTimestamp('2026-11-10 00:00:00', 'Asia/Karachi')")
RANK_USERS = (f"SELECT app_label AS app, uniqExactIf(subscriber_id, position(subscriber_id, '_') = 0) AS users, count() "
              f"AS connections FROM {T} WHERE {W} AND client_location = 'Karachi Pakistan' AND app_label NOT IN ('SSL', "
              "'QUIC_AwareData', 'GoogleAPI', 'Google_Common') GROUP BY app ORDER BY users DESC, connections DESC LIMIT 10")


def labels(choices):
    return [c["label"] for c in choices]


def test_most_used_offers_the_other_measures_and_periods():
    out = agent.reading_choices("most used apps in karachi", {}, RANK_USERS)
    assert labels(out)[:2] == ["By data volume", "By connections"]
    assert "Yesterday only" in labels(out) and "Last 30 days" in labels(out)
    assert "Including background traffic" in labels(out)
    byvol = next(c for c in out if c["label"] == "By data volume")
    assert byvol["question"] == "most used apps in karachi by data volume"


def test_a_named_measure_or_period_needs_no_choice():
    out = agent.reading_choices("top apps by data in karachi last week", {}, RANK_USERS)
    assert not any(c["label"].startswith("By ") for c in out)
    assert "Yesterday only" not in labels(out)


def test_follow_ups_do_not_get_period_choices():
    out = agent.reading_choices("and in lahore", {}, RANK_USERS, turns=[{"role": "user", "content": "x"}])
    assert "Yesterday only" not in labels(out)


def test_people_lists_are_not_offered_other_measures():
    sql = (f"SELECT subscriber_id, sum(c2s_byte_num + s2c_byte_num) AS v FROM {T} WHERE {W} AND position(subscriber_id, "
           "'_') = 0 GROUP BY subscriber_id ORDER BY v DESC LIMIT 10")
    assert not any(c["label"].startswith("By ") for c in agent.reading_choices("top 10 users last week", {}, sql))


def test_model_choices_are_cleaned_deduplicated_and_capped():
    raw = [{"label": "  Model Town,   Lahore ", "question": "How many users were in Model Town, Lahore last week?"},
           {"label": "model town, lahore", "question": "dup"}, "Model Town, Karachi", {"label": ""}, 5,
           {"label": "a", "question": "q1"}, {"label": "b", "question": "q2"}, {"label": "c", "question": "q3"}]
    out = agent.clean_choices(raw)
    assert labels(out) == ["Model Town, Lahore", "Model Town, Karachi", "a", "b"]
    assert out[1]["question"] == "Model Town, Karachi"


def test_plan_keeps_the_models_choices_and_code_choices_come_first():
    plan = agent._normalize_plan({"status": "clarify", "message": "Which Model Town?",
                                  "choices": [{"label": "Lahore", "question": "users in model town lahore last week"}]})
    assert plan["choices"] == [{"label": "Lahore", "question": "users in model town lahore last week"}]
    merged = agent.merge_choices([{"label": "Only social apps", "question": "q"}],
                                 [{"label": "By data volume", "question": "x by data volume"}])
    assert labels(merged) == ["By data volume", "Only social apps"]
    assert agent._normalize_plan({"status": "ok"})["choices"] == []


# ---- asking first ---------------------------------------------------------------------------------------------------

import dataclasses

import pytest

RANGE = {"first": "2026-10-11 09:41:00", "last": "2026-11-10 09:40:59", "last_full_day": "2026-11-09"}


class CityDB:
    def __init__(self, rows):
        self.rows, self.sql = rows, None

    def cached_query(self, sql, **k):
        from ipdr.db import QueryResult
        self.sql = sql
        return QueryResult([{"name": "city"}, {"name": "users"}], self.rows, 0.1, 1, 1)


@pytest.fixture
def asking(monkeypatch):
    monkeypatch.setattr(agent, "settings", dataclasses.replace(agent.settings, ask_first="on"))
    fake = CityDB([["Lahore", 2399], ["Islamabad", 2300], ["Karachi", 1700], ["Multan", 300]])
    monkeypatch.setattr(agent, "db", fake)
    return fake


def ids(ans):
    return [g["id"] for g in ans.plan["questions"]]


def test_area_without_a_city_asks_for_the_city(asking):
    a = agent.ask_first("how many users are in model town last week", [], RANGE)
    assert a.plan["status"] == "clarify" and ids(a) == ["place"]
    assert labels(a.plan["choices"]) == ["Model Town, Lahore", "Model Town, Islamabad", "Model Town, Karachi",
                                         "All of them together"]
    assert a.plan["choices"][0]["question"] == "how many users are in model town last week in Lahore"
    assert "loc ILIKE '%Model Town%'" in asking.sql


def test_most_used_without_measure_or_period_asks_both_with_defaults(asking):
    a = agent.ask_first("most used apps in karachi", [], RANGE)
    assert ids(a) == ["measure", "period"]
    assert a.plan["default_question"] == "most used apps in karachi by number of people in the last 7 days"
    period = a.plan["questions"][1]
    assert period["options"][1]["label"] == "Last 7 days" and period["options"][1]["recommended"]
    assert period["options"][1]["description"].startswith("3 Nov to 9 Nov")
    measure = a.plan["questions"][0]
    assert "video apps" in measure["options"][1]["description"]


def test_places_show_people_counts_and_trends_get_multi_day_periods(asking):
    a = agent.ask_first("top apps in model town", [], RANGE)
    place = a.plan["questions"][0]
    assert place["options"][0]["description"] == "2,399 people there last week"
    assert "6,699 people" in place["options"][3]["description"]
    t = agent.ask_first("daily youtube users in lahore", [], RANGE)
    assert [o["label"] for o in t.plan["questions"][0]["options"]] == ["Last 7 days", "Last 14 days", "Last 30 days"]


def test_place_has_no_default_so_nothing_is_preselected(asking):
    a = agent.ask_first("top apps in model town", [], RANGE)
    assert ids(a) == ["place", "measure", "period"] and a.plan["default_question"] == ""


def test_clear_questions_are_answered_directly(asking):
    for q in ["how many people used tiktok in lahore last week", "top apps in karachi yesterday by data",
              "what is the address of 923718549963", "How much data did 0335-3016943 use yesterday, in MB?",
              "who visited telegram.org the most last week", "top 10 users by data volume in Pakistan this month",
              "users in model town lahore last week", "users in all model towns last week"]:
        assert agent.ask_first(q, [], RANGE) is None, q


def test_vague_request_offers_topics(asking):
    a = agent.ask_first("show me something interesting", [], RANGE)
    assert "Most used apps" in labels(a.plan["choices"])


def test_no_asking_after_a_clarify_or_in_follow_ups(asking):
    turns = [{"role": "user", "content": "most used apps in karachi"},
             {"role": "assistant", "kind": "clarify", "content": "Most by what?"}]
    assert agent.ask_first("by data", turns, RANGE) is None
    turns = [{"role": "user", "content": "top apps in lahore last week"}, {"role": "assistant", "kind": "result", "content": "x"}]
    assert agent.ask_first("and in karachi?", turns, RANGE) is None


def test_switched_off_uses_the_defaults(monkeypatch):
    monkeypatch.setattr(agent, "settings", dataclasses.replace(agent.settings, ask_first="off"))
    assert agent.ask_first("most used apps in karachi", [], RANGE) is None


def test_left_out_background_labels_are_named_on_the_answer():
    plan = {"assumptions": [{"label": "Excluded", "value": "generic labels"}, {"label": "Period", "value": "30 days"}]}
    out = agent.note_background_excluded(plan, RANK_USERS)
    excluded = [a for a in out["assumptions"] if a["label"] == "Excluded"]
    assert len(excluded) == 1 and "SSL, QUIC_AwareData, GoogleAPI, Google_Common" in excluded[0]["value"]
    assert {"label": "Period", "value": "30 days"} in out["assumptions"]
    plain = f"SELECT app_label, count() FROM {T} WHERE {W} GROUP BY app_label"
    assert agent.note_background_excluded(plan, plain) is plan


def test_include_background_takes_the_exclusion_out():
    q = "most used apps in karachi by number of connections in the last 30 days, including background traffic"
    fixed = agent.fix_background_included(RANK_USERS, q)
    assert fixed and "NOT IN" not in fixed and "client_location = 'Karachi Pakistan'" in fixed
    assert agent.fix_background_included(RANK_USERS, "most used apps in karachi last week") is None
    keep = RANK_USERS.replace("'Google_Common')", "'Google_Common', 'TikTok')")
    assert agent.fix_background_included(keep, q) is None  # not only background labels: leave it alone


def test_background_check_steps_aside_when_asked_to_include():
    from ipdr.db import QueryResult
    res = QueryResult([{"name": "app"}, {"name": "connections"}], [["SSL", 9], ["TikTok", 8]], 1, 1, 1)
    q = "most used apps in karachi by connections, including background traffic"
    assert agent.generic_in_ranking(q, "SELECT app_label AS app ...", res) is None
    assert agent.generic_in_ranking("most used apps in karachi by connections", "SELECT app_label AS app ...", res)


def test_stored_labels_are_not_read_as_typos_of_apps():
    from ipdr import concepts
    concepts._apps_in.cache_clear()
    assert "googlemap" not in concepts.apps_in("top apps including background traffic such as ssl and googleapi")
