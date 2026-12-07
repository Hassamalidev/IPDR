"""Short names for the team's definitions, used between the app and the AI.

The AI writes the query; these names stand for definitions it would otherwise spell out every time: who counts as a
user, which labels are TikTok, which stored names are PTCL, where a day starts in Pakistan time. Measured 2026-12-01:
a model that writes 15 tokens a second spent 66 s copying one query with its label lists. With the names, queries are
about a third as long, and a definition cannot be typed wrongly.

`compress` turns SQL or text with the full definitions into the short form (the data guide, examples, earlier queries
and corrections all go through it, so the AI sees one language). `expand` turns the AI's SQL back into plain ClickHouse
SQL, before any check or run. Every definition comes from the same places the rest of the app uses: the configured
table, semantic.yaml's rules, app_concepts.yaml and isps.yaml.
"""
from __future__ import annotations

import re
from datetime import date, timedelta
from functools import lru_cache

from . import concepts
from .config import settings

USERS = "uniqExactIf(subscriber_id, position(subscriber_id, '_') = 0)"
IDENTIFIED = "position(subscriber_id, '_') = 0"
BYTES = "c2s_byte_num + s2c_byte_num"


def _tz() -> str:
    return settings.timezone


def _words() -> dict[str, str]:
    """Names without arguments -> what they stand for."""
    tz = _tz()
    return {
        "USERS": USERS,
        "IDENTIFIED": IDENTIFIED,
        "BYTES": f"({BYTES})",
        "VOLUME_GB": f"round(sum({BYTES}) / 1e9, 2)",
        "VOLUME_MB": f"round(sum({BYTES}) / 1e6, 2)",
        "UPLOAD_GB": "round(sum(c2s_byte_num) / 1e9, 2)", "UPLOAD_MB": "round(sum(c2s_byte_num) / 1e6, 2)",
        "DOWNLOAD_GB": "round(sum(s2c_byte_num) / 1e9, 2)", "DOWNLOAD_MB": "round(sum(s2c_byte_num) / 1e6, 2)",
        "CITY": concepts.LOC_CITY,
        "AREA": "trim(splitByString(', ', loc)[3])",
        "ROAD": "trim(splitByString(', ', loc)[2])",
        "DAY": f"toDate(toDateTime(start_time, '{tz}'))",
        "HOUR": f"toHour(toDateTime(start_time, '{tz}'))",
        "LOCAL_TIME": f"toDateTime(start_time, '{tz}')",
        "APP_NAME": concepts.app_family_sql(),
        "ISP_NAME": concepts.isp_brand_sql(),
        "BACKGROUND_LABELS": "BACKGROUND_LABELS",  # filled in by the agent's own rule
    }


