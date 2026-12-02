"""Silent errors found by the accuracy bench (2026-11-25): the wrong SQL the model wrote, and the right form."""
from ipdr import agent

T = "wms_dist.ntc_ssl_log"
P = ("start_time >= toUnixTimestamp('2026-11-09 00:00:00', 'Asia/Karachi') AND start_time < "
     "toUnixTimestamp('2026-11-10 00:00:00', 'Asia/Karachi')")


def check(q, sql):
    r = agent.field_checks(q, sql, set())
    return r[0] if r else None


def test_threshold_on_single_records_is_sent_back():
    wrong = (f"SELECT uniqExactIf(subscriber_id, position(subscriber_id, '_') = 0) AS users FROM {T} WHERE {P} "
             "AND (c2s_byte_num + s2c_byte_num) / 1e6 > 500")
    assert check("how many users crossed 500 MB yesterday?", wrong) == "per_person_threshold"
    right = (f"SELECT count() AS users FROM (SELECT subscriber_id FROM {T} WHERE {P} AND position(subscriber_id, '_') = 0 "
             "GROUP BY subscriber_id HAVING sum(c2s_byte_num + s2c_byte_num) > 500e6)")
    assert check("how many users crossed 500 MB yesterday?", right) is None


def test_threshold_on_time_per_person():
    wrong = f"SELECT uniqExactIf(subscriber_id, position(subscriber_id, '_') = 0) FROM {T} WHERE {P} AND duration > 3600000"
    assert check("how many people spent more than 1 hour on youtube yesterday", wrong) == "per_person_threshold"


def test_threshold_really_about_single_connections_is_left_alone():
    sql = f"SELECT count() FROM {T} WHERE {P} AND s2c_byte_num > 100e6"
    assert check("how many connections were bigger than 100 MB yesterday", sql) is None
    assert check("how many users had a single connection over 100 MB yesterday", sql) is None


def test_outside_pakistan_must_leave_out_blank_locations():
    wrong = (f"SELECT uniqExactIf(subscriber_id, position(subscriber_id, '_') = 0) AS users FROM {T} WHERE {P} "
             "AND client_location NOT LIKE '%Pakistan'")
    assert check("How many subscribers were connecting from outside Pakistan last week?", wrong) == "negation_blanks"
    right = wrong.replace("AND client_location NOT LIKE", "AND client_location != '' AND client_location NOT LIKE")
    assert check("How many subscribers were connecting from outside Pakistan last week?", right) is None
    also_right = (f"SELECT count() FROM {T} WHERE {P} AND client_location != '' AND NOT endsWith(client_location, "
                  "'Pakistan')")
    assert check("subscribers outside pakistan", also_right) is None


def test_negative_endswith_and_position_forms_are_caught():
    sql = f"SELECT count() FROM {T} WHERE {P} AND NOT endsWith(requested_server, '.com')"
    assert check("how many visits to sites that are not .com", sql) == "negation_blanks"
    sql = f"SELECT count() FROM {T} WHERE {P} AND position(server_location, 'Pakistan') = 0"
    assert check("traffic to servers outside pakistan", sql) == "negation_blanks"


def test_plain_not_in_is_not_flagged():
    sql = f"SELECT count() FROM {T} WHERE {P} AND app_label NOT IN ('SSL', 'GoogleAPI')"
    assert check("connections yesterday without background traffic", sql) is None


def test_cell_needs_its_area():
    wrong = f"SELECT cid, sum(c2s_byte_num + s2c_byte_num) AS v FROM {T} WHERE {P} AND cid != '' GROUP BY cid ORDER BY v DESC LIMIT 5"
    assert check("Which cell carried the most data yesterday? Top 5 cell IDs.", wrong) == "cell_identity"
    right = wrong.replace("SELECT cid,", "SELECT lac, cid,").replace("GROUP BY cid", "GROUP BY lac, cid")
    assert check("Which cell carried the most data yesterday? Top 5 cell IDs.", right) is None


W = ("start_time >= toUnixTimestamp('2026-11-03 00:00:00', 'Asia/Karachi') AND start_time < "
     "toUnixTimestamp('2026-11-10 00:00:00', 'Asia/Karachi')")
