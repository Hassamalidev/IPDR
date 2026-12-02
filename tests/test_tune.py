"""Details are collected only for the rows shown, and only where that helps."""
import pytest

from ipdr import shorthand, sql_guard, tune

SEL = "subscriber_id, LIST_OF(loc) AS address, VOLUME_MB AS volume_mb, KM_FROM('AB12345678') AS km"


def full(sel=SEL, where="", order="km", tail="LIMIT 10", group="subscriber_id"):
    return sql_guard.check(shorthand.expand(
        f"SELECT {sel} FROM records WHERE DAYS('2026-11-09') AND IDENTIFIED {where} GROUP BY {group} ORDER BY {order} {tail}"))


def test_ranks_first():
    new = tune.late_details(full())
    inner = new[new.index("AND subscriber_id IN (SELECT"):]
    assert "groupUniqArray" not in inner and new.count("groupUniqArray") == 1 and new.rstrip().endswith("LIMIT 10")
    sql_guard.check(new)


@pytest.mark.parametrize("kw", [
    {"where": "AND IN_CITY('Karachi')"}, {"where": "AND subscriber_id IN ('a', 'b')"},
    {"order": "address"}, {"sel": "subscriber_id, VOLUME_MB AS volume_mb", "order": "volume_mb"},
    {"sel": "CITY AS city, LIST_OF(client_asn) AS isp", "group": "city", "order": "city"},
    {"sel": "subscriber_id, LIST_OF(loc) AS address, length(address) AS n", "order": "n"},
])
def test_left_alone(kw):
    sql = full(**kw)
    assert tune.late_details(sql) == sql


def test_odd_sql_is_left_alone():
    for sql in ("", "SELECT 1", "SELECT groupArray(x) FROM (SELECT 1 AS x)", "WITH a AS (SELECT 1) SELECT groupArray(1) FROM a"):
        assert tune.late_details(sql) == sql