GUIDE = """\
short_names:  # Write these names in SQL instead of what they stand for; the system fills them in. Case matters.
  - "FROM records": the data table.
  - "DAYS('2026-11-03', '2026-11-09')": WHERE condition for those whole days in Pakistan time, both included. One day - \
DAYS('2026-11-09'). Every query has one in WHERE. Two periods side by side - WHERE covers both, then sumIf(BYTES, \
DAYS('...', '...')). Part of a day - DAYS('...') AND HOUR BETWEEN 0 AND 4.
  - USERS: the number of identified people (a measure, for SELECT / HAVING / ORDER BY).
  - "USERS_IF(APP('facebook'))": the number of identified people with such a record. Share of people - round(100 * USERS_IF(APP('facebook')) / USERS, 2) AS share_pct, with everyone in WHERE (do not filter the app there).
  - IDENTIFIED: condition, the record has an identified person. Only for lists of people and per-person values.
  - BYTES: bytes of one record, both directions. VOLUME_GB and VOLUME_MB: total data, rounded (measures). Only \
uploads - UPLOAD_GB, UPLOAD_MB (bytes: c2s_byte_num); only downloads - DOWNLOAD_GB, DOWNLOAD_MB (bytes: s2c_byte_num). \
Never a filter such as c2s_byte_num > 0. Sort by sum(BYTES), sum(c2s_byte_num) or sum(s2c_byte_num).
  - A port number in the question (port 993, port 853) is the whole filter: server_port = 993. Do not add an app or kind of app
for the service the port is named after.
  - count(): connections. "Sessions", "hits", "visits", "times" mean this too.
  - "APP('tiktok')": condition, every label of that app. "APP('whatsapp calls')": only that app's call label (calls, \
voice, video calls). "KIND('social_media')": condition, every label of that kind of \
app (the keys of app_concepts). APP_NAME: the app as one name per app, for SELECT and GROUP BY.
  - "ISP('ptcl')": condition, every stored name of that provider. ISP_NAME: the provider as one name per brand, for SELECT \
and GROUP BY (with client_asn != '').
  - "IN_CITY('Lahore')": condition, one city. CITY: the city, for SELECT and GROUP BY (with loc != '').
  - AREA: the area / neighbourhood / sector of the address (Model Town, Block B, Phase 1); ROAD: the street or road. For \
"areas of Lahore": GROUP BY AREA with IN_CITY('Lahore') and loc != ''. Never group by the whole address for areas.
  - DAY, HOUR (0-23), LOCAL_TIME: the record's date, hour and time in Pakistan time.
  - LIST_OF(loc): all different values of a column for one group, as text (addresses, ISPs, IMSIs of a person).
  - "KM_FROM('923001234567')": the distance in km between each person's address and that person's (a measure, with GROUP BY \
subscriber_id). For near, nearest, nearby, around, close to, neighbours of a person. Also for a point - KM_FROM('73.01,33.70').
  - app_label NOT IN BACKGROUND_LABELS: leaves out background traffic.
  Example - top 10 apps in Lahore by data from 3 to 9 Nov:
    SELECT APP_NAME AS app, VOLUME_GB AS volume_gb, USERS AS users FROM records
    WHERE DAYS('2026-11-03', '2026-11-09') AND IN_CITY('Lahore') AND app_label NOT IN BACKGROUND_LABELS
    GROUP BY app ORDER BY sum(BYTES) DESC LIMIT 10
  Example - top 5 TikTok users with their address:
    SELECT subscriber_id, VOLUME_MB AS volume_mb, count() AS connections, LIST_OF(loc) AS address FROM records
    WHERE DAYS('2026-11-09') AND IDENTIFIED AND APP('tiktok') GROUP BY subscriber_id ORDER BY sum(BYTES) DESC LIMIT 5
  Example - 5 people nearest to AB12345678 with their address and data (the person is left out, nearest first):
    SELECT subscriber_id, LIST_OF(loc) AS address, LIST_OF(client_asn) AS isp, VOLUME_MB AS volume_mb, KM_FROM('AB12345678') AS km
    FROM records WHERE DAYS('2026-11-03', '2026-11-09') AND IDENTIFIED AND subscriber_id != 'AB12345678'
    GROUP BY subscriber_id ORDER BY km LIMIT 5
  Example - how many people used Netflix in Multan (one number, no GROUP BY):
    SELECT USERS AS users FROM records WHERE DAYS('2026-11-09') AND IN_CITY('Multan') AND APP('netflix')
  Example - how many people used more than 2 GB in total (a condition on each person is HAVING inside, never WHERE):
    SELECT count() AS users FROM (SELECT subscriber_id FROM records WHERE DAYS('2026-11-03', '2026-11-09') AND IDENTIFIED
    GROUP BY subscriber_id HAVING sum(BYTES) > 2e9)
  Example - how many people in Sukkur never used Facebook (and: used A and B, used A but not B):
    SELECT count() AS users FROM (SELECT subscriber_id FROM records WHERE DAYS('2026-11-09') AND IDENTIFIED AND IN_CITY('Sukkur')
    GROUP BY subscriber_id HAVING countIf(APP('facebook')) = 0)
  Example - how many people were active on every day of a week:
    SELECT count() AS users FROM (SELECT subscriber_id FROM records WHERE DAYS('2026-11-03', '2026-11-09') AND IDENTIFIED
    GROUP BY subscriber_id HAVING uniqExact(DAY) = 7)
  Example - top 5 TikTok users in Quetta and how much of each one's own data was TikTok (pick by TikTok, share of all):
    SELECT subscriber_id, round(sumIf(BYTES, APP('tiktok')) / 1e6, 2) AS tiktok_mb, round(100 * sumIf(BYTES, APP('tiktok')) / sum(BYTES), 2) AS tiktok_pct
    FROM records WHERE DAYS('2026-11-09') AND IN_CITY('Quetta') AND subscriber_id IN (SELECT subscriber_id FROM records
    WHERE DAYS('2026-11-09') AND IN_CITY('Quetta') AND IDENTIFIED AND APP('tiktok') GROUP BY subscriber_id ORDER BY sum(BYTES) DESC LIMIT 5)
    GROUP BY subscriber_id ORDER BY tiktok_mb DESC
  Example - how many people in Sukkur used more data than the average person there (same unit on both sides):
    SELECT count() AS users FROM (SELECT subscriber_id FROM records WHERE DAYS('2026-11-09') AND IN_CITY('Sukkur') AND IDENTIFIED
    GROUP BY subscriber_id HAVING sum(BYTES) > (SELECT avg(b) FROM (SELECT sum(BYTES) AS b FROM records WHERE DAYS('2026-11-09')
    AND IN_CITY('Sukkur') AND IDENTIFIED GROUP BY subscriber_id)))
  Example - which sites did the heaviest Snapchat user in Sukkur visit most (the subquery only picks the person):
    SELECT requested_server AS website, VOLUME_MB AS volume_mb, count() AS connections FROM records WHERE DAYS('2026-11-09')
    AND requested_server != '' AND subscriber_id = (SELECT subscriber_id FROM records WHERE DAYS('2026-11-09') AND IN_CITY('Sukkur')
    AND IDENTIFIED AND APP('snapchat') GROUP BY subscriber_id ORDER BY sum(BYTES) DESC LIMIT 1)
    GROUP BY website ORDER BY sum(BYTES) DESC LIMIT 10
  Example - upload share of Instagram data in Swat (what part of Instagram's own traffic was upload):
    SELECT round(100 * sum(c2s_byte_num) / sum(BYTES), 2) AS upload_share_pct FROM records WHERE DAYS('2026-11-09') AND IN_CITY('Swat')
    AND APP('instagram')
  Example - in how many cities did Snapchat have more than 300 users (count the groups that pass):
    SELECT count() AS cities FROM (SELECT CITY AS city FROM records WHERE DAYS('2026-11-09') AND APP('snapchat') AND loc != ''
    AND endsWith(loc, ' Pakistan') GROUP BY city HAVING USERS > 300)
  Example - average data per user of each ISP (identified traffic by identified people):
    SELECT ISP_NAME AS isp, round(sumIf(BYTES, IDENTIFIED) / USERS / 1e6, 2) AS avg_mb_per_user FROM records
    WHERE DAYS('2026-11-09') AND client_asn != '' GROUP BY isp ORDER BY avg_mb_per_user DESC LIMIT 20
  Example - share of Zong in all data of Quetta (the whole stays in WHERE, the part goes into sumIf):
    SELECT round(100 * sumIf(BYTES, ISP('zong')) / sum(BYTES), 2) AS share_pct FROM records WHERE DAYS('2026-11-09') AND IN_CITY('Quetta')
  Example - people and connections per hour of the day:
    SELECT HOUR AS hour_of_day, USERS AS users, count() AS connections FROM records WHERE DAYS('2026-11-09') GROUP BY hour_of_day
    ORDER BY hour_of_day
  Example - this week against the week before, per app (both periods in WHERE, one column each):
    SELECT APP_NAME AS app, round(sumIf(BYTES, DAYS('2026-11-03', '2026-11-09')) / 1e9, 2) AS volume_gb_this_week,
    round(sumIf(BYTES, DAYS('2026-10-27', '2026-11-02')) / 1e9, 2) AS volume_gb_week_before FROM records
    WHERE DAYS('2026-10-27', '2026-11-09') AND app_label NOT IN BACKGROUND_LABELS GROUP BY app ORDER BY volume_gb_this_week DESC LIMIT 20
  Example - Facebook users in two cities, side by side, with their share of all users there:
    SELECT CITY AS city, USERS_IF(APP('facebook')) AS facebook_users, USERS AS all_users,
    round(100 * USERS_IF(APP('facebook')) / USERS, 2) AS share_pct FROM records
    WHERE DAYS('2026-11-09') AND (IN_CITY('Gujrat') OR IN_CITY('Sahiwal')) GROUP BY city ORDER BY city\
"""