TT = "app_label IN ('TikTok', 'TikTok_NonHTTP_Video')"


def test_every_day_is_a_condition_on_each_person():
    q = "how many people used tiktok on every day of last week"
    wrong = (f"SELECT toDate(toDateTime(start_time, 'Asia/Karachi')) AS day, uniqExactIf(subscriber_id, "
             f"position(subscriber_id, '_') = 0) AS users FROM {T} WHERE {W} AND {TT} GROUP BY day ORDER BY day")
    assert check(q, wrong) == "every_day"
    right = (f"SELECT count() AS users FROM (SELECT subscriber_id FROM {T} WHERE {W} AND {TT} AND "
             "position(subscriber_id, '_') = 0 GROUP BY subscriber_id HAVING "
             "uniqExact(toDate(toDateTime(start_time, 'Asia/Karachi'))) = 7)")
    assert check(q, right) is None
    assert check("daily tiktok users last week", wrong) is None


def test_how_much_of_asks_for_the_share():
    q = "how much of karachi's traffic happens at night (12-5am)? yesterday, by data"
    wrong = (f"SELECT round(sum(c2s_byte_num + s2c_byte_num) / 1e9, 2) AS volume_gb FROM {T} WHERE {P} AND "
             "toHour(toDateTime(start_time, 'Asia/Karachi')) BETWEEN 0 AND 4 AND client_location = 'Karachi Pakistan'")
    assert check(q, wrong) == "part_share"
    right = (f"SELECT round(100 * sumIf(c2s_byte_num + s2c_byte_num, toHour(toDateTime(start_time, 'Asia/Karachi')) < 5) "
             f"/ sum(c2s_byte_num + s2c_byte_num), 2) AS share_pct FROM {T} WHERE {P} AND client_location = 'Karachi Pakistan'")
    assert check(q, right) is None


def test_hour_window_ends_before_the_named_hour():
    q = "for zong users in peshawar, what's the number one app late at night (midnight to 5am)? last week"
    wrong = f"SELECT app_label, count() AS c FROM {T} WHERE {W} AND toHour(toDateTime(start_time, 'Asia/Karachi')) BETWEEN 0 AND 5 GROUP BY app_label"
    assert check(q, wrong) == "hour_window"
    right = wrong.replace("BETWEEN 0 AND 5", "< 5")
    assert check(q, right) is None
    pm = f"SELECT count() FROM {T} WHERE {W} AND toHour(toDateTime(start_time, 'Asia/Karachi')) BETWEEN 14 AND 18"
    assert check("connections from 2 pm to 6 pm last week", pm) == "hour_window"
    assert check("connections from 2 pm to 6 pm last week", pm.replace("BETWEEN 14 AND 18", ">= 14 AND toHour(toDateTime(start_time, 'Asia/Karachi')) < 18")) is None


def test_server_owner_and_subscriber_city_are_not_swapped():
    q = "Traffic to Cloudflare's servers from Karachi, by ISP, last week. Top 5 by data."
    wrong = (f"SELECT client_asn AS isp, sum(c2s_byte_num + s2c_byte_num) AS v FROM {T} WHERE {W} AND "
             "server_location = 'Karachi Pakistan' AND client_asn = 'Cloudflare, Inc.' GROUP BY isp ORDER BY v DESC LIMIT 5")
    assert check(q, wrong) == "server_side"
    right = (f"SELECT client_asn AS isp, sum(c2s_byte_num + s2c_byte_num) AS v FROM {T} WHERE {W} AND "
             "client_location = 'Karachi Pakistan' AND server_asn = 'Cloudflare, Inc.' GROUP BY isp ORDER BY v DESC LIMIT 5")
    assert check(q, right) is None
    hosted = f"SELECT count() FROM {T} WHERE {W} AND server_location = 'Karachi Pakistan'"
    assert check("how many connections went to servers in karachi", hosted) is None


def test_number_one_is_a_ranking_word():
    assert agent._RANKING.search("what's the number one app late at night")


