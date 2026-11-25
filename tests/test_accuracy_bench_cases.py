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