# ---- names of apps, kinds of app and providers ---------------------------------------------------------------------

def _quote(values) -> str:
    return "(" + ", ".join("'" + v.replace("\\", "\\\\").replace("'", "\\'") + "'" for v in values) + ")"


def _key(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (name or "").lower())


@lru_cache(maxsize=1)
def _lists() -> tuple[dict, dict, dict]:
    """(apps, kinds, isps): lower-case key without punctuation -> stored values."""
    kinds = {_key(k): c["labels"] for k, c in concepts.catalogue().items() if c["labels"]}
    apps: dict[str, list[str]] = {}
    for name, labs in concepts.app_names().items():
        apps.setdefault(_key(name), list(labs))
    for name, labs in concepts.app_families().items():
        apps[_key(name)] = list(labs)
    isps = {}
    for name, c in concepts.isp_catalogue().items():
        if c["asn"]:
            for w in [name, *c["words"]]:
                isps.setdefault(_key(w), c["asn"])
    return apps, kinds, isps


@lru_cache(maxsize=1)
def _by_values() -> tuple[dict, dict]:
    """The other way round: set of labels -> APP/KIND name, set of stored provider names -> ISP name."""
    labels: dict[frozenset, str] = {}
    for key, c in concepts.catalogue().items():
        if c["labels"]:
            labels[frozenset(c["labels"])] = f"KIND('{key}')"
    for name, labs in sorted(concepts.app_names().items(), key=lambda x: len(x[0])):
        key = frozenset(labs)
        if len(labs) > 1 and (key not in labels or key not in [frozenset(c["labels"]) for c in concepts.catalogue().values()]):
            labels.setdefault(key, f"APP('{name}')")
    for key, c in concepts.catalogue().items():  # an app that is also a concept (tiktok) reads better as an app
        if c["labels"] and _key(key) in _lists()[0] and set(_lists()[0][_key(key)]) == set(c["labels"]):
            labels[frozenset(c["labels"])] = f"APP('{key}')"
    for name, labs in concepts.app_families().items():
        labels.setdefault(frozenset(labs), f"APP('{name.lower()}')")
    isps = {frozenset(c["asn"]): f"ISP('{name}')" for name, c in concepts.isp_catalogue().items() if c["asn"]}
    return labels, isps