def test_ties_in_the_top_rows_need_a_second_sort_key():
    from ipdr.db import QueryResult
    sql = (f"SELECT app_category AS category, uniqExactIf(subscriber_id, position(subscriber_id, '_') = 0) AS users "
           f"FROM {T} WHERE {P} GROUP BY app_category ORDER BY users DESC LIMIT 20")
    res = QueryResult([{"name": "category"}, {"name": "users"}], [["Streaming", 118748], ["IM", 118748], ["DB", 3]], 1, 1, 1)
    assert "arbitrary" in agent.ties_without_tiebreak(sql, res)
    assert agent.ties_without_tiebreak(sql.replace("ORDER BY users DESC", "ORDER BY users DESC, count() DESC"), res) is None
    res2 = QueryResult([{"name": "category"}, {"name": "users"}], [["Streaming", 118748], ["IM", 100]], 1, 1, 1)
    assert agent.ties_without_tiebreak(sql, res2) is None


# ---- second bench run (2026-11-25): new shapes of the same mistakes -------------------------------------------------

def test_threshold_hidden_in_an_aggregate_condition():
    q = "how many users crossed 500 MB yesterday?"
    wrong = (f"SELECT uniqExactIf(subscriber_id, position(subscriber_id, '_') = 0 AND (c2s_byte_num + s2c_byte_num) "
             f"> 500 * 1e6) AS users FROM {T} WHERE {P}")
    assert check(q, wrong) == "per_person_threshold"


def test_average_connection_duration_is_per_connection():
    q = "Which app category has the longest average connection duration yesterday? Rank them all."
    wrong = (f"SELECT app_category, round(sum(duration) / 1000 / uniqExactIf(subscriber_id, position(subscriber_id, "
             f"'_') = 0), 2) AS avg_duration_s FROM {T} WHERE {P} GROUP BY app_category ORDER BY avg_duration_s DESC")
    assert check(q, wrong) == "per_connection_avg"
    right = f"SELECT app_category, avg(duration) / 1000 AS avg_s FROM {T} WHERE {P} GROUP BY app_category ORDER BY avg_s DESC"
    assert check(q, right) is None


def test_daily_call_minutes_are_totals():
    q = "Daily WhatsApp call minutes in Karachi for the last 7 days"
    wrong = (f"SELECT toDate(toDateTime(start_time, 'Asia/Karachi')) AS day, round(sum(duration) / 6e4 / "
             f"uniqExactIf(subscriber_id, position(subscriber_id, '_') = 0), 2) AS minutes_per_user FROM {T} WHERE {W} "
             "AND app_label = 'WhatsApp_VoIP' GROUP BY day ORDER BY day")
    assert check(q, wrong) == "per_user_unasked2"
    assert check("average whatsapp call minutes per user per day in karachi last week", wrong) is None
    right = (f"SELECT toDate(toDateTime(start_time, 'Asia/Karachi')) AS day, round(sum(duration) / 6e4, 1) AS minutes "
             f"FROM {T} WHERE {W} AND app_label = 'WhatsApp_VoIP' GROUP BY day ORDER BY day")
    assert check(q, right) is None


def test_distinct_case_counts_need_identified_people():
    q = "How many people in Lahore used Netflix but not Spotify yesterday?"
    wrong = (f"SELECT COUNT(DISTINCT CASE WHEN app_label IN ('Netflix') AND subscriber_id NOT IN (SELECT subscriber_id "
             f"FROM {T} WHERE {P} AND app_label = 'Spotify') THEN subscriber_id END) AS n FROM {T} WHERE {P}")
    assert check(q, wrong) == "distinct_people"


def test_what_hour_the_most_must_be_ranked():
    q = "what hour do jazz people in lahore go on tiktok the most? yesterday, by number of people"
    wrong = (f"SELECT toHour(toDateTime(start_time, 'Asia/Karachi')) AS hour_of_day, uniqExactIf(subscriber_id, "
             f"position(subscriber_id, '_') = 0) AS users FROM {T} WHERE {P} GROUP BY hour_of_day ORDER BY hour_of_day")
    assert check(q, wrong) == "peak_ranked"
    assert check(q, wrong.replace("ORDER BY hour_of_day", "ORDER BY users DESC, hour_of_day")) is None
    assert check("daily tiktok users last week", wrong) is None


