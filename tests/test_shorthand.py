"""The short names mean exactly what the full definitions mean, both ways."""
import re

import pytest

from ipdr import concepts, dictionary, lean, shorthand, sql_guard
from ipdr.config import settings


def squeeze(s):
    return re.sub(r"\s+", " ", s).strip()


def test_expand_a_whole_query():
    got = squeeze(shorthand.expand(
        "SELECT APP_NAME AS app, USERS AS users, VOLUME_GB AS volume_gb FROM records WHERE DAYS('2026-11-03', '2026-11-09') "
        "AND IN_CITY('Lahore') AND APP('tiktok') AND ISP('ptcl') GROUP BY app ORDER BY VOLUME_GB DESC LIMIT 10"))
    assert "FROM wms_dist.ntc_ssl_log WHERE start_time >= toUnixTimestamp('2026-11-03 00:00:00', 'Asia/Karachi') AND " \
           "start_time < toUnixTimestamp('2026-11-10 00:00:00', 'Asia/Karachi')" in got
    assert "endsWith(loc, ', Lahore Pakistan')" in got and concepts.app_family_sql() in got
    assert "uniqExactIf(subscriber_id, position(subscriber_id, '_') = 0) AS users" in got
    for lab in concepts.labels("tiktok"):
        assert f"'{lab}'" in got
    for asn in concepts.isp_catalogue()["PTCL"]["asn"]:
        assert f"'{asn}'" in got
    assert got.endswith("ORDER BY sum(c2s_byte_num + s2c_byte_num) DESC LIMIT 10")
    sql_guard.check(got)


def test_plain_sql_is_untouched():
    sql = ("SELECT app_label AS app, count() AS users FROM wms_dist.ntc_ssl_log WHERE start_time >= 1793000000 AND "
           "requested_server = 'USERS.com' AND loc LIKE '%CITY%' GROUP BY app")
    assert shorthand.expand(sql) == sql


def test_names_as_aliases_and_inside_text_stay():
    assert shorthand.expand("SELECT DAY AS DAY, 'HOUR' AS h") == "SELECT toDate(toDateTime(start_time, 'Asia/Karachi')) AS DAY, 'HOUR' AS h"


@pytest.mark.parametrize("short, full", [
    ("DAYS('2026-11-09')", "start_time >= toUnixTimestamp('2026-11-09 00:00:00', 'Asia/Karachi') AND start_time < "
                           "toUnixTimestamp('2026-11-10 00:00:00', 'Asia/Karachi')"),
    ("USERS", shorthand.USERS),
    ("IDENTIFIED", "position(subscriber_id, '_') = 0"),
    ("CITY", "splitByString(', ', loc)[-1]"),
    ("IN_CITY('Karachi')", "(endsWith(loc, ', Karachi Pakistan') OR endsWith(loc, ', Karachi'))"),
    ("LIST_OF(client_asn)", "arrayStringConcat(arraySort(groupUniqArrayIf(client_asn, client_asn != '')), ' | ')"),
    ("HOUR", "toHour(toDateTime(start_time, 'Asia/Karachi'))"),
])
def test_both_ways(short, full):
    assert shorthand.expand(short) == full
    assert shorthand.compress(full) == short


@pytest.mark.parametrize("key", list(concepts.catalogue()))
def test_every_kind_of_app_comes_back_the_same(key):
    if concepts.is_category(key):  # filtered on app_category itself, never a typed list of labels
        full = concepts.condition(key)
        short = shorthand.compress(full)
        assert f"KIND('{key}')" in short, short
        assert squeeze(shorthand.expand(short)).strip("()") == squeeze(full).strip("()")
        return
    full = f"app_label IN {concepts.sql_list(key)}"
    if not concepts.labels(key):
        pytest.skip("no labels")
    short = shorthand.compress(full)
    back = shorthand.expand(short)
    assert set(re.findall(r"'([^']+)'", back)) == set(concepts.labels(key)), short


def test_vpn_is_the_tunneling_category_without_ssl_and_stun():
    sql = shorthand.expand("SELECT USERS AS users FROM records WHERE DAYS('2026-11-09') AND KIND('vpn_proxy')")
    assert "(app_category = 'Tunneling' AND app_label NOT IN ('SSL', 'STUN'))" in sql
    assert "NordVPN" not in sql  # no typed list of labels
    assert shorthand.expand("SELECT 1 FROM records WHERE DAYS('2026-11-09') AND APP('vpn')") == \
        shorthand.expand("SELECT 1 FROM records WHERE DAYS('2026-11-09') AND KIND('vpn_proxy')")


def test_streaming_is_the_streaming_categories():
    sql = shorthand.expand("SELECT USERS AS users FROM records WHERE DAYS('2026-11-09') AND KIND('streaming')")
    assert "app_category IN ('Streaming', 'HTTP_Video', 'P2P_Video')" in sql