# ---- expand: the AI's SQL -> plain SQL -----------------------------------------------------------------------------

_TOKEN = re.compile(r"'(?:[^'\\]|\\.|'')*'|`[^`]*`|\"[^\"]*\"|[A-Za-z_]\w*|\s+|.", re.S)
_CALLS = {"DAYS", "APP", "KIND", "ISP", "IN_CITY", "LIST_OF", "USERS_IF", "KM_FROM"}


class ShorthandError(Exception):
    pass


def _arguments(tokens: list[str], i: int) -> tuple[list[str], int] | None:
    """The arguments of a call whose '(' is the next token after i (spaces allowed): (arguments, index after ')')."""
    j = i + 1
    while j < len(tokens) and tokens[j].isspace():
        j += 1
    if j >= len(tokens) or tokens[j] != "(":
        return None
    depth, args, cur = 1, [], ""
    j += 1
    while j < len(tokens):
        t = tokens[j]
        if t == "(":
            depth += 1
        elif t == ")":
            depth -= 1
            if depth == 0:
                return [a.strip() for a in [*args, cur] if a.strip()], j + 1
        elif t == "," and depth == 1:
            args.append(cur)
            cur = ""
            j += 1
            continue
        cur += t
        j += 1
    return None


def _text(arg: str) -> str:
    a = arg.strip()
    return a[1:-1].replace("\\'", "'").replace("''", "'") if len(a) > 1 and a[0] == a[-1] and a[0] in "'\"" else a