def test_servers_from_a_city_means_subscribers_in_that_city():
    from ipdr import catalog
    kinds = [(e.kind, e.name) for e in catalog.entities("Traffic to Cloudflare's servers from Karachi, by ISP, last week")]
    assert ("city", "Karachi") in kinds  # ("servers in karachi" -> server_place needs the live server catalogue)


def test_unclosed_quote_is_a_guard_error_not_a_crash():
    import pytest
    from ipdr import sql_guard
    with pytest.raises(sql_guard.GuardError, match="unclosed quote"):
        sql_guard.check(f"SELECT count() FROM {T} WHERE {P} AND app_label IN ('SnapChat', 'SnapChat_VoIP)")


# ---- cycle 1 (2026-11-25) --------------------------------------------------------------------------------------------

def test_identified_filter_hidden_in_sumif_is_sent_back():
    q = "compare tiktok and youtube data usage in karachi last week"
    wrong = (f"SELECT multiIf(app_label IN ('TikTok'), 'TikTok', 'YouTube') AS app, round(sumIf(c2s_byte_num + "
             f"s2c_byte_num, position(subscriber_id, '_') = 0) / 1e9, 2) AS volume_gb FROM {T} WHERE {W} AND "
             "client_location = 'Karachi Pakistan' GROUP BY app")
    msg = agent.identified_filter_on_traffic(q, wrong)
    assert msg and "sumIf" in msg
    right = wrong.replace("sumIf(c2s_byte_num + s2c_byte_num, position(subscriber_id, '_') = 0)",
                          "sum(c2s_byte_num + s2c_byte_num)")
    assert agent.identified_filter_on_traffic(q, right) is None
    per_user = (f"SELECT sumIf(c2s_byte_num + s2c_byte_num, position(subscriber_id, '_') = 0) / "
                f"uniqExactIf(subscriber_id, position(subscriber_id, '_') = 0) AS per_user FROM {T} WHERE {W}")
    assert agent.identified_filter_on_traffic("average data per user in karachi last week", per_user) is None


def test_code_checks_pick_the_side_in_a_disagreement(monkeypatch):
    from ipdr.agent import Answer
    from ipdr.db import QueryResult
    q = "compare tiktok and youtube data usage in karachi last week"
    bad = (f"SELECT 'x' AS app, sumIf(c2s_byte_num + s2c_byte_num, position(subscriber_id, '_') = 0) AS v FROM {T} "
           f"WHERE {W}")
    good = f"SELECT 'x' AS app, sum(c2s_byte_num + s2c_byte_num) AS v FROM {T} WHERE {W}"
    assert agent.sql_issues(q, bad) and not agent.sql_issues(q, good)
    first = Answer(plan={"sql": bad}, sql=bad, result=QueryResult([{"name": "v"}], [[562.26]], 1, 1, 1), usage={})
    monkeypatch.setattr(agent, "_answer", lambda *a, **k: Answer(plan={"sql": good}, sql=good,
                                                                 result=QueryResult([{"name": "v"}], [[1183.93]], 1, 1, 1),
                                                                 usage={}))
    monkeypatch.setattr(agent, "_judge", lambda *a, **k: (_ for _ in ()).throw(AssertionError("judge not needed")))
    out = agent._second_opinion(first, q, [], None, {}, lambda t: None, None)
    assert out.plan["sql"] == good and out.plan["verification"]["choice"] == "B"
    assert "breaks a rule" in out.plan["verification"]["note"]


# ---- 2026-11-26: fixes made in code instead of another model round --------------------------------------------------

def test_background_macro_is_filled_in():
    sql = f"SELECT app_label, count() FROM {T} WHERE {P} AND app_label NOT IN BACKGROUND_LABELS GROUP BY app_label"
    out = agent.expand_macros(sql)
    assert "NOT IN ('SSL', 'QUIC_AwareData'" in out and "BACKGROUND_LABELS" not in out
    assert agent.expand_macros(sql.replace("BACKGROUND_LABELS", "(BACKGROUND_LABELS)")).count("'SSL'") == 1
    assert agent.expand_macros(f"SELECT count() FROM {T} WHERE {P}") is None