def test_a_category_kind_inside_count_if_keeps_its_brackets():
    full = ("SELECT countIf(app_category = 'Tunneling' AND app_label NOT IN ('SSL', 'STUN')) AS vpn_connections "
            "FROM wms_dist.ntc_ssl_log WHERE start_time >= toUnixTimestamp('2026-11-09 00:00:00', 'Asia/Karachi') AND "
            "start_time < toUnixTimestamp('2026-11-10 00:00:00', 'Asia/Karachi')")
    short = shorthand.compress(full)
    assert "countIf(KIND('vpn_proxy'))" in short, short
    assert "countIf((app_category = 'Tunneling' AND app_label NOT IN ('SSL', 'STUN')))" in shorthand.expand(short)


def test_not_before_a_category_condition_is_not_folded_into_kind():
    # NOT a AND b is (NOT a) AND b: it must not become NOT KIND(...), which would negate both
    text = "WHERE NOT app_category = 'Tunneling' AND app_label NOT IN ('SSL', 'STUN')"
    assert "KIND(" not in shorthand.compress(text)


@pytest.mark.parametrize("name", [n for n, c in concepts.isp_catalogue().items() if c["asn"]])
def test_every_provider_comes_back_the_same(name):
    c = concepts.isp_catalogue()[name]
    back = shorthand.expand(shorthand.compress(concepts.isp_filter(c)))
    assert set(re.findall(r"'((?:[^'\\]|\\.)+)'", back)) == set(c["asn"])


def test_every_builtin_example_survives_the_round_trip():
    for ex in dictionary.base()["examples"]:
        short = shorthand.compress(ex["sql"])
        back = shorthand.expand(short)
        assert len(short) < len(ex["sql"])
        back = re.sub(r"\(endsWith\(loc, ', ([^']+) Pakistan'\) OR endsWith\(loc, ', \1'\)\)", r"endsWith(loc, ', \1 Pakistan')", back)
        assert squeeze(back).replace("(c2s_byte_num + s2c_byte_num)", "c2s_byte_num + s2c_byte_num").replace(" ", "") == \
            squeeze(ex["sql"]).replace("(c2s_byte_num + s2c_byte_num)", "c2s_byte_num + s2c_byte_num").replace(" ", "") or \
            set(re.findall(r"'([^']+)'", back)) == set(re.findall(r"'([^']+)'", ex["sql"])), ex["question"]


def test_days_is_safe_next_to_or_and_not():
    assert shorthand.expand("NOT DAYS('2026-11-09')").startswith("NOT (start_time")
    assert shorthand.expand("DAYS('2026-11-09') OR x").startswith("(start_time")
    assert shorthand.expand("countIf(DAYS('2026-11-09'))").startswith("countIf(start_time >=")


def test_not_is_written_the_way_the_checks_know():
    from ipdr import agent
    sql = shorthand.expand("SELECT USERS AS users FROM records WHERE DAYS('2026-11-09') AND IN_CITY('Karachi') AND NOT KIND('vpn_proxy')")
    assert "app_label NOT IN (" in sql
    assert agent.negation_as_row_filter("how many karachi subscribers did not use any vpn yesterday", sql)


def test_bytes_arithmetic():
    assert shorthand.expand("sum(BYTES) / 1e9") == "sum(c2s_byte_num + s2c_byte_num) / 1e9"
    assert shorthand.expand("sumIf(BYTES, block_type > 0)") == "sumIf(c2s_byte_num + s2c_byte_num, block_type > 0)"
    assert shorthand.expand("max(BYTES * 2)") == "max((c2s_byte_num + s2c_byte_num) * 2)"


def test_a_city_matches_with_or_without_the_country():
    from ipdr import agent
    assert shorthand.compress("endsWith(loc, ', Multan Pakistan')") == "IN_CITY('Multan')"
    sql = "SELECT count() FROM t WHERE x AND endsWith(loc, ', Multan Pakistan') AND NOT endsWith(loc, ', Kabul Afghanistan')"
    fixed = agent.fix_city_endings(sql)
    assert "(endsWith(loc, ', Multan Pakistan') OR endsWith(loc, ', Multan'))" in fixed and "', Kabul Afghanistan')" in fixed
    assert agent.fix_city_endings(fixed) is None
    assert concepts.city_filter("Pakistan") == "endsWith(loc, ', Pakistan')"


def test_users_if():
    assert shorthand.expand("USERS_IF(block_type > 0)") == \
        "uniqExactIf(subscriber_id, position(subscriber_id, '_') = 0 AND block_type > 0)"
    got = shorthand.expand("round(100 * USERS_IF(APP('instagram') OR HOUR < 5) / USERS, 2)")
    assert "AND (app_label IN ('Instagram', 'Instagram_NonHTTP_Video') OR toHour(" in got and got.endswith("= 0), 2)")