def _days(args: list[str]) -> str:
    try:
        first = date.fromisoformat(_text(args[0])[:10])
        last = date.fromisoformat(_text(args[1])[:10]) if len(args) > 1 else first
    except (ValueError, IndexError):
        raise ShorthandError("DAYS needs real dates, e.g. DAYS('2026-11-03', '2026-11-09')") from None
    if last < first:
        first, last = last, first
    tz = _tz()
    return (f"start_time >= toUnixTimestamp('{first} 00:00:00', '{tz}') AND start_time < "
            f"toUnixTimestamp('{last + timedelta(days=1)} 00:00:00', '{tz}')")


def _coordinate(text: str, i: int) -> str:
    return f"toFloat64OrZero(splitByChar(',', {text})[{i}])"


def _km_from(args: list[str], days: str) -> str:
    """Kilometres between each group's address (geo is 'lon,lat') and one person's, or a 'lon,lat' point."""
    from . import context

    where = _text(args[0]).strip()
    if re.fullmatch(r"-?\d+(\.\d+)?\s*,\s*-?\d+(\.\d+)?", where):
        point = f"'{where}'"
    else:
        if not days:
            raise ShorthandError("KM_FROM needs DAYS(...) in the same query")
        ids = [f for _, stored in context.phones(where) for f in context.phone_forms(stored)] or [where]
        point = (f"(SELECT any(geo) FROM {settings.full_table} WHERE {days} AND subscriber_id IN {_quote(ids)} AND "
                 "geo != '')")
    own = "anyIf(geo, geo != '')"
    return (f"round(greatCircleDistance({_coordinate(own, 1)}, {_coordinate(own, 2)}, {_coordinate(point, 1)}, "
            f"{_coordinate(point, 2)}) / 1000, 3)")


def _call(name: str, args: list[str], days: str = "") -> str:
    if name == "DAYS":
        return _days(args)
    if name == "KM_FROM":
        if not args:
            raise ShorthandError("KM_FROM needs a subscriber")
        return _km_from(args, days)
    if name == "LIST_OF":
        col = args[0] if args else "loc"
        empty = f"{col} != ''"
        return f"arrayStringConcat(arraySort(groupUniqArrayIf({col}, {empty})), ' | ')"
    if not args:
        raise ShorthandError(f"{name} needs a name")
    if name == "USERS_IF":
        cond = ", ".join(args)
        cond = f"({cond})" if re.search(r"(?i)\bOR\b", re.sub(r"'(?:[^'\\]|\\.)*'", "", cond)) else cond
        return f"uniqExactIf(subscriber_id, {IDENTIFIED} AND {cond})"
    if name == "IN_CITY":
        cities = [re.sub(r"(?i)\s+pakistan$", "", _text(a)).strip() for a in args]
        if len(cities) == 1:
            return concepts.city_filter(f"{cities[0]} Pakistan")
        return f"{concepts.LOC_CITY} IN {_quote(f'{c} Pakistan' for c in cities)}"
    apps, kinds, isps = _lists()
    if name in ("KIND", "APP"):
        # A kind defined by app_category is filtered on app_category itself (VPN = Tunneling without SSL and STUN),
        # never on a list of labels typed out.
        keys = {_key(k): k for k in concepts.catalogue()}
        for k, c in concepts.catalogue().items():  # KIND('vpn'), APP('streaming'): the words people use
            for s in c["synonyms"]:
                keys.setdefault(_key(s), k)
        found_keys = [keys.get(_key(_text(a))) for a in args]
        if all(found_keys) and (name == "KIND" or not any(_key(_text(a)) in apps for a in args)) \
                and any(concepts.is_category(k) for k in found_keys):
            conds = [concepts.condition(k) for k in dict.fromkeys(found_keys)]
            return conds[0] if len(conds) == 1 else "(" + " OR ".join(conds) + ")"
    wanted: list[str] = []
    for a in args:
        raw, key = _text(a), _key(_text(a))
        if name == "ISP":
            found = isps.get(key)
            if found is None:
                from . import catalog
                found = [v for v, _ in (catalog.load().get("client_asn") or []) if v.lower() == raw.lower()] or [
                    v for v, _ in (catalog.load().get("client_asn") or []) if key and key in _key(v)]
        else:
            first, second = (kinds, apps) if name == "KIND" else (apps, kinds)
            found = first.get(key) or second.get(key)
            calls = re.fullmatch(r"(.+?)(calls?|voip|voice|calling|videocalls?)", key)
            if found is None and calls:  # APP('whatsapp calls'): only the call label of that app
                whole = first.get(calls.group(1)) or second.get(calls.group(1)) or []
                found = [lab for lab in whole if "voip" in lab.lower()] or None
            if found is None:
                from . import catalog
                stored = [v for v, _ in (catalog.load().get("app_label") or [])]
                found = [v for v in stored if v.lower() == raw.lower()] or [v for v in stored if key and _key(v).startswith(key)]
        if not found:
            what = {"ISP": "provider", "KIND": "kind of app", "APP": "app"}[name]
            raise ShorthandError(f"{name}('{raw}'): the data has no {what} of that name")
        wanted += [v for v in found if v not in wanted]
    return f"{'client_asn' if name == 'ISP' else 'app_label'} IN {_quote(wanted)}"