def test_identified_filter_on_traffic_is_removed_in_code():
    q = "top apps in karachi by data last week"
    where = (f"SELECT app_label AS app, sum(c2s_byte_num + s2c_byte_num) AS v FROM {T} WHERE {W} AND "
             "position(subscriber_id, '_') = 0 AND client_location = 'Karachi Pakistan' GROUP BY app")
    fixed = agent.fix_identified_traffic(q, where)
    assert "position(subscriber_id" not in fixed and "client_location = 'Karachi Pakistan'" in fixed
    hidden = (f"SELECT app_label AS app, sumIf(c2s_byte_num + s2c_byte_num, position(subscriber_id, '_') = 0) AS v, "
              f"uniqExactIf(subscriber_id, position(subscriber_id, '_') = 0) AS users FROM {T} WHERE {W} GROUP BY app")
    fixed = agent.fix_identified_traffic(q, hidden)
    assert "sum(c2s_byte_num + s2c_byte_num) AS v" in fixed and "uniqExactIf(subscriber_id, position" in fixed
    people = (f"SELECT subscriber_id, sum(c2s_byte_num) AS v FROM {T} WHERE {W} AND position(subscriber_id, '_') = 0 "
              "GROUP BY subscriber_id")
    assert agent.fix_identified_traffic("top 10 users by data last week", people) is None


def test_small_amounts_switch_to_a_smaller_unit():
    sql = (f"SELECT subscriber_id, round(sum(c2s_byte_num + s2c_byte_num) / 1e9, 2) AS volume_gb FROM {T} WHERE {W} "
           "GROUP BY subscriber_id ORDER BY volume_gb DESC LIMIT 10")
    out = agent.fix_small_unit(sql)
    assert "/ 1e6, 2) AS volume_mb" in out and "ORDER BY volume_mb DESC" in out
    assert "/ 1e3, 2) AS volume_kb" in agent.fix_small_unit(out)
    assert agent.fix_small_unit(sql.replace("ORDER BY", "HAVING volume_gb > 1 ORDER BY")) is None


def test_background_exclusion_and_tiebreak_are_added_in_code():
    sql = (f"SELECT app_label AS app, count() AS connections FROM {T} WHERE {P} AND client_location = 'Karachi Pakistan' "
           "GROUP BY app ORDER BY connections DESC LIMIT 10")
    out = agent.fix_background_excluded(sql, "top apps in karachi by connections yesterday")
    assert out.startswith(f"SELECT app_label AS app, count() AS connections FROM {T} WHERE app_label NOT IN ('SSL'")
    assert agent.fix_background_excluded(sql, "top apps in karachi including background traffic") is None
    sites = sql.replace("app_label AS app", "requested_server AS app")
    assert agent.fix_background_excluded(sites.replace("app_label", "requested_server"), "top sites") is None
    tied = agent.fix_tiebreak(sql.replace("count() AS connections", "uniqExactIf(subscriber_id, position(subscriber_id, '_') = 0) AS users").replace("ORDER BY connections", "ORDER BY users"))
    assert "ORDER BY users DESC, count() DESC LIMIT 10" in tied
    assert "ORDER BY connections DESC, sum(c2s_byte_num + s2c_byte_num) DESC LIMIT 10" in agent.fix_tiebreak(sql)
    assert agent.fix_tiebreak(sql.replace("ORDER BY connections DESC", "ORDER BY connections DESC, app")) is None


def test_self_check_is_skipped_when_the_second_opinion_runs(monkeypatch):
    import dataclasses
    monkeypatch.setattr(agent, "settings", dataclasses.replace(agent.settings, second_opinion="auto"))
    assert agent.second_opinion_wanted("compare tiktok and youtube data in karachi", None)


def test_metrics_prefix_becomes_the_formula():
    sql = (f"SELECT app_label AS app, metrics.users, metrics.connections AS c FROM {T} WHERE {P} GROUP BY app "
           "ORDER BY metrics.users DESC")
    out = agent.fix_metrics_prefix(sql)
    assert "uniqExactIf(subscriber_id, position(subscriber_id, '_') = 0) AS users" in out
    assert "count() AS c" in out and "ORDER BY users DESC" in out and "metrics." not in out