def test_unknown_names_are_reported():
    with pytest.raises(shorthand.ShorthandError, match="no app of that name"):
        shorthand.expand("APP('zzzqqq')")
    with pytest.raises(shorthand.ShorthandError, match="real dates"):
        shorthand.expand("DAYS('last week')")


def test_table_follows_the_settings(monkeypatch):
    monkeypatch.setitem(settings.__dict__, "table", "other_log")
    assert shorthand.expand("SELECT count() FROM records") == "SELECT count() FROM wms_dist.other_log"
    assert shorthand.compress("FROM wms_dist.other_log") == "FROM records"


# ---- the short reply form ------------------------------------------------------------------------------------------

REPLY = """UNDERSTOOD: Which apps used the most data in Karachi on 9 Nov 2026?
```sql
SELECT APP_NAME AS app, VOLUME_GB AS volume_gb
FROM records
WHERE DAYS('2026-11-09') AND IN_CITY('Karachi')
GROUP BY app ORDER BY sum(BYTES) DESC LIMIT 5
```
TITLE: Top apps by data, Karachi, 9 Nov
NOTE: Total data of each app in Karachi."""


def test_reply_is_read():
    p = lean.parse(REPLY)
    assert p["status"] == "ok" and p["understood"].startswith("Which apps") and p["title"].startswith("Top apps")
    assert p["explanation"] == "Total data of each app in Karachi." and "wms_dist.ntc_ssl_log" in p["sql"]


def test_sql_is_seen_as_soon_as_it_is_complete():
    cut = REPLY.index("TITLE")
    assert lean.finished_sql(REPLY[:cut]).endswith("LIMIT 5")
    assert lean.finished_sql(REPLY[:REPLY.index("GROUP")]) == ""


@pytest.mark.parametrize("text, status", [
    ("CANNOT: The data has no age information.", "cannot_answer"),
    ("ASK: Which Model Town? | Users in Model Town, Lahore yesterday? | Users in Model Town, Karachi yesterday?", "clarify"),
])
def test_other_replies(text, status):
    p = lean.parse(text)
    assert p["status"] == status and p["message"]


def test_untidy_replies_are_still_read():
    for t in (REPLY.replace("UNDERSTOOD:", "**UNDERSTOOD:**").replace("TITLE:", "**TITLE:**"),
              REPLY.replace("```sql", "```"), REPLY.replace("```sql\n", "").replace("```\n", ""),
              REPLY[:REPLY.index("```\nTITLE")]):
        p = lean.parse(t)
        assert p and "wms_dist.ntc_ssl_log" in p["sql"] and p["sql"].rstrip().endswith("LIMIT 5"), t


def test_lookup_and_bad_name():
    assert lean.lookup("LOOKUP: requested_server = daraz") == ("requested_server", "daraz")
    assert lean.parse(REPLY.replace("IN_CITY('Karachi')", "APP('zzzqqq')"))["bad_name"]
    assert lean.parse("I am not sure what you mean.") is None


def test_no_tool_words_in_the_short_instructions():
    text = lean.instructions()
    assert not re.search(r"submit_answer|run_sql|find_values|cannot_answer", text)
    assert "submit" not in lean.feedback("Not accepted yet: add the city, test, and submit again.")


def test_every_example_of_the_guide_is_a_valid_query():
    from ipdr import agent
    found = re.findall(r"  Example - (.*?):\n((?:    .*\n?)+)", shorthand.GUIDE + "\n")
    assert len(found) >= 10
    for title, sql in found:
        full = shorthand.expand(" ".join(sql.split()))
        sql_guard.check(agent.expand_macros(full) or full)



def test_calls_of_an_app():
    assert shorthand.expand("APP('whatsapp calls')") == "app_label IN ('WhatsApp_VoIP')"
    assert shorthand.expand("APP('whatsapp_calls')") == "app_label IN ('WhatsApp_VoIP')"
    from ipdr import agent
    sql = shorthand.expand("SELECT USERS AS users FROM records WHERE DAYS('2026-11-09') AND APP('whatsapp')")
    assert "app_label IN ('WhatsApp_VoIP')" in agent.fix_call_labels("how many people made whatsapp calls yesterday", sql)
    assert agent.fix_call_labels("how many people used whatsapp yesterday", sql) is None


def test_two_days_joined_with_or():
    sql = shorthand.expand("SELECT DAY AS day, USERS AS users FROM records WHERE (DAYS('2026-11-08') OR DAYS('2026-11-09')) "
                           "AND IN_CITY('Karachi') AND APP('tiktok') GROUP BY day ORDER BY day")
    assert "'2026-11-08 00:00:00', 'Asia/Karachi') AND start_time < toUnixTimestamp('2026-11-10 00:00:00'" in sql
    sql_guard.check(sql)