def _last_word(out: list[str]) -> str:
    for t in reversed(out):
        if not t.isspace():
            return t.upper()
    return ""


def _next_word(tokens: list[str], i: int) -> str:
    while i < len(tokens) and tokens[i].isspace():
        i += 1
    return tokens[i].upper() if i < len(tokens) else ""


_DAYS_OR = re.compile(r"\(?\s*DAYS\(([^()]*)\)(?:\s+OR\s+DAYS\(([^()]*)\))+\s*\)?", re.I)


def _days_or(m) -> str:
    """'(DAYS(a) OR DAYS(b))' -> one range over both AND the two days: the database is only read in one range, and the
    guard accepts it (2026-12-02: 'compare 8 Nov and 9 Nov' failed eight times on the OR)."""
    parts = re.findall(r"DAYS\(([^()]*)\)", m.group(0), re.I)
    dates = [d for p in parts for d in re.findall(r"\d{4}-\d{2}-\d{2}", p)]
    if len(dates) < 2:
        return m.group(0)
    ors = " OR ".join(f"DAYS({p})" for p in parts)
    return f"DAYS('{min(dates)}', '{max(dates)}') AND ({ors})"


def expand(sql: str, names: dict[str, str] | None = None) -> str:
    """Plain ClickHouse SQL for SQL written with the short names. SQL without any is returned unchanged.
    names: extra short names of this one question (LAST_ROWS: the rows of the last answer)."""
    sql = _DAYS_OR.sub(_days_or, sql or "")
    tokens = _TOKEN.findall(sql or "")
    words = {**_words(), **(names or {})}
    out: list[str] = []
    i = 0
    in_order = False
    days = ""  # the query's own period, for names that look something up
    for k, t in enumerate(tokens):
        if t == "DAYS" and (call := _arguments(tokens, k)):
            days = _days(call[0])
            break
    while i < len(tokens):
        t = tokens[i]
        upper = t.upper()
        if upper == "ORDER":
            in_order = True
        elif upper in ("LIMIT", "SELECT", "FROM", "WHERE"):
            in_order = False
        before = _last_word(out)
        if t in _CALLS and (call := _arguments(tokens, i)) and before not in ("AS", "."):
            args, after = call
            text = _call(t, [expand(a, names) if t in ("LIST_OF", "USERS_IF") else a for a in args], days)
            if t == "DAYS" and (before in ("NOT", "OR") or _next_word(tokens, after) == "OR"):
                text = f"({text})"
            out.append(text)
            i = after
            continue
        if t in words and before not in ("AS", ".") and _next_word(tokens, i + 1) not in ("(", "."):
            if in_order and t[:-3] in ("VOLUME", "UPLOAD", "DOWNLOAD"):
                part = {"V": BYTES, "U": "c2s_byte_num", "D": "s2c_byte_num"}[t[0]]
                out.append(f"sum({part})")  # sorted by the exact amount, not the rounded one
            else:
                out.append(words[t])
            i += 1
            continue
        if upper == "RECORDS" and before in ("FROM", "JOIN"):
            out.append(settings.full_table)
            i += 1
            continue
        out.append(t)
        i += 1
    text = "".join(out).replace("sum((c2s_byte_num + s2c_byte_num))", f"sum({BYTES})").replace(
        "sumIf((c2s_byte_num + s2c_byte_num),", f"sumIf({BYTES},")
    # NOT APP('x') in the form the checks know: app_label NOT IN (...).
    return re.sub(r"(?i)\bNOT\s+(app_label|client_asn)\s+IN\b", r"\1 NOT IN", text)