def test_how_many_answered_with_a_list_is_counted():
    q = "How many handsets were shared by more than one subscriber last week?"
    lst = (f"SELECT imei, uniqExact(subscriber_id) AS subs FROM {T} WHERE {W} AND imei != '' GROUP BY imei "
           "HAVING subs > 1 ORDER BY subs DESC LIMIT 50")
    out = agent.fix_count_of_list(q, lst)
    assert out.startswith("SELECT count() AS handsets\nFROM (\n") and "LIMIT 50" not in out and "HAVING subs > 1" in out
    days = f"SELECT toDate(start_time) AS day, count() FROM {T} WHERE {W} GROUP BY day"
    assert agent.fix_count_of_list("how many people used tiktok on every day of last week", days) is None
    assert agent.fix_count_of_list("top 10 users by data last week", lst.replace("imei", "subscriber_id")) is None


def test_ranking_follows_the_measure_named():
    q = "most used apps in karachi by data last week"
    sql = (f"SELECT app_label AS app, uniqExactIf(subscriber_id, position(subscriber_id, '_') = 0) AS users, count() AS "
           f"connections FROM {T} WHERE {W} GROUP BY app ORDER BY users DESC, connections DESC LIMIT 10")
    out = agent.fix_rank_measure(q, sql)
    assert "ORDER BY sum(c2s_byte_num + s2c_byte_num) DESC LIMIT 10" in out and "AS volume_gb" in out
    assert agent.fix_rank_measure("most used apps in karachi last week", sql) is None  # no measure named


def test_empty_group_is_left_out():
    sql = (f"SELECT multiIf(client_asn IN ('PMCL LDI IP TRANSIT'), 'Jazz', client_asn) AS isp, count() AS c FROM {T} "
           f"WHERE {P} GROUP BY isp ORDER BY c DESC LIMIT 10")
    out = agent.fix_empty_group(sql)
    assert "WHERE client_asn != '' AND" in out
    assert agent.fix_empty_group(out) is None


# ---- cycles 3 and 4 (2026-11-26) -----------------------------------------------------------------------------------

def test_percentage_above_100_is_sent_back():
    from ipdr.db import QueryResult
    q = "what percentage of jazz users in lahore used tiktok yesterday"
    bad = QueryResult([{"name": "share_pct"}], [[1954.73]], 1, 1, 1)
    assert "cannot be above 100" in agent.impossible_share(q, bad)
    assert agent.impossible_share(q, QueryResult([{"name": "share_pct"}], [[99.6]], 1, 1, 1)) is None
    assert agent.impossible_share("top apps", QueryResult([{"name": "users"}], [[1954]], 1, 1, 1)) is None


def test_in_pakistan_is_the_whole_country_not_the_unknown_city_value():
    q = "top 10 apps in pakistan by data in the last 30 days"
    sql = (f"SELECT app_label AS app, sum(c2s_byte_num + s2c_byte_num) AS v FROM {T} WHERE {W} AND "
           "client_location = 'Pakistan' AND app_label NOT IN ('SSL') GROUP BY app ORDER BY v DESC LIMIT 10")
    out = agent.fix_country_as_city(q, sql)
    assert "client_location" not in out and "app_label NOT IN ('SSL')" in out
    assert agent.fix_country_as_city("how many records have an unknown city yesterday", sql) is None


def test_impossible_percentage_loses_a_disagreement(monkeypatch):
    from ipdr.agent import Answer
    from ipdr.db import QueryResult
    q = "what percentage of jazz users in lahore used tiktok yesterday"
    first = Answer(plan={"sql": "SELECT 1"}, sql="SELECT 1", result=QueryResult([{"name": "share_pct"}], [[1954.73]], 1, 1, 1), usage={})
    monkeypatch.setattr(agent, "_answer", lambda *a, **k: Answer(plan={"sql": "SELECT 2"}, sql="SELECT 2",
                                                                 result=QueryResult([{"name": "share_pct"}], [[100.0]], 1, 1, 1), usage={}))
    monkeypatch.setattr(agent, "_judge", lambda *a, **k: (_ for _ in ()).throw(AssertionError("judge not needed")))
    out = agent._second_opinion(first, q, [], None, {}, lambda t: None, None)
    assert out.result.rows == [[100.0]]


# ---- cycle 4 re-check (2026-11-26): both queries made the same mistake, so the second opinion agreed -----------

LHR = "client_location = 'Lahore Pakistan'"
TT_COND = "app_label IN ('TikTok', 'TikTok_Live')"
USERS_ID = "uniqExactIf(subscriber_id, position(subscriber_id, '_') = 0)"


def test_per_user_average_counts_identified_records_only():
    q = "average connections per user in lahore yesterday"
    wrong = f"SELECT round(count() / {USERS_ID}, 2) AS avg_connections_per_user FROM {T} WHERE {P} AND {LHR}"
    out = agent.fix_per_user_numerator(q, wrong)
    assert f"round(countIf(position(subscriber_id, '_') = 0) / {USERS_ID}, 2)" in out
    assert agent.per_user_with_unidentified(q, wrong)
    assert agent.per_user_with_unidentified(q, out) is None
    data = f"SELECT round(sum(c2s_byte_num + s2c_byte_num) / 1e6 / {USERS_ID}, 2) AS mb_per_user FROM {T} WHERE {P}"
    assert "sumIf(c2s_byte_num + s2c_byte_num, position(subscriber_id, '_') = 0) / 1e6 /" in \
        agent.fix_per_user_numerator("average data per user yesterday", data)
    # already right, a total next to it, or a per-connection average: left alone
    right = f"SELECT countIf(position(subscriber_id, '_') = 0) / {USERS_ID} FROM {T} WHERE {P}"
    assert agent.fix_per_user_numerator(q, right) is None
    both = f"SELECT count() AS connections, {USERS_ID} AS users FROM {T} WHERE {P}"
    assert agent.fix_per_user_numerator(q, both) is None
    assert agent.fix_per_user_numerator("average connection duration per user", wrong) is None
    assert agent.fix_per_user_numerator("total connections in lahore", wrong) is None


def test_share_of_people_is_counted_in_people_not_data():
    q = "what percentage of jazz users in lahore used tiktok yesterday"
    wrong = (f"SELECT round(100 * sumIf(c2s_byte_num + s2c_byte_num, {TT_COND}) / sum(c2s_byte_num + s2c_byte_num), 2) "
             f"AS share_pct FROM {T} WHERE {P} AND {LHR}")
    out = agent.fix_people_share(q, wrong)
    assert out == (f"SELECT round(100 * uniqExactIf(subscriber_id, position(subscriber_id, '_') = 0 AND ({TT_COND})) / "
                   f"{USERS_ID}, 2) AS share_pct FROM {T} WHERE {P} AND {LHR}")
    conns = f"SELECT 100 * countIf({TT_COND}) / count() AS share_pct FROM {T} WHERE {P}"
    assert "uniqExactIf(subscriber_id, position(subscriber_id, '_') = 0 AND" in agent.fix_people_share(q, conns)
    assert check(q, wrong) == "people_share"
    # a share of data, or already people: left alone
    assert agent.fix_people_share("what percentage of jazz users' data in lahore was tiktok", wrong) is None
    assert agent.fix_people_share("what share of traffic of jazz users went to tiktok", wrong) is None
    ok = agent.fix_people_share(q, wrong)
    assert agent.fix_people_share(q, ok) is None and check(q, ok) is None