# ---- compress: plain SQL or text -> short names --------------------------------------------------------------------

def _compress_days(m) -> str:
    a, b = m.group(1), m.group(2)
    if a.startswith("<"):
        return "DAYS('<first day>', '<last day>')"
    try:
        last = date.fromisoformat(b[:10]) - timedelta(days=1)
    except ValueError:
        return m.group(0)
    return f"DAYS('{a[:10]}')" if last.isoformat() == a[:10] else f"DAYS('{a[:10]}', '{last}')"


def _values(text: str) -> frozenset:
    return frozenset(v.replace("\\'", "'") for v in re.findall(r"'((?:[^'\\]|\\.)*)'", text))


def _compress_list(m) -> str:
    column, inside = m.group(1).lower(), m.group(2)
    if inside.startswith("<"):
        return "ISP('<ISP>')" if column == "client_asn" else "APP('<app>')" if "kind" not in inside else "KIND('<kind>')"
    labels, isps = _by_values()
    return (isps if column == "client_asn" else labels).get(_values(inside)) or m.group(0)


@lru_cache(maxsize=1)
def _patterns(_tz_name: str = "") -> list[tuple[re.Pattern, object]]:
    tz = re.escape(_tz())
    s = r"\s*"

    def rx(sql: str) -> re.Pattern:
        """A pattern for a fixed expression that does not mind spacing."""
        parts = re.findall(r"'[^']*'|\w+|[^\s\w]", sql)
        return re.compile(s.join(re.escape(p) for p in parts), re.I)

    stamp = rf"toUnixTimestamp\({s}'(\d{{4}}-\d\d-\d\d(?: 00:00:00)?|<start>|<end>)'{s},{s}'{tz}'{s}\)"
    return [
        (re.compile(r"round\(greatCircleDistance\((?:(?!greatCircleDistance).)*?(?:subscriber_id IN \(('[^']+')[^()]*\)|"
                    r"splitByChar\(',', ('-?[\d.]+\s*,\s*-?[\d.]+')\)).*?\) / 1000, 3\)", re.S),
         lambda m: f"KM_FROM({m.group(1) or m.group(2)})"),
        (re.compile(rf"start_time{s}>={s}{stamp}\s+AND\s+start_time{s}<{s}{stamp}", re.I), _compress_days),
        (rx(concepts.app_family_sql()), "APP_NAME"),
        (rx(concepts.isp_brand_sql()), "ISP_NAME"),
        # A kind defined by app_category, matched without its outer brackets (they may be a countIf's own), and
        # never right after NOT: NOT a AND b is (NOT a) AND b, not NOT KIND(...).
        *[(re.compile(r"(?<![\w.])(?<!NOT )" + rx(_unwrap(cond)).pattern + r"(?![\w])", re.I), f"KIND('{key}')")
          for cond, key in sorted(((concepts.condition(k), k) for k in concepts.catalogue() if concepts.is_category(k)),
                                  key=lambda x: -len(x[0]))],
        (re.compile(r"(?<![\w.])(app_label|client_asn)\s+IN\s*\(([^()]*)\)", re.I), _compress_list),
        (rx(USERS), "USERS"),
        (re.compile(rf"position\({s}subscriber_id{s},{s}'_'{s}\){s}={s}0", re.I), "IDENTIFIED"),
        (rx(f"round(sum({BYTES}) / 1e9, 2)"), "VOLUME_GB"),
        (rx(f"round(sum({BYTES}) / 1e6, 2)"), "VOLUME_MB"),
        (rx("round(sum(c2s_byte_num) / 1e9, 2)"), "UPLOAD_GB"),
        (rx("round(sum(c2s_byte_num) / 1e6, 2)"), "UPLOAD_MB"),
        (rx("round(sum(s2c_byte_num) / 1e9, 2)"), "DOWNLOAD_GB"),
        (rx("round(sum(s2c_byte_num) / 1e6, 2)"), "DOWNLOAD_MB"),
        (rx(BYTES), "BYTES"),
        (re.compile(rf"arrayStringConcat\({s}arraySort\({s}groupUniqArrayIf\({s}(\w+){s},{s}\1{s}!={s}''{s}\){s}\){s},{s}"
                    rf"' \| '{s}\)", re.I), r"LIST_OF(\1)"),
        (re.compile(rf"\(?{s}endsWith\({s}loc{s},{s}', ([^']*?) Pakistan'{s}\){s}OR{s}endsWith\({s}loc{s},{s}', \1'{s}\){s}\)?",
                    re.I), r"IN_CITY('\1')"),
        (re.compile(rf"endsWith\({s}loc{s},{s}', ([^']*?) Pakistan'{s}\)", re.I), r"IN_CITY('\1')"),
        (rx("splitByString(', ', loc)[-1]"), "CITY"),
        (rx("trim(splitByString(', ', loc)[3])"), "AREA"),
        (rx("trim(splitByString(', ', loc)[2])"), "ROAD"),
        (rx(f"toDate(toDateTime(start_time, '{_tz()}'))"), "DAY"),
        (rx(f"toHour(toDateTime(start_time, '{_tz()}'))"), "HOUR"),
        (rx(f"toDateTime(start_time, '{_tz()}')"), "LOCAL_TIME"),
    ]