def test_connections_are_records_not_packets():
    q = "Average connections per user in Lahore in the last 7 days"
    wrong = (f"SELECT round(sumIf(c2s_pkt_num + s2c_pkt_num, position(subscriber_id, '_') = 0) / {USERS_ID}, 2) "
             f"AS avg_connections_per_user, {USERS_ID} AS users FROM {T} WHERE {P} AND {LHR}")
    out = agent.fix_packets_as_connections(q, wrong)
    assert out.startswith(f"SELECT round(countIf(position(subscriber_id, '_') = 0) / {USERS_ID}, 2)")
    assert "pkt_num" not in out
    assert check(q, wrong) == "packets_conn" and check(q, out) is None
    plain = f"SELECT sum(c2s_pkt_num + s2c_pkt_num) AS connections FROM {T} WHERE {P}"
    assert agent.fix_packets_as_connections("total connections in lahore yesterday", plain) == \
        f"SELECT count() AS connections FROM {T} WHERE {P}"
    # packets asked for: left alone
    assert agent.fix_packets_as_connections("packets per connection in lahore", plain) is None
    assert check("how many packets did connections in lahore send", plain) is None


def test_people_lists_leave_out_unidentified_records():
    from ipdr.db import QueryResult
    sql = (f"SELECT subscriber_id, any(loc) AS address FROM {T} WHERE {P} AND subscriber_id IN (SELECT subscriber_id "
           f"FROM {T} WHERE {P} AND app_label = 'TikTok') GROUP BY subscriber_id")
    res = QueryResult([{"name": "subscriber_id"}, {"name": "address"}],
                      [["bb18424251", "House 65"], ["2001:db8:2:6729::10_7365", ""]], 2, 1, 1)
    assert agent.unidentified_in_list(sql, res)
    out = agent.fix_list_identified(sql)
    assert out.startswith(f"SELECT subscriber_id, any(loc) AS address FROM {T} WHERE position(subscriber_id, '_') = 0 AND")
    assert not agent.unidentified_in_list(out, res)
    # the feedback check no longer skips a subquery IN (SELECT ...)
    assert "unidentified records" in agent.subscriber_shape("their addresses", sql, res)
    # a list of given numbers is left alone
    given = f"SELECT subscriber_id, any(loc) FROM {T} WHERE subscriber_id IN ('923001234567') GROUP BY subscriber_id"
    assert not agent.unidentified_in_list(given, res)


# ---- team decision 2026-11-27: every place comes from loc, never client_location -----------------------------------

def test_client_location_is_rewritten_to_loc():
    f = agent.fix_location_column
    assert f(f"SELECT count() FROM {T} WHERE {P} AND client_location = 'Karachi Pakistan'") == \
        f"SELECT count() FROM {T} WHERE {P} AND (endsWith(loc, ', Karachi Pakistan') OR endsWith(loc, ', Karachi'))"
    out = f(f"SELECT client_location, count() AS c FROM {T} WHERE {P} AND client_location NOT IN ('Pakistan', '') "
            "GROUP BY client_location ORDER BY c DESC")
    assert "client_location" not in out
    assert out.startswith("SELECT splitByString(', ', loc)[-1] AS city, count() AS c")
    assert "loc != '' AND splitByString(', ', loc)[-1] NOT IN ('Pakistan', '')" in out
    assert f(f"SELECT count() FROM {T} WHERE client_location != '' AND NOT endsWith(client_location, 'Pakistan')") == \
        f"SELECT count() FROM {T} WHERE loc != '' AND NOT endsWith(splitByString(', ', loc)[-1], 'Pakistan')"
    assert f(f"SELECT count() FROM {T} WHERE endsWith(loc, ', Lahore Pakistan')") is None


def test_in_pakistan_is_the_whole_country_also_in_the_loc_form():
    sql = f"SELECT count() FROM {T} WHERE {P} AND endsWith(loc, ', Pakistan')"
    assert "loc" not in agent.fix_country_as_city("connections in pakistan yesterday", sql)


def test_city_filters_suggested_to_the_ai_use_loc():
    from ipdr import catalog, concepts
    karachi = next(e for e in catalog.entities("top apps in karachi") if e.kind == "city")
    assert karachi.sql == "(endsWith(loc, ', Karachi Pakistan') OR endsWith(loc, ', Karachi'))"
    assert catalog.prompt_block().replace("never use client_location", "").count("client_location") == 0
    assert "client_location" not in concepts.ranking_sql("tiktok", "2026-11-01", "2026-11-02", "Lahore")
    from ipdr import dictionary
    assert "client_location" not in dictionary.string_columns() and "city" in dictionary.string_columns()