def _unwrap(cond: str) -> str:
    """'(a AND b)' -> 'a AND b' when the outer brackets enclose the whole condition."""
    if not (cond.startswith("(") and cond.endswith(")")):
        return cond
    depth = 0
    for i, ch in enumerate(cond):
        depth += ch == "("
        depth -= ch == ")"
        if depth == 0 and i < len(cond) - 1:
            return cond
    return cond[1:-1]


def compress(text: str, names: dict[str, str] | None = None) -> str:
    out = text or ""
    for name, full in (names or {}).items():
        out = out.replace(full, name)
    for rx, rep in _patterns():
        out = rx.sub(rep, out)
    generic = _generic()
    if generic:
        out = re.sub(r"(app_label\s+NOT\s+IN)\s*\(([^()]*)\)",
                     lambda m: f"{m.group(1)} BACKGROUND_LABELS" if _values(m.group(2)) == generic else m.group(0), out,
                     flags=re.I)
    return re.sub(rf"\b{re.escape(settings.full_table)}\b", "records", out)


def _generic() -> frozenset:
    from . import dictionary
    return frozenset(dictionary.base().get("value_lists", {}).get("generic_labels", {}).get("list", []) or [])


def compress_all(value):
    """compress for every text inside lists and dicts (the data guide before it is written out)."""
    if isinstance(value, str):
        return compress(value)
    if isinstance(value, list):
        return [compress_all(v) for v in value]
    if isinstance(value, dict):
        return {k: compress_all(v) for k, v in value.items()}
    return value
