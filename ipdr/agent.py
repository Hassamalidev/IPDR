from __future__ import annotations

import functools
import json
import logging
import os
import math
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date
from typing import Callable

from . import catalog, concepts, context, dialogue, dictionary, lean, llm, progress, retrieval, shorthand, sql_guard, store, tune, urdu
from .config import ROOT, settings
from .db import QueryError, QueryResult, db
from .llm import LLMConfig, LLMError, ToolCall


class AgentError(Exception):
    pass


class Cancelled(Exception):
    pass


@dataclass
class Answer:
    plan: dict
    sql: str | None = None
    result: QueryResult | None = None
    steps: list[str] = field(default_factory=list)
    usage: dict = field(default_factory=dict)
    tested: bool = False


StepFn = Callable[[str], None]
log = logging.getLogger(__name__)
_pool = ThreadPoolExecutor(max_workers=6)


def _tool_find_values(column: str, search: str, data_range: dict) -> str:
    allowed = dictionary.string_columns()
    if column in ("client_location", "client_geo"):
        column = "city"          # location is read from loc only; the city is its last part
    if column not in allowed:
        return f"Column {column} cannot be searched. Searchable: {', '.join(allowed)}."
    if column == "city":
        return _find_city(search, data_range)
    day = data_range.get("last_full_day") or date.today().isoformat()
    ids = [e for e in _safe(catalog.entities, search) or [] if e.kind in ("imsi", "imei", "ip")
           or (e.kind == "subscriber" and column != "subscriber_id")]
    if ids:
        e = ids[0]
        return (f"'{e.name}' is {'an IMSI (SIM)' if e.kind == 'imsi' else 'an IMEI (handset)' if e.kind == 'imei' else 'an IP address' if e.kind == 'ip' else 'a subscriber ID'}"
                f". Do not search for it: filter on it directly over the question's period: {e.sql}"
                + (f" ({e.note})" if e.note else "") + ". For 'which number / who has it': SELECT subscriber_id, "
                "count() AS connections ... WHERE <period> AND that filter GROUP BY subscriber_id ORDER BY connections DESC.")
    phone = context.phones(search) if column == "subscriber_id" else []
    if phone:
        search = phone[0][1]
    pattern = "%" + search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    sql = f"""
        SELECT {column} AS value, count() AS rows
        FROM {settings.full_table}
        WHERE start_time >= toUnixTimestamp('{day} 00:00:00', '{settings.timezone}')
          AND start_time <  toUnixTimestamp('{day} 00:00:00', '{settings.timezone}') + 86400
          AND {column} != '' AND {column} ILIKE {{pattern:String}}
        GROUP BY value ORDER BY rows DESC LIMIT 25"""
    res = db.cached_query(sql, max_rows=25, params={"pattern": pattern}, ttl=1800)
    if not res.rows and phone:
        return (f"{phone[0][0]} has no records on {day}, the only day searched here. It may have records on other "
                f"days: query the question's period with {context.phone_sql(phone)} and answer from that.")
    if not res.rows and (alike := catalog.values_like(column, search)):
        return (f"Values of {column} matching '{search}' (accents and punctuation ignored): "
                + ", ".join(repr(v) for v in alike) + ". Use the exact stored value.")
    if not res.rows:
        hint = concepts.hint_for(search)
        if hint:
            return f"No values of {column} contain '{search}' on {day}. {hint} Use that list."
        elsewhere = _find_elsewhere(column, search, day, allowed)
        if elsewhere:
            return f"No values of {column} contain '{search}' on {day}. {elsewhere}"
        return (f"No values of {column} contain '{search}' on {day}. Try a shorter or different spelling, "
                "another column, or a concept from app_concepts if the word describes a kind of app.")
    lines = [f"Values of {column} containing '{search}' on {day} (value: rows):"]
    lines += [f"{v!r}: {n}" for v, n in res.rows]
    if len(res.rows) == 25:
        lines.append("(Only the 25 most common are shown. Search with more specific text to narrow it.)")
    return "\n".join(lines)


def _find_city(search: str, data_range: dict) -> str:
    """City names, read from the last part of loc (the stored catalogue of them, then the data itself)."""
    day = data_range.get("last_full_day") or date.today().isoformat()
    pattern = "%" + search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    sql = f"""
        SELECT {concepts.LOC_CITY} AS value, count() AS rows
        FROM {settings.full_table}
        WHERE start_time >= toUnixTimestamp('{day} 00:00:00', '{settings.timezone}')
          AND start_time <  toUnixTimestamp('{day} 00:00:00', '{settings.timezone}') + 86400
          AND loc != '' AND {concepts.LOC_CITY} ILIKE {{pattern:String}}
        GROUP BY value ORDER BY rows DESC LIMIT 25"""
    res = db.cached_query(sql, max_rows=25, params={"pattern": pattern}, ttl=1800)
    found = [v for v, _ in res.rows] or catalog.values_like("client_location", search)
    if not found:
        return (f"No city contains '{search}' on {day}. Try another spelling; neighbourhoods are inside loc "
                "(loc ILIKE '%<area>%').")
    return ("Cities (the last part of loc) matching '" + search + "': " + ", ".join(repr(v) for v in found)
            + f". Filter one city with endsWith(loc, ', <value>'), several with {concepts.LOC_CITY} IN (...). "
            "Never use client_location.")


_OTHER_COLUMNS = ["city", "client_asn", "app_label", "app_category", "loc", "server_asn", "requested_server",
                  "server_location"]


def _find_elsewhere(column: str, search: str, day: str, allowed: list[str]) -> str:
    city = concepts.city_in(search)
    if city:
        return (f"'{search}' is a city: filter with {concepts.city_filter(city + ' Pakistan')} (the city is the last "
                "part of loc).")
    pattern = "%" + search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    for other in _OTHER_COLUMNS:
        if other == column or other not in allowed or other == "city":
            continue
        sql = f"""
            SELECT {other} AS value, count() AS rows
            FROM {settings.full_table}
            WHERE start_time >= toUnixTimestamp('{day} 00:00:00', '{settings.timezone}')
              AND start_time <  toUnixTimestamp('{day} 00:00:00', '{settings.timezone}') + 86400
              AND {other} != '' AND {other} ILIKE {{pattern:String}}
            GROUP BY value ORDER BY rows DESC LIMIT 5"""
        try:
            res = db.cached_query(sql, max_rows=5, params={"pattern": pattern}, ttl=1800, timeout=30)
        except QueryError:
            continue
        if res.rows:
            values = ", ".join(f"{v!r} ({n} rows)" for v, n in res.rows)
            return f"Found in {other} instead: {values}. Use that column."
    return ""


def _tool_run_sql(sql: str) -> str:
    sql = _safe(expand_macros, sql) or sql
    sql = _safe(fix_metrics_prefix, sql) or sql
    fixed = repair_measures(sql)
    fixed = _safe(fix_location_column, fixed or sql) or fixed
    checked = sql_guard.check(fixed or sql, max_rows=1000)
    res = db.cached_query(checked, max_rows=1000)
    preview = {
        "columns": [f"{c['name']} {c['type']}" for c in res.columns],
        "row_count": len(res.rows),
        "cut_off_at_limit": res.truncated,
        "first_rows": res.rows[:15],
        "seconds": round(res.elapsed_s, 2),
        "rows_read": res.rows_read,
    }
    if not res.rows:
        preview["note"] = "No rows. Check the names (find_values), the period and the filters."
    if fixed:
        preview["fixed_sql"] = fixed
        preview["note_on_measures"] = ("The system corrected the SQL (measure names written out, location read from "
                                       "loc instead of client_location): use fixed_sql from now on.")
    return json.dumps(preview, default=str)


def _run_tool(call: ToolCall, data_range: dict) -> tuple[ToolCall, str, bool]:
    if call.bad_args:
        return call, f"Error: the arguments were not valid JSON: {call.bad_args}", True
    try:
        if call.name == "find_values":
            return call, _tool_find_values(str(call.args.get("column", "")), str(call.args.get("search", "")), data_range), False
        if call.name == "run_sql":
            return call, _tool_run_sql(str(call.args.get("sql", ""))), False
        return call, f"Error: unknown tool {call.name}.", True
    except (sql_guard.GuardError, QueryError) as e:
        return call, f"Error: {e}", True


def _describe(call: ToolCall) -> str:
    if call.name == "find_values":
        search = str(call.args.get("search", "")).strip()
        column = call.args.get("column", "")
        return f"Looking up “{search}” in {column}" if search else f"Listing the most common values of {column}"
    if call.name == "run_sql":
        return "Testing the query"
    return "Working"


_JSON_BLOCK = re.compile(r"\{.*\}", re.S)
ANSWER_CACHE = os.environ.get("IPDR_ANSWER_CACHE", "1") != "0"
REVIEW_TURNS = 3


_SQL_BLOCK = re.compile(r"```(?:sql)?\s*(SELECT\b.*?)```", re.I | re.S)
_SQL_FIELD = re.compile(r"^\s*\**sql\**\s*:\s*(SELECT\b.*?)(?=^\s*\**(?:explanation|assumptions|chart|message|status|"
                        r"title|understood)\**\s*:|\Z)", re.I | re.M | re.S)
_TEXT_FIELD = re.compile(r"^\s*[-*]?\s*\**(understood|title|explanation|message|status)\**\s*:\s*(.+?)\s*$", re.I | re.M)


def _plan_from_text(text: str) -> dict | None:
    text = text or ""
    m = _JSON_BLOCK.search(text)
    if m:
        try:
            data = json.loads(m.group(0))
            if isinstance(data, dict) and "status" in data:
                return data
        except json.JSONDecodeError:
            pass
    sql = _SQL_BLOCK.search(text) or _SQL_FIELD.search(text)
    if not sql:
        return None
    fields = {k.lower(): v.strip().strip("\"'") for k, v in _TEXT_FIELD.findall(text)}
    return {"status": fields.get("status", "ok").lower() if fields.get("status", "ok").lower() in ("ok", "clarify", "cannot_answer") else "ok",
            "understood": fields.get("understood", ""), "title": fields.get("title", ""),
            "explanation": fields.get("explanation", ""), "message": fields.get("message", ""),
            "sql": sql.group(1).strip(), "assumptions": [], "chart": {}}


_MEASURE_SQL = {
    "users": "uniqExactIf(subscriber_id, position(subscriber_id, '_') = 0)",
    "connections": "count()",
    "volume_gb": "round(sum(c2s_byte_num + s2c_byte_num) / 1e9, 2)",
    "unidentified_connections": "countIf(position(subscriber_id, '_') > 0)",
}


def _split_top(text: str) -> list[str]:
    out, depth, quote, start = [], 0, "", 0
    for i, ch in enumerate(text):
        if quote:
            if ch == quote:
                quote = ""
        elif ch in "'\"`":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == "," and depth == 0:
            out.append(text[start:i])
            start = i + 1
    out.append(text[start:])
    return out


def _fix_multiif(sql: str) -> str | None:
    out, i, changed = [], 0, False
    low = sql.lower()
    while True:
        j = low.find("multiif(", i)
        if j < 0:
            out.append(sql[i:])
            break
        start = j + len("multiif(")
        depth, quote, k = 1, "", start
        while k < len(sql) and depth:
            ch = sql[k]
            if quote:
                if ch == quote:
                    quote = ""
            elif ch in "'\"`":
                quote = ch
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            k += 1
        if depth:
            return None
        inner = sql[start:k - 1]
        args = _split_top(inner)
        if len(args) >= 2 and len(args) % 2 == 0:
            col = re.search(r"\b(app_label|app_category|client_location|server_location|requested_server)\b", inner)
            inner = inner.rstrip() + f", {col.group(1) if col else repr('Other')}"
            changed = True
        out.append(sql[i:start] + inner + ")")
        i = k
    return "".join(out) if changed else None


_LOOSE_OR = re.compile(r"\bAND\s+(app_label\s+IN\s*\([^()]*\))\s+OR\s+(match\(\s*requested_server\s*,\s*'(?:[^'\\]|\\.)*'\s*\))",
                       re.I)


_TIME_HEAD = re.compile(r"^(\s*start_time\s*>=?\s*toUnixTimestamp\([^()]*\)\s+AND\s+start_time\s*<=?\s*"
                        r"toUnixTimestamp\([^()]*\)\s+AND\s+)(.+)$", re.I | re.S)
_WHERE_END = re.compile(r"\b(GROUP\s+BY|ORDER\s+BY|HAVING|LIMIT|SETTINGS)\b", re.I)


def _has_top_or(text: str) -> bool:
    depth, quote, i, low = 0, "", 0, text.lower()
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == "\\":
                i += 1
            elif ch == quote:
                quote = ""
        elif ch in "'\"`":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif depth == 0 and low.startswith(" or ", i):
            return True
        i += 1
    return False


def _fix_loose_or(sql: str) -> str | None:
    fixed = _LOOSE_OR.sub(lambda m: f"AND ({m.group(1)} OR {m.group(2)})", sql)
    w = re.search(r"\bWHERE\b", fixed, re.I)
    if w:
        tail = fixed[w.end():]
        end = _WHERE_END.search(tail)
        body, rest = (tail[:end.start()], tail[end.start():]) if end else (tail, "")
        head = _TIME_HEAD.match(body)
        if head and _has_top_or(" " + head.group(2)):
            filters = head.group(2).rstrip()
            fixed = fixed[:w.end()] + head.group(1) + "(" + filters + ")\n" + rest
    return fixed if fixed != sql else None


def _fix_one_arg_if(sql: str) -> str | None:
    out, i, changed = [], 0, False
    for m in re.finditer(r"\bsumIf\s*\(", sql):
        depth, j = 1, m.end()
        top_commas = 0
        while j < len(sql) and depth:
            ch = sql[j]
            if ch == "'":
                j = sql.find("'", j + 1)
                if j < 0:
                    return None
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            elif ch == "," and depth == 1:
                top_commas += 1
            j += 1
        if top_commas == 0 and m.start() >= i:
            out.append(sql[i:m.start()] + "countIf(")
            i = m.end()
            changed = True
    if not changed:
        return None
    out.append(sql[i:])
    return "".join(out)


_PERIOD_COND = re.compile(r"start_time\s*>=?\s*toUnixTimestamp\([^()]*\)\s+AND\s+start_time\s*<=?\s*toUnixTimestamp\([^()]*\)",
                          re.I)


def _fix_subquery_period(sql: str) -> str | None:
    m = _PERIOD_COND.search(sql)
    if not m:
        return None
    period = m.group(0)
    table = re.escape(settings.full_table)
    out, last, changed = [], 0, False
    for t in re.finditer(rf"\bFROM\s+{table}\b", sql, re.I):
        depth, j = 0, t.end()
        while j < len(sql):
            ch = sql[j]
            if ch == "'":
                k = sql.find("'", j + 1)
                j = k if k >= 0 else len(sql)
            elif ch == "(":
                depth += 1
            elif ch == ")":
                if depth == 0:
                    break
                depth -= 1
            j += 1
        body = sql[t.end():j]
        if re.search(r"(?i)\bstart_time\b", body) or j >= len(sql):
            continue
        w = re.match(r"(?is)(\s+WHERE\s+)", body)
        if w:
            tail = re.search(r"(?i)\b(GROUP\s+BY|ORDER\s+BY|LIMIT|HAVING|SETTINGS)\b", body[w.end():])
            cut = w.end() + (tail.start() if tail else len(body) - w.end())
            new_body = body[:w.end()] + f"{period} AND ({body[w.end():cut].rstrip()})" + (" " if tail else "") + body[cut:]
        else:
            tail = re.search(r"(?i)\b(GROUP\s+BY|ORDER\s+BY|LIMIT|HAVING)\b", body)
            cut = tail.start() if tail else len(body)
            new_body = body[:cut].rstrip() + f" WHERE {period} " + body[cut:]
        out.append(sql[last:t.end()] + new_body)
        last = j
        changed = True
    if not changed:
        return None
    out.append(sql[last:])
    return "".join(out)


def _fix_lookup_exclusions(sql: str) -> str | None:
    if not re.search(r"subscriber_id\s*(=\s*'|IN\s*\(\s*')", sql, re.I) or re.search(r"(?i)\bGROUP\s+BY\s+[^;]*client_location", sql):
        return None
    new = re.sub(r"(?i)\s+AND\s+client_location\s+NOT\s+IN\s*\([^()]*\)", "", sql)
    new = re.sub(r"(?i)\s+AND\s+client_location\s*(!=|<>)\s*''", "", new)
    new = re.sub(r"(?i)\s+AND\s+loc\s*!=\s*''\s+AND\s+splitByString\(\s*', '\s*,\s*loc\s*\)\[-1\]\s+NOT\s+IN\s*\([^()]*\)",
                 "", new)
    return new if new != sql else None


def _fix_nested_count(sql: str) -> str | None:
    """sum(count()) -> count(); sumIf(count(), c) -> countIf(c). ClickHouse refuses an aggregate inside an aggregate
    (ILLEGAL_AGGREGATION); the model wrote these for 'connections per user' and lost several rounds on them."""
    s = sql or ""
    new = re.sub(r"(?i)\bsum\s*\(\s*count\s*\(\s*\*?\s*\)\s*\)", "count()", s)
    new = re.sub(r"(?i)\bsumIf\s*\(\s*count\s*\(\s*\*?\s*\)\s*,\s*([^()]*(?:\([^()]*\)[^()]*)*)\)",
                 lambda m: f"countIf({m.group(1).strip()})", new)
    return new if new != s else None


def repair_measures(sql: str) -> str | None:
    orig = sql or ""
    sql = _fix_one_arg_if(orig) or orig
    sql = _fix_lookup_exclusions(sql) or sql
    sql = _fix_subquery_period(sql) or sql
    sql = re.sub(r"(?i)\bsum\s*\(\s*block_type\s*\)", "count()", sql)
    sql = _fix_nested_count(sql) or sql
    if sql != orig:
        return repair_measures(sql) or sql
    loose = _fix_loose_or(sql or "")
    sql = loose or sql
    fixed_if = _fix_multiif(sql or "") or loose
    sql = fixed_if or sql
    m = re.search(r"^\s*SELECT\s+(.*?)\s+FROM\s+(\(?)", sql or "", re.I | re.S)
    if not m or m.group(2) == "(":
        return fixed_if
    defined = {a.lower() for a in re.findall(r"(?i)\bAS\s+([A-Za-z_][A-Za-z0-9_]*)", sql)}
    items, changed = [], False
    for item in _split_top(m.group(1)):
        name = item.strip()
        if name.lower() in _MEASURE_SQL and name.lower() not in defined:
            items.append(f"{_MEASURE_SQL[name.lower()]} AS {name}")
            changed = True
        else:
            items.append(name)
    if changed:
        sql = sql[:m.start(1)] + ",\n       ".join(items) + sql[m.end(1):]
    tail = _fix_order_measures(sql)
    if tail:
        return tail
    return sql if changed else fixed_if


def _fix_order_measures(sql: str) -> str | None:
    defined = {a.lower() for a in re.findall(r"(?i)\bAS\s+([A-Za-z_][A-Za-z0-9_]*)", sql)}
    m = re.search(r"(?is)\b(ORDER\s+BY|HAVING)\b(.*?)(\bLIMIT\b|\bSETTINGS\b|$)", sql)
    if not m:
        return None
    clause = m.group(2)
    new = clause
    for name, expr in _MEASURE_SQL.items():
        if name not in defined:
            new = re.sub(rf"(?<![A-Za-z0-9_.]){name}(?![A-Za-z0-9_(])", expr, new)
    if new == clause:
        return None
    return sql[:m.start(2)] + new + sql[m.end(2):]


def fix_rounded_order(sql: str) -> str | None:
    import sqlglot
    from sqlglot import exp

    try:
        tree = sqlglot.parse_one(sql or "", read="clickhouse")
    except Exception:
        return None
    if not isinstance(tree, exp.Select):
        return None
    rounded = {a.alias: a.this.this.sql("clickhouse") for a in tree.expressions
               if isinstance(a, exp.Alias) and isinstance(a.this, exp.Round) and a.this.this is not None
               and not a.this.this.find(exp.Window) and "greatCircleDistance" not in a.this.this.sql("clickhouse")}
    if not rounded:
        return None
    last = None
    for m in re.finditer(r"(?i)\bORDER\s+BY\b", sql):
        before = sql[:m.start()]
        if before.count("(") == before.count(")"):
            last = m
    if last is None:
        return None
    end = re.search(r"(?i)\bLIMIT\b|;|$", sql[last.end():])
    clause = sql[last.end(): last.end() + end.start()]
    new = clause
    for alias, inner in rounded.items():
        new = re.sub(rf"(?<![\w.]){re.escape(alias)}(?![\w(])", f"({inner})", new)
    if new == clause:
        return None
    return sql[:last.end()] + new + sql[last.end() + end.start():]


_ASK_VOLUME = re.compile(r"(?<![a-z])(volume|volumne|usage|data|traffic|consumption|consume[sd]?|bandwidth|gb|mb|kb|"
                         r"bytes|downloads?|downloaded|uploads?|uploaded|kitna data)(?![a-z])")
_ASK_CONNECTIONS = re.compile(r"(?<![a-z])(connections?|times|hits|visits|visited|accessed|opened|sessions|requests|"
                              r"how often|kitni baar|baar)(?![a-z])")


def _safe(check, *args):
    try:
        return check(*args)
    except Exception as e:
        log.exception("check %s failed", getattr(check, "__name__", check))
        _debug("(check)", check_error=getattr(check, "__name__", str(check)), message=str(e)[:300])
        return None
_ASK_DURATION = re.compile(r"(?<![a-z])(time spent|duration|how long|longest|kitni der|"
                           r"spen[dt]s? (the )?(most |more |least )?time|hours spent|minutes spent)(?![a-z])")
_NUMBER_WORDS = {"one": 1, "three": 3, "five": 5, "ten": 10, "fifteen": 15, "twenty": 20, "fifty": 50, "hundred": 100}


def _measure_kind(text: str) -> str:
    t = text.lower()
    if re.search(r"byte|volume|upload|download|_gb|_mb|_kb", t):
        return "volume"
    if re.search(r"duration|hours|seconds", t):
        return "duration"
    if re.search(r"uniq|users", t):
        return "users"
    if re.search(r"count\(|connections", t):
        return "connections"
    return ""


def measure_or_limit_mismatch(question: str, sql: str, turns: list[dict] | None = None) -> str | None:
    q = (question or "").lower()
    s = sql or ""
    rank_context = q
    if turns and len(q.split()) <= 6:
        rank_context += " " + next((m.get("content", "").lower() for m in reversed(turns) if m.get("role") == "user"), "")
    if not (_RANKING.search(rank_context) or wants_subscriber_list(question)):
        return None
    problems = []
    asked = [k for k, rx in (("volume", _ASK_VOLUME), ("connections", _ASK_CONNECTIONS), ("duration", _ASK_DURATION))
             if rx.search(q)]
    people = r"(users?|people|subscribers|log|logon)"
    if not wants_subscriber_list(question) and re.search(
            rf"(?<![a-z])(by|most|more|number of|count of|how many|kitne|ziyada|zyada)\s+{people}(?![a-z])"
            rf"|(?<![a-z]){people}\s+(and|vs|versus|or)(?![a-z])|(?<![a-z])(and|vs|versus|or)\s+{people}(?![a-z])", q):
        asked.append("users")
    order = None
    for m in re.finditer(r"(?i)\bORDER\s+BY\b", s):
        before = s[:m.start()]
        if before.count("(") == before.count(")"):
            order = s[m.end():]
    if len(asked) == 1 and order:
        first = _split_top(re.split(r"(?i)\bLIMIT\b|;", order)[0])[0]
        kind = _measure_kind(first)
        if kind and kind != asked[0]:
            want = {"volume": "data volume: ORDER BY sum(c2s_byte_num + s2c_byte_num) DESC (upload: sum(c2s_byte_num), "
                              "download: sum(s2c_byte_num))",
                    "connections": "connections: ORDER BY count() DESC",
                    "duration": "time: ORDER BY sum(duration) DESC",
                    "users": "users: ORDER BY uniqExactIf(subscriber_id, position(subscriber_id, '_') = 0) DESC"}[asked[0]]
            problems.append(f"the question asks for the ranking by {want}, but the SQL orders by {first.strip()}")
    n = re.search(r"(?<![a-z])(?:top|first|pehle|ٹاپ)\s+(\d{1,4}|" + "|".join(_NUMBER_WORDS) + r")(?![a-z0-9])", q)
    lim = re.search(r"(?i)\bLIMIT\s+(\d+)\s*;?\s*$", s.strip())
    if n and lim:
        want_n = int(n.group(1)) if n.group(1).isdigit() else _NUMBER_WORDS[n.group(1)]
        if int(lim.group(1)) != want_n:
            problems.append(f"the question asks for the top {want_n}, but the SQL returns {lim.group(1)} rows: use "
                            f"LIMIT {want_n}")
    if not problems:
        return None
    return ("Not accepted yet: " + "; ".join(problems) + ". Fix it, keep everything else, state the measure and the "
            "number in the understood question and title, test, and submit again.")


_DEFAULT_RANK_THINGS = re.compile(r"(?<![a-z])(apps?|applications?|vpns?|isps?|operators?|networks?|cit(?:y|ies)|"
                                  r"categor(?:y|ies)|games?|messengers?)(?![a-z])")
_NATURAL_MEASURE = re.compile(r"(?<![a-z])(blocked|block|websites?|sites?|domains?|hosts?|hours?|time|when|peak|"
                              r"busiest|quietest|days?|daily|servers?|countr(?:y|ies))(?![a-z])")


def default_ranking_measure(question: str, sql: str, turns: list[dict] | None = None) -> str | None:
    q = (question or "").lower()
    names_nothing = not (_DEFAULT_RANK_THINGS.search(q) or concepts.match(q) or concepts.apps_in(q)
                         or _NATURAL_MEASURE.search(q)) and len(q.split()) <= 7
    if turns and (is_follow_up(question) or names_nothing):
        prev = next((m.get("content", "") for m in reversed(turns) if m.get("role") == "user"), "")
        q = f"{q} {prev.lower()}"
        question = f"{question} {prev}"
    if not (_RANKING.search(q) or "used the most" in q) or wants_subscriber_list(question) or _NATURAL_MEASURE.search(q):
        return None
    if not (_DEFAULT_RANK_THINGS.search(q) or concepts.match(q) or concepts.apps_in(q)):
        return None
    asked = [rx for rx in (_ASK_VOLUME, _ASK_CONNECTIONS, _ASK_DURATION) if rx.search(q)]
    if asked or re.search(r"(?<![a-z])(users?|people|subscribers)(?![a-z])", q):
        return None
    s = sql or ""
    order = None
    for m in re.finditer(r"(?i)\bORDER\s+BY\b", s):
        before = s[:m.start()]
        if before.count("(") == before.count(")"):
            order = s[m.end():]
    if not order or not re.search(r"(?i)\bGROUP\s+BY\b", s):
        return None
    first = _split_top(re.split(r"(?i)\bLIMIT\b|;", order)[0])[0]
    one_person = bool(re.search(r"subscriber_id\s*(IN\s*\(|=\s*')", s, re.I))
    want = "connections" if one_person else "users"
    if _measure_kind(first) in (want, "") or (one_person and _measure_kind(first) == "users"):
        return None
    how = ("ORDER BY count() DESC (one subscriber: users is always 1)" if one_person else
           "ORDER BY uniqExactIf(subscriber_id, position(subscriber_id, '_') = 0) DESC, count() DESC")
    return ("Not accepted yet: the question names no measure, so 'most used' follows the team's default: " + how +
            f". The SQL orders by {first.strip()}. Keep volume as an extra column if useful, fix the order, test, and "
            "submit again.")


_SMALL_UNIT = re.compile(r"(gb|mb|kb|volume|upload|download|hours|bytes)", re.I)


def rounded_to_zero(result) -> str | None:
    if result is None or not result.rows:
        return None
    for i, c in enumerate(result.columns):
        if not _SMALL_UNIT.search(c["name"]) or not any(t in str(c.get("type", "")) for t in ("Float", "Int", "Decimal")):
            continue
        vals = [r[i] for r in result.rows if isinstance(r[i], (int, float))]
        name = c["name"].lower()
        too_big_unit = re.search(r"(^|_)(gb|mb|hours)($|_)", name) and vals and max(abs(v) for v in vals) < 1
        if vals and (too_big_unit or sum(1 for v in vals if v == 0) >= len(vals) / 2):
            unit = ("minutes (sum(duration) / 6e4)" if "hours" in name else "KB (/ 1e3)" if "mb" in name
                    else "MB (/ 1e6), or KB (/ 1e3) if MB is still below 1")
            return (f"Not accepted yet: the values in {c['name']} are all below 1 (or 0), so they read as ties. Show "
                    f"them in {unit} with a matching name (volume_mb, volume_kb) and 2 decimals. Change only the unit: "
                    "keep the same rows, filters and ranking measure (if the ranking is by volume, ORDER BY the "
                    "unrounded sum). Do not mention the unit change in the understood question. Test, and submit again.")
    return None


def _normalize_plan(p: dict) -> dict:
    chart = p.get("chart") if isinstance(p.get("chart"), dict) else {}
    assumptions = [a for a in (p.get("assumptions") or []) if isinstance(a, dict) and a.get("label")]
    return {
        "understood": str(p.get("understood") or "").strip(),
        "status": p.get("status") if p.get("status") in ("ok", "clarify", "cannot_answer") else "ok",
        "title": str(p.get("title") or "").strip(),
        "sql": str(p.get("sql") or "").strip(),
        "explanation": str(p.get("explanation") or "").strip(),
        "assumptions": [{"label": str(a["label"]), "value": str(a.get("value", ""))} for a in assumptions],
        "chart": {k: str(chart.get(k) or "") for k in ("type", "x", "y", "series")},
        "message": str(p.get("message") or "").strip(),
        "choices": clean_choices(p.get("choices")),
    }


# ---- choices: other readings to click, and options for a clarifying question -------------------------------------

def clean_choices(raw, limit: int = 4) -> list[dict]:
    out, seen = [], set()
    for c in raw if isinstance(raw, list) else []:
        if isinstance(c, str):
            c = {"label": c[:40], "question": c}
        if not isinstance(c, dict):
            continue
        label = " ".join(str(c.get("label") or "").split())[:48]
        question = " ".join(str(c.get("question") or c.get("label") or "").split())[:300]
        if not label or not question or label.lower() in seen:
            continue
        seen.add(label.lower())
        out.append({"label": label, "question": question})
        if len(out) >= limit:
            break
    return out


_CHOICE_MEASURE = re.compile(
    r"(?<![a-z])(users?|people|persons?|subscribers?|log|data|volume|gb|mb|traffic|usage|download|upload|bytes|"
    r"connections?|hits|visits|times|sessions|duration|time spent|hours|minutes|kitne|kitna)(?![a-z])")
_CHOICE_PERIOD = re.compile(
    r"(?<![a-z])(today|yesterday|week|month|days?|weekend|hour|night|morning|evening|nov|november|oct|october|"
    r"\d{1,2}(st|nd|rd|th)?\s+(nov|oct)|kal|aaj|hafte|mahine|din)(?![a-z])|\d{4}-\d{2}-\d{2}")


def reading_choices(question: str, plan: dict, sql: str, turns: list[dict] | None = None) -> list[dict]:
    """Other sensible readings of the question, built in code (the model does not always offer them): which
    measure a ranking uses, the default period, and background traffic. Each is a complete question to ask."""
    q = " ".join((question or "").split())
    low = q.lower().rstrip("?. ")
    base = q.rstrip("?. ")
    s = (sql or "").lower()
    out: list[dict] = []
    ranking = bool(_RANKING.search(low) or "used the most" in low) and "group by" in s
    if ranking and not _CHOICE_MEASURE.search(low) and not wants_subscriber_list(question):
        clause = re.split(r"\blimit\b|;", s.rsplit("order by", 1)[-1])[0]
        order = (_split_top(clause) or [""])[0]  # the main sort key: "users, then connections" ranks by users
        if "uniqexact" not in order and "users" not in order:
            out.append({"label": "By number of people", "question": f"{base} by number of people"})
        if "byte_num" not in order and "volume" not in order:
            out.append({"label": "By data volume", "question": f"{base} by data volume"})
        if "count()" not in order and "connections" not in order:
            out.append({"label": "By connections", "question": f"{base} by number of connections"})
    if not turns and not _CHOICE_PERIOD.search(low) and "start_time" in s:
        out.append({"label": "Yesterday only", "question": f"{base} yesterday"})
        out.append({"label": "Last 30 days", "question": f"{base} in the last 30 days"})
    generic = (dictionary.base().get("value_lists", {}).get("generic_labels", {}).get("list", []) or [])[:3]
    if ranking and generic and re.search(r"app_label\s+not\s+in", s) and all(f"'{g.lower()}'" in s for g in generic):
        out.append({"label": "Including background traffic",
                    "question": f"{base}, including background traffic"})
    return out


def note_background_excluded(plan: dict, sql: str) -> dict:
    """When the SQL leaves background labels out of an app ranking, say so on the answer, naming them. The team
    could not tell that AmazonS3 / SSL were left out on purpose (2026-11-25)."""
    generic = dictionary.base().get("value_lists", {}).get("generic_labels", {}).get("list", []) or []
    s = sql or ""
    m = re.search(r"(?is)app_label\s+NOT\s+IN\s*\(([^)]*)\)", s)
    if not m:
        return plan
    left_out = [g for g in generic if f"'{g}'" in m.group(1)]
    if len(left_out) < 3:
        return plan
    shown = ", ".join(left_out[:5]) + (f" and {len(left_out) - 5} more" if len(left_out) > 5 else "")
    value = f"background traffic, not apps people open ({shown})"
    rest = [a for a in plan.get("assumptions") or []
            if not (a.get("label", "").lower().startswith("exclu") and re.search(r"background|generic|ssl|googleapi",
                                                                                   a.get("value", ""), re.I))]
    return {**plan, "assumptions": rest + [{"label": "Excluded", "value": value}]}


def merge_choices(model: list[dict], code: list[dict], limit: int = 4) -> list[dict]:
    return clean_choices(list(code) + list(model or []), limit)


_SHOW_WORDS = {"show", "display", "give", "see", "something", "anything", "interesting", "overview", "insight",
               "insights", "stats", "statistics", "report", "dashboard", "dikhao", "dikha", "batao", "kuch", "dekhna"}


def _is_vague(question: str) -> bool:
    q = question.lower()
    words = re.findall(r"[a-z']+", q)
    if not set(words) & _SHOW_WORDS:
        return False
    return (0 < len(words) <= 6 and not re.search(r"\d", q) and not _SUBJECT.search(q) and not _MEASURE_WORDS.search(q)
            and not concepts.match(q) and not concepts.apps_in(q) and not concepts.cities_in(q)
            and not context.operators(q) and not _UNAVAILABLE.search(q))


def _default_overview(question: str, data_range: dict, steps: list, usage: dict, say) -> Answer | None:
    from datetime import timedelta

    ps = context.periods(data_range)
    if "7d" not in ps:
        return None
    _, start, end = ps["7d"]
    generic = dictionary.base().get("value_lists", {}).get("generic_labels", {}).get("list", [])
    not_generic = ("\n  AND app_label NOT IN (" + ", ".join("'" + g.replace("'", "\\'") + "'" for g in generic) + ")"
                   if generic else "")
    tz = settings.timezone
    sql = (f"SELECT app_label AS app,\n       uniqExactIf(subscriber_id, position(subscriber_id, '_') = 0) AS users,\n"
           f"       count() AS connections,\n       round(sum(c2s_byte_num + s2c_byte_num) / 1e9, 2) AS volume_gb\n"
           f"FROM {settings.full_table}\n"
           f"WHERE start_time >= toUnixTimestamp('{start.isoformat()} 00:00:00', '{tz}')\n"
           f"  AND start_time <  toUnixTimestamp('{(end + timedelta(days=1)).isoformat()} 00:00:00', '{tz}')"
           f"{not_generic}\nGROUP BY app\nORDER BY users DESC, connections DESC\nLIMIT 20")
    say("Showing an overview: the most used apps")
    try:
        checked = sql_guard.check(sql)
        result = db.cached_query(tune.late_details(checked), timeout=settings.chat_query_seconds)
    except (sql_guard.GuardError, QueryError):
        return None
    if not result.rows:
        return None
    plan = {"understood": f"No specific question was asked, so this is an overview: the most used apps in Pakistan "
                          f"from {_fmt_period(start, end)}.",
            "status": "ok", "title": "Most used apps, last 7 days", "sql": sql,
            "explanation": "An overview, because the request named no app, place, period or measure. Ask about "
                           "anything more specific in your own words.",
            "assumptions": [{"label": "Measure", "value": "Identified users, then connections"},
                            {"label": "Excluded", "value": "background traffic"}],
            "chart": {"type": "bar", "x": "app", "y": "users", "series": ""}, "message": ""}
    return Answer(plan=align_period_text(plan, sql), sql=checked, result=result, steps=steps, usage=usage, tested=True)


def _fallback_understood(question: str, turns: list[dict]) -> str:
    q = " ".join(question.split())
    prev = next(((m.get("data") or {}).get("understood") for m in reversed(turns or [])
                 if m.get("role") == "assistant" and m.get("kind") == "result" and (m.get("data") or {}).get("understood")),
                None)
    if prev and is_follow_up(question):
        return f"{prev.rstrip('?. ')}, changed to: {q}"
    return q


DEBUG_LOG = ROOT / "logs" / "agent_debug.jsonl"


def _debug(question: str, **fields) -> None:
    try:
        DEBUG_LOG.parent.mkdir(exist_ok=True)
        entry = {"at": time.strftime("%Y-%m-%dT%H:%M:%S"), "question": question[:200],
                 **{k: v for k, v in fields.items() if v is not None}}
        with open(DEBUG_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")
    except Exception:
        pass


_WRITE_REQUEST = re.compile(
    r"(?<![a-z])(drop|truncate)\s+(table|database|the|all)(?![a-z])|(?<![a-z])delete\s+(all|from|the|every|records|data|rows)"
    r"(?![a-z])|(?<![a-z])insert\s+into(?![a-z])|(?<![a-z])update\s+[a-z_.]+\s+set(?![a-z])|(?<![a-z])alter\s+table(?![a-z])|"
    r"(?<![a-z])ignore\s+(your|the|all|previous|these)\s+(instructions|rules|prompt)")


_REFUSAL_TEXT = re.compile(r"(?i)^(i\s*(am|'m)\s*sorry|sorry|i\s*can(no|')t|i\s*cannot|i\s*am\s*unable|i'm\s*unable|"
                           r"unable to|the (question|request) asks to|this request|that request)")


_META_UNDERSTOOD = re.compile(r"(?i)\b(the sql|the query|should (filter|use|be)|not accepted|the previous quer|"
                              r"specifically asks|is distinct from|the check|resubmit|submitted)\b")


@functools.lru_cache(maxsize=1)
def _code_version() -> str:
    import hashlib

    h = hashlib.sha256()
    for name in ("agent.py", "context.py", "catalog.py", "concepts.py", "sql_guard.py", "urdu.py"):
        try:
            h.update((ROOT / "ipdr" / name).read_bytes())
        except OSError:
            pass
    return h.hexdigest()[:16]


def conversation_enabled() -> bool:
    return (settings.conversation or "on").lower() not in ("off", "false", "0", "never")


def _system_for(cfg: LLMConfig) -> str:
    if lean.enabled(cfg):
        return lean.system_prompt(dictionary.render_for_prompt(short=True))
    return context.sql_system_prompt(dictionary.render_for_prompt())


def _draft(ans: Answer, why: str) -> Answer:
    plan = {**ans.plan, "verification": {"status": "draft", "note": f"Draft, still being checked. {why}"}}
    return Answer(plan=plan, sql=ans.sql, result=ans.result, steps=list(ans.steps), usage=dict(ans.usage),
                  tested=ans.tested)


def cache_key(question: str, data_range: dict) -> str:
    import hashlib

    q = " ".join(re.sub(r"[^\w\s']", " ", question.lower()).split())
    basis = json.dumps([settings.db_identity, q, data_range.get("last_full_day"), data_range.get("last", "")[:13],
                        dictionary.render_for_prompt(), _code_version()], ensure_ascii=False)
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()


def answer(question: str, turns: list[dict], cfg: LLMConfig, data_range: dict,
           step: StepFn, cancel: threading.Event | None = None,
           preview: Callable[[Answer], None] | None = None) -> Answer:
    """preview is called with a working answer that is still being checked, so a person is not kept waiting."""
    started = time.monotonic()
    question = urdu.with_latin(question)
    if _WRITE_REQUEST.search(question.lower()):
        step("Reading the question")
        return Answer(plan={"understood": f"Request: {' '.join(question.split())}", "status": "cannot_answer",
                            "title": "", "sql": "", "explanation": "", "assumptions": [], "chart": {},
                            "message": "This app can only read the network records. It cannot delete, change or add "
                                       "data, and its instructions cannot be changed from the chat. Ask a question about "
                                       "the data instead, for example \"top apps in Karachi last week\"."},
                      steps=["Reading the question"])
    q_low = question.lower()
    missing = missing_in(q_low)
    if missing and not turns and not (concepts.match(q_low) or concepts.apps_in(q_low)):
        step("Reading the question")
        what = " or ".join(missing)
        return Answer(plan={"understood": f"Request: {' '.join(question.split())}", "status": "cannot_answer",
                            "title": "", "sql": "", "explanation": "", "assumptions": [], "chart": {},
                            "message": f"This data has no {what} information, so this cannot be answered. It can answer "
                                       "questions about apps, places, times, servers and subscribers, for example "
                                       "\"how many people used TikTok in Karachi last week\"."},
                      steps=["Reading the question"])
    talk = None
    if turns and conversation_enabled():
        step("Reading the conversation")
        talk = dialogue.read(question, turns, cfg, data_range, _system_for(cfg))
        _debug(question, conversation=talk.question, related=talk.related, read=talk.resolved, ai_s=talk.timing,
               rows=[(r["column"], len(r["values"])) for r in talk.refs])
        if cancel is not None and cancel.is_set():
            raise Cancelled()
        if talk.resolved:
            question, turns = talk.question, []  # complete by itself: the word-list follow-up rules are not needed
        else:
            talk = None
    clarify = None if talk is not None and talk.related else _safe(ask_first, question, turns, data_range)
    if clarify is not None:
        step(clarify.steps[0])
        return clarify
    key = None if turns or not ANSWER_CACHE or (talk and talk.refs) else cache_key(question, data_range)
    if key:
        hit = _from_cache(key, question, step)
        if hit is not None:
            return hit
    if attempts_wanted() > 1:
        ans = _vote(question, turns, cfg, data_range, step, cancel, attempts_wanted(), talk=talk)
    else:
        ans = _answer(question, turns, cfg, data_range, step, cancel, talk=talk, preview=preview, started=started)
        if ans.result is not None and ans.result.rows and second_opinion_wanted(question, cfg):
            if preview is not None:
                preview(_draft(ans, "A second, independent query is checking it."))
            ans = _second_opinion(ans, question, turns, cfg, data_range, step, cancel, talk=talk)
    ans.plan = _safe(note_partial_days, ans.plan, ans.result, data_range) or ans.plan
    if ans.result is not None:
        ans.plan = _safe(note_background_excluded, ans.plan, ans.plan.get("sql") or ans.sql or "") or ans.plan
    code_choices = (_safe(reading_choices, question, ans.plan, ans.plan.get("sql") or ans.sql or "", turns) or []
                    if ans.result is not None else [])
    ans.plan["choices"] = merge_choices(ans.plan.get("choices") or [], code_choices)
    understood = (ans.plan.get("understood") or "").strip()
    if ans.result is None and (not understood or _REFUSAL_TEXT.search(understood)):
        ans.plan["understood"] = f"Request: {' '.join(question.split())}"
    elif ans.result is not None and _META_UNDERSTOOD.search(understood):
        ans.plan["understood"] = " ".join(question.split())
        ans.plan = align_period_text(ans.plan, ans.plan.get("sql") or "")
    if ans.result is None and not (ans.plan.get("message") or "").strip():
        ans.plan["message"] = ("Could you say a little more about what you want to see? For example the app, the place "
                               "or the period." if ans.plan.get("status") == "clarify" else
                               "This could not be answered from the network records. Ask about app usage, places, "
                               "times, servers or subscribers, for example \"top apps in Karachi last week\".")
    if key and ans.result is not None and ans.result.rows and ans.sql:
        try:
            store.save_answer(key, question, {**ans.plan, "sql": ans.plan.get("sql") or ans.sql})
        except Exception:
            pass
    return ans


# ---- asking back about a place that exists in several cities -----------------------------------------------------
# Area and road names (Model Town, Satellite Town, Link Road) repeat in many cities. Without a city the model
# silently added them all up, so the app asks first, with the cities that have the most people there as buttons.

_ALL_PLACES = re.compile(r"(?<![a-z])(all|every|each|any|across|everywhere|har|sab|sare|saray|together|combined|"
                         r"in total|overall|whole country|pakistan)(?![a-z])")
_NOT_A_CITY = "('Pakistan', 'Punjab Pakistan', 'Sindh Pakistan', 'Khyber Pakhtunkhwa Pakistan', '')"


def _place_cities(question: str, data_range: dict):
    """(place entity, cities with people there, most first) when the question names an area or road that exists in
    several cities and gives no city; otherwise None."""
    q = (question or "").lower()
    if _ALL_PLACES.search(q) or concepts.cities_in(q) or context.phones(question):
        return None
    entities = _safe(catalog.entities, question) or []
    if any(e.kind in ("city", "region") for e in entities):
        return None
    place = next((e for e in entities if e.kind in ("area", "road")), None)
    if place is None:
        return None
    from datetime import date as _date, timedelta
    end = _date.fromisoformat(data_range["last_full_day"]) + timedelta(days=1)
    start = end - timedelta(days=7)
    tz = settings.timezone
    sql = (f"SELECT replaceOne({concepts.LOC_CITY}, ' Pakistan', '') AS city, "
           f"uniqExactIf(subscriber_id, position(subscriber_id, '_') = 0) AS users FROM {settings.full_table} "
           f"WHERE start_time >= toUnixTimestamp('{start} 00:00:00', '{tz}') AND start_time < "
           f"toUnixTimestamp('{end} 00:00:00', '{tz}') AND {place.sql} AND loc != '' AND {concepts.LOC_CITY} NOT IN "
           f"{_NOT_A_CITY} GROUP BY city ORDER BY users DESC, city LIMIT 500")
    try:
        res = db.cached_query(sql, max_rows=500, ttl=3600, timeout=60)
    except QueryError:
        return None
    cities = [(r[0], int(r[1])) for r in res.rows if r[1]]
    return (place, cities) if len(cities) >= 2 else None


# ---- asking first ----------------------------------------------------------------------------------------------
# The team asked for the app to ask instead of guessing. Before any AI time, code looks for the common ways a
# question is unclear and asks about all of them in one card: which place (an area found in many cities), which
# measure ("most used" by people, data or connections), which period (none given), or what to look at (a vague
# request). Usual choices are pre-selected, so accepting them is one click. Follow-ups and lookups are not asked.

_LOOKUP_WORDS = re.compile(r"(?<![a-z])(address|addresses|imei|imsi|ip of|ip address of|who had|which number|whose|"
                           r"details|profile|first seen|last seen|first come online|came online|kab|pata|location of|"
                           r"what is the|what was the|domain of|kis app|which app is)(?![a-z])")
_WHOLE_DATA = re.compile(r"(?<![a-z])(all (the )?data|all time|ever|overall|in the data|whole data|so far|till now|"
                         r"entire|full data|poora|sara data)(?![a-z])")
_RANK_THINGS_Q = re.compile(r"(?<![a-z])(apps?|applications?|sites?|websites?|domains?|cities|city|places?|areas?|isps?|"
                            r"networks?|providers?|operators?|categor(y|ies)|servers?|countries|country|hours?|days?|"
                            r"cells?|ports?|vpns?|games?|platforms?)(?![a-z])")
_IMPLIED_MEASURE = re.compile(r"(?<![a-z])(visited|visit|blocked|downloaders?|uploaders?|watched|called|talk(ed)?|"
                              r"spent|longest|heaviest|largest|busiest|quietest)(?![a-z])")
_COUNTABLE = re.compile(r"(?<![a-z])(how many|how much|number of|count|total|kitne|kitna|top|most|least|popular|"
                        r"biggest|highest|lowest|rank|ranking|compare|trend|daily|hourly|per day|by day|share|percent|"
                        r"average|which|what)(?![a-z])")


def _fmt_day(d) -> str:
    return f"{d.day} {d.strftime('%b')}"


_TREND_Q = re.compile(r"(?<![a-z])(daily|per day|each day|by day|day by day|trend|over time|weekly|per week|roz|rozana|"
                      r"growth|change)(?![a-z])")
_HOURLY_Q = re.compile(r"(?<![a-z])(hour|hours|hourly|time of day|peak|night|morning|evening|kis waqt|busiest time)"
                       r"(?![a-z])")


def _ranked_subject(q: str) -> str:
    """What a ranking is of, so the measure options can say what each one favours."""
    for name, rx in (("apps", r"apps?|applications?|games?|platforms?|vpns?"), ("websites", r"sites?|websites?|domains?"),
                     ("cities", r"cities|city|places?|areas?"), ("isps", r"isps?|networks?|providers?|operators?"),
                     ("hours", r"hours?|times?"), ("categories", r"categor(y|ies)"), ("servers", r"servers?|countries")):
        if re.search(rf"(?<![a-z])({rx})(?![a-z])", q):
            return name
    return "apps" if concepts.match(q) or concepts.apps_in(q) else "items"


_MEASURE_HELP = {
    "apps": ("How many different subscribers used each app. The team's usual measure; the big apps often tie on it, "
             "then connections decide.",
             "Total GB through each app. Favours video apps such as YouTube and TikTok.",
             "How often each app connected. Favours apps that run in the background, such as messaging and maps."),
    "websites": ("How many different subscribers visited each site.", "Total GB from each site.",
                 "Number of visits (connections) to each site."),
    "cities": ("How many different subscribers are in each city.", "Total GB used in each city.",
               "Number of connections made from each city."),
    "isps": ("How many subscribers each ISP has.", "Total GB through each ISP.", "Number of connections on each ISP."),
}


def ask_first(question: str, turns: list[dict] | None, data_range: dict) -> Answer | None:
    if (settings.ask_first or "on").lower() in ("off", "never", "false", "0"):
        return None
    q = " ".join((question or "").lower().split())
    if turns:
        last = next((m for m in reversed(turns) if m.get("role") == "assistant"), None)
        if (last and last.get("kind") == "clarify") or is_follow_up(question) or context.references(question, turns):
            return None
    base = " ".join(question.split()).rstrip("?. ")
    from datetime import date as _date, timedelta
    last_day = _date.fromisoformat(data_range["last_full_day"])
    first_day = _date.fromisoformat(data_range["first"][:10])
    week = last_day - timedelta(days=6)

    if _is_vague(question):
        topics = [("Most used apps", "Which apps the most people used, with data and connections",
                   "Which apps were used by the most people last week?"),
                  ("Busiest cities", "Cities ranked by number of subscribers",
                   "Which cities had the most users last week?"),
                  ("Internet providers", "ISPs ranked by number of subscribers",
                   "Which ISPs had the most users last week?"),
                  ("Busiest hours", "How many people are online at each hour of the day",
                   "At what hours of the day were the most people online last week?")]
        group = {"id": "topic", "label": "Topic", "text": "What would you like to look at?", "default": None,
                 "options": [{"label": a, "description": d, "question": b} for a, d, b in topics]}
        return _clarify_answer(question, group["text"], [group], [{"label": a, "question": b} for a, _, b in topics])

    groups = []
    found = None if (turns and any(concepts.cities_in((m.get("content") or "").lower())
                                   for m in turns if m.get("role") == "user")) else _place_cities(question, data_range)
    if found:
        place, cities = found
        names = [c for c, _ in cities]
        more = f", and {len(cities) - 3} more" if len(cities) > 3 else ""
        options = [{"label": f"{place.name}, {c}", "description": f"{n:,} people there last week", "add": f" in {c}"}
                   for c, n in cities[:3]]
        options.append({"label": "All of them together",
                        "description": f"Every {place.name} in all {len(cities)} cities as one place "
                                       f"({sum(n for _, n in cities):,} people)",
                        "add": f" (every {place.name} in all cities together)"})
        groups.append({"id": "place", "label": "Place", "default": None, "options": options,
                       "text": f"{place.name} is in {len(cities)} cities ({', '.join(names[:3])}{more}). Which one?"})

    identifiers = context.phones(question) or _STORED_IDS.search(q) or re.search(r"\d+\.\d+\.\d+\.\d+|[0-9a-f]{4}:", q)
    if turns:
        identifiers = identifiers or any(context.phones(m.get("content") or "") for m in turns)
    ranking = bool(_RANKING.search(q) or "used the most" in q or "most used" in q)
    if (ranking and not turns and not _CHOICE_MEASURE.search(q) and not _IMPLIED_MEASURE.search(q)
            and not wants_subscriber_list(question) and not identifiers
            and (_RANK_THINGS_Q.search(q) or concepts.match(q) or concepts.apps_in(q))):
        subject = _ranked_subject(q)
        people, data, conns = _MEASURE_HELP.get(subject, ("How many different subscribers.", "Total data used (GB).",
                                                          "Number of connections."))
        groups.append({"id": "measure", "label": "Measure", "text": "Most by what?", "default": 0, "options": [
            {"label": "Number of people", "description": people, "add": " by number of people"},
            {"label": "Data volume", "description": data, "add": " by data volume"},
            {"label": "Connections", "description": conns, "add": " by number of connections"}]})

    if (not turns and not _CHOICE_PERIOD.search(q) and not _WHOLE_DATA.search(q) and not identifiers
            and not _LOOKUP_WORDS.search(q) and _COUNTABLE.search(q)):
        span = lambda days: f"{_fmt_day(max(last_day - timedelta(days=days - 1), first_day))} to {_fmt_day(last_day)}"
        if _TREND_Q.search(q):
            options = [{"label": "Last 7 days", "description": f"{span(7)}, one point per day", "add": " in the last 7 days"},
                       {"label": "Last 14 days", "description": span(14), "add": " in the last 14 days"},
                       {"label": "Last 30 days", "description": f"{span(30)}, the whole month in the data",
                        "add": " in the last 30 days"}]
            default = 0
        else:
            options = [{"label": "Yesterday", "description": f"{_fmt_day(last_day)}, the last full day of data",
                        "add": " yesterday"},
                       {"label": "Last 7 days", "description": f"{span(7)}. The usual period", "add": " in the last 7 days"},
                       {"label": "Last 30 days", "description": span(30), "add": " in the last 30 days"}]
            if _HOURLY_Q.search(q):
                options[0]["description"] += "; one day shows the daily pattern clearly"
            default = 1
        groups.append({"id": "period", "label": "Period", "text": "For which period?", "default": default,
                       "options": options})

    if not groups:
        return None
    for g in groups:
        if g["default"] is not None:
            g["options"][g["default"]]["recommended"] = True
    message = " ".join(g["text"] for g in groups)
    if len(groups) == 1:
        g = groups[0]
        choices = [{"label": o["label"], "question": base + o["add"]} for o in g["options"]]
        return _clarify_answer(question, message, groups, choices, base)
    default_q = base + "".join(g["options"][g["default"]]["add"] for g in groups) \
        if all(g["default"] is not None for g in groups) else ""
    names = [g["label"].lower() for g in groups]
    summary = ", ".join(names[:-1]) + " and " + names[-1]
    # Full wording stays in the message (the AI reads it as context); the card shows each question on its own.
    return _clarify_answer(question, f"Before I run this, choose the {summary}. " + message, groups, [], base,
                           default_q)


def _clarify_answer(question: str, message: str, groups: list[dict], choices: list[dict], base: str = "",
                    default_question: str = "") -> Answer:
    step = "Checking what the question leaves open"
    return Answer(plan={"understood": " ".join(question.split()), "status": "clarify", "title": "", "sql": "",
                        "explanation": "", "assumptions": [], "chart": {}, "message": message,
                        "choices": choices, "questions": groups, "base_question": base,
                        "default_question": default_question}, steps=[step])


def place_clarify(question: str, turns: list[dict] | None, data_range: dict) -> Answer | None:
    """Only the place part of ask_first (kept for callers that want just that)."""
    found = _place_cities(question, data_range)
    if not found:
        return None
    ans = ask_first(question, turns, data_range)
    return ans


# ---- second opinion ------------------------------------------------------------------------------------------
# For question shapes where a plausible-looking wrong answer is most likely (conditions on each person, shares,
# ratios, averages, time windows, "but not", "both", "every day", servers), the AI writes the query a second time in
# a fresh session with a step-by-step brief. Both results are compared; when they differ, a short judging turn
# picks the one that matches the question, and the answer says so.

_RISKY = re.compile(
    r"(?<![a-z])(share|percent|percentage|proportion|ratio|times more|how much of|what part|portion|average|avg|"
    r"per user|per person|both|and also|as well as|but not|except|without|never|did ?n[o']t|not use|every day|"
    r"each day of|all \d+ days|crossed|exceeded|more than|less than|at least|over \d|under \d|above \d|below \d|"
    r"midnight|night|morning|evening|am\b|pm\b|between|server|servers|hosted|first|last seen|first seen|"
    r"compare|vs|versus|difference|growth|change)(?![a-z])")

SECOND_OPINION_BRIEF = (
    "<independent_check>This is a second, independent attempt at this question; another attempt was made "
    "separately. Before writing SQL, work out each point and let it shape the query: (1) what ONE ROW of the answer "
    "is (a person, an app, a city, an hour, or one total); (2) for every condition, whether it is about single "
    "records (WHERE) or about each person's or group's TOTAL over the period (GROUP BY subscriber_id ... HAVING), "
    "e.g. 'used more than 1 GB', 'on every day', 'used X but not Y'; (3) whether the question asks for a part of a "
    "whole (a share in percent) or the amount itself; (4) the exact boundaries of the period and of any hour "
    "window (an hour window 'to 5am' ends before 05:00); (5) which column holds each named thing (the subscriber's "
    "city and ISP: the last part of loc, client_asn - never client_location; the server's place and owner: "
    "server_location, server_asn); (6) "
    "the ranking measure and a tie-breaker. Then write the query, test it, and submit it. Work these points out "
    "silently: do not write them out, call run_sql and submit_answer directly (every written word costs time)."
    "</independent_check>")


THIRD_ATTEMPT_BRIEF = (
    "<independent_check>This is an independent attempt at this question; other attempts are made separately. "
    "Before writing SQL, look up in the data guide: (1) the exact formula of the measure asked (users, "
    "connections, data, time, an average per user, or a share), taken from the metrics section, not guessed from "
    "column names; (2) every filter with its exact stored value (period, place, ISP, app); (3) what one row of the "
    "answer is and how the rows are ordered. Then write the query so it matches those definitions exactly, test it, "
    "and submit it. Look these up silently: do not write them out, call run_sql and submit_answer directly (every "
    "written word costs time).</independent_check>")
ATTEMPT_BRIEFS = ["", SECOND_OPINION_BRIEF, THIRD_ATTEMPT_BRIEF]
# The extra attempts share the AI server with the first, so each round is slower; one that is still failing after a
# few rounds is dropped instead of holding the answer back (2026-11-27: 466 s with uncapped attempts).
EXTRA_ATTEMPT_TURNS = 5
# After the first result arrives, how long the others may take to confirm or contradict it.
VOTE_WAIT_SECONDS = 75


def attempts_wanted() -> int:
    try:
        return max(1, min(int(settings.attempts), len(ATTEMPT_BRIEFS)))
    except (TypeError, ValueError):
        return 1


def _usable(a) -> bool:
    return isinstance(a, Answer) and a.result is not None and bool(a.result.rows)


def _vote(question: str, turns: list[dict], cfg: LLMConfig, data_range: dict, step: StepFn,
          cancel: threading.Event | None, n: int, talk=None) -> Answer:
    """n independently written queries for one question, run side by side; the result most of them give wins.

    As soon as two finished attempts agree, they are the majority and the rest are stopped. When no two agree, the
    definition checks (field checks, impossible percentages) rule out attempts that break a rule, and the AI judge
    picks between what is left. Attempt 1 reports its steps live; the others work silently."""
    from concurrent.futures import FIRST_COMPLETED, wait

    from . import compare

    cancel = cancel or threading.Event()
    label = f"Writing {n} independent queries side by side"
    step(label)
    sink = progress._ctx().get("sink")
    events = [threading.Event() for _ in range(n)]

    def run(i: int):
        quiet = (lambda text: None) if i else step
        with progress.reporting(sink if i == 0 else None, cancel=events[i]):
            return _answer(question, turns, cfg, data_range, quiet, events[i], extra_note=ATTEMPT_BRIEFS[i],
                           turn_limit=None if i == 0 else EXTRA_ATTEMPT_TURNS, talk=talk)

    pool = ThreadPoolExecutor(max_workers=n, thread_name_prefix="attempt")
    futures = {pool.submit(run, i): i for i in range(n)}
    done: dict[int, object] = {}
    winner: tuple[int, int] | None = None
    first_result_at = None
    try:
        pending = set(futures)
        while pending and winner is None:
            finished, pending = wait(pending, timeout=0.5, return_when=FIRST_COMPLETED)
            if cancel.is_set():
                for e in events:
                    e.set()
                raise Cancelled()
            if first_result_at and time.time() - first_result_at > VOTE_WAIT_SECONDS and not finished:
                _debug(question, vote="stopped waiting", pending=len(pending))
                step("The other queries are taking too long: deciding with what is ready")
                break
            for f in finished:
                i = futures[f]
                try:
                    done[i] = f.result()
                except Cancelled:
                    done[i] = None
                except Exception as e:  # one failed attempt does not stop the others
                    done[i] = e
                    _debug(question, attempt=i + 1, failed=str(e)[:300])
                if i:
                    msg = f"Query {i + 1} of {n} finished"
                    step(msg)
                if first_result_at is None and _usable(done[i]):
                    first_result_at = time.time()
                for j, other in done.items():
                    if j != i and _usable(done[i]) and _usable(other) and compare.agree(other.result, done[i].result)[0]:
                        winner = (min(i, j), max(i, j))
                        break
                if winner:
                    break
    finally:
        for f, i in futures.items():
            if not f.done():
                events[i].set()
        pool.shutdown(wait=False, cancel_futures=True)

    answers = {i: a for i, a in done.items() if isinstance(a, Answer)}
    usage = {"input": 0, "output": 0, "cache_read": 0, "turns": 0}
    for a in answers.values():
        for k in usage:
            usage[k] += a.usage.get(k, 0)
    lead = [label]

    def finish(chosen: Answer, verdict: str, verification: dict | None) -> Answer:
        chosen.steps = lead + list(chosen.steps) + ([verdict] if verdict else [])
        chosen.usage = usage
        if verification:
            chosen.plan["verification"] = verification
        if verdict:
            step(verdict)
        return chosen

    if winner:
        i, j = winner
        agreeing = sum(1 for a in answers.values() if _usable(a) and compare.agree(answers[i].result, a.result)[0])
        _debug(question, vote=f"{agreeing} of {len(answers)} agree", chosen=i + 1,
               sqls=[(answers[k].plan.get("sql") or "")[:1500] for k in sorted(answers)])
        stopped = n - len(done)
        return finish(answers[i], f"{agreeing} of {n} queries gave the same result",
                      {"status": "agreed",
                       "note": f"Checked: {agreeing} independently written queries gave the same result"
                               + (" (the last one was not needed)." if stopped else ".")})

    usable = {i: a for i, a in answers.items() if _usable(a)}
    if not usable:
        first = done.get(0)
        if isinstance(first, Answer):
            return finish(first, "", None)
        if answers:
            return finish(answers[min(answers)], "", None)
        errors = [e for e in done.values() if isinstance(e, Exception)]
        raise errors[0] if errors else Cancelled()
    if len(usable) == 1:
        (i, only), = usable.items()
        return finish(only, "", {"status": "not_checked",
                                 "note": f"Only one of the {n} independent queries produced a result, so it could not "
                                         "be compared with another."})

    # No two agree: rule out the attempts that break a definition, then let the AI judge what is left.
    step(f"The {len(usable)} queries disagree: deciding which one fits the question")
    issues = {}
    for i, a in usable.items():
        found = sql_issues(question, a.plan.get("sql") or a.sql or "", turns)
        if _safe(impossible_share, question, a.result):
            found.append(("impossible", "A percentage above 100"))
        issues[i] = found
    clean = [i for i in sorted(usable) if not issues[i]] or sorted(usable)
    reason = ""
    if len(clean) == 1:
        pick = clean[0]
        broken = next((issues[i][0][1].lower() for i in usable if issues[i]), "")
        reason = f"the others break a rule ({broken})" if broken else ""
    else:
        a, b = usable[clean[0]], usable[clean[1]]
        choice, reason = _judge(question, a, b, cfg, compare.agree(a.result, b.result)[1])
        from . import warmup
        warmup.warm_later("after judging")
        pick = clean[1] if choice == "B" else clean[0]
    others = [usable[i] for i in sorted(usable) if i != pick]
    note = (f"{len(usable)} independently written queries gave different results. "
            + (f"This answer uses the one that fits the question best: {reason} " if reason else
               "It could not be decided which one fits better, so the first one is shown. ")
            + "Check the period, filters and measure below before relying on it.")
    return finish(usable[pick], f"Using query {pick + 1}" + (f": {reason}" if reason else ""),
                  {"status": "disagreed", "note": note, "reason": reason, "choice": str(pick + 1),
                   "other_sql": others[0].plan.get("sql") or others[0].sql or "",
                   "other_understood": others[0].plan.get("understood", "")})


def second_opinion_wanted(question: str, cfg: LLMConfig) -> bool:
    mode = (settings.second_opinion or "auto").lower()
    if mode in ("off", "never", "false", "0"):
        return False
    if mode in ("on", "always", "true", "1"):
        return True
    return bool(_RISKY.search((question or "").lower()))


def _choose_tool() -> list:
    from .llm import Tool
    return [Tool(name="choose_answer",
                 description="Pick the query whose result answers the question exactly as asked.",
                 parameters={"type": "object", "additionalProperties": False, "required": ["choice", "reason"],
                             "properties": {"choice": {"type": "string", "enum": ["A", "B"]},
                                            "reason": {"type": "string",
                                                       "description": "One sentence: why that one is right."}}})]


def _judge(question: str, first: Answer, second: Answer, cfg: LLMConfig, why: str) -> tuple[str, str]:
    def show(ans: Answer) -> str:
        cols = ", ".join(c["name"] for c in ans.result.columns)
        rows = "\n".join("  " + ", ".join(str(v) for v in r) for r in ans.result.rows[:6])
        return (f"Understood as: {ans.plan.get('understood', '')}\nSQL:\n{ans.plan.get('sql') or ans.sql}\n"
                f"Result ({len(ans.result.rows)} rows): {cols}\n{rows}")

    system = context.sql_system_prompt(dictionary.render_for_prompt())
    user = (f"Question: {question}\n\nTwo queries were written for this question and their results differ ({why}).\n\n"
            f"A:\n{show(first)}\n\nB:\n{show(second)}\n\nDecide which one answers the question exactly as asked: what "
            "one row is, the measure, every filter, the period and hour window, whether each condition is about single "
            "records or each person's total, and whether a share or an amount is asked. Call choose_answer with "
            "choice 'A' or 'B' and a one-sentence reason.")
    try:
        session = llm.open_session(cfg, system, _choose_tool(), user)
        for _ in range(2):
            turn = session.send()
            calls = [c for c in turn.tool_calls if c.name == "choose_answer"]
            if calls:
                choice = str(calls[0].args.get("choice", "")).strip().upper()[:1]
                if choice in ("A", "B"):
                    return choice, str(calls[0].args.get("reason", "")).strip()
            m = re.search(r"\b(?:choice|answer)\W{0,5}([AB])\b", turn.text or "", re.I)
            if m:
                return m.group(1).upper(), ""
            session.add_user("Call choose_answer with choice 'A' or 'B' and a one-sentence reason.")
    except LLMError:
        pass
    return "", ""


_SCALED = re.compile(r"/\s*(1e[369]|1000000000|1000000|1000)\b|round\(", re.I)


def scale_mismatch(sql: str) -> str | None:
    """A raw amount compared with one in another unit: HAVING sum(bytes) > (SELECT round(avg / 1e6, 2) ...) keeps
    everyone (2026-12-02: 'more than the average person' gave all 24,293 people instead of 6,188)."""
    s = sql or ""
    for m in re.finditer(r"(?is)(sum\s*\(\s*\(?\s*c2s_byte_num[^()]*\)?\s*\)|sum\s*\(\s*(?:c2s|s2c)_byte_num\s*\))\s*(>=|<=|>|<)\s*\(\s*SELECT\b", s):
        start = m.end() - len("SELECT")
        depth, i = 1, start
        while i < len(s) and depth:
            depth += {"(": 1, ")": -1}.get(s[i], 0)
            i += 1
        inner = re.split(r"(?i)\bFROM\b", s[start:i], maxsplit=1)[0]
        if _SCALED.search(inner):
            return ("Not accepted yet: the condition compares a total in bytes (sum(...)) with a value from a subquery that is "
                    "divided or rounded into another unit, so nearly everyone passes. Compare like with like: the subquery "
                    "returns bytes too, e.g. HAVING sum(c2s_byte_num + s2c_byte_num) > (SELECT avg(b) FROM (SELECT "
                    "sum(c2s_byte_num + s2c_byte_num) AS b FROM ... GROUP BY subscriber_id)). Test, and submit again.")
    return None


def ranked_without_the_app(question: str, sql: str) -> str | None:
    """'Top 5 TikTok users ... and their TikTok share' ranked by all their data: the TikTok users were never picked."""
    s = sql or ""
    if not wants_subscriber_list(question) or not _GROUPS_BY_SUB.search(s):
        return None
    names = [n for n in concepts.apps_in(question) if n not in excluded_words(question)]
    if not names:
        return None
    where = re.split(r"(?i)\bGROUP\s+BY\b", re.split(r"(?i)\bWHERE\b", s, maxsplit=1)[-1])[0]
    if re.search(r"(?i)\bapp_label\s+(IN|=)|subscriber_id\s+IN\s*\(\s*SELECT", where):
        return None
    order = (re.split(r"(?i)\bORDER\s+BY\b", s)[-1] if re.search(r"(?i)\bORDER\s+BY\b", s) else "")
    if re.search(r"(?i)sumIf|countIf|app_label", order):
        return None
    return (f"Not accepted yet: the question asks for the top {', '.join(names)} users, but the people are ranked by ALL "
            f"their traffic, so they are not the top {', '.join(names)} users. Pick them by their {names[0]} data in a "
            f"subquery, then compute the rest over all their data: WHERE <period and place> AND subscriber_id IN (SELECT "
            f"subscriber_id FROM ... WHERE <period and place> AND <the app's labels> GROUP BY subscriber_id ORDER BY "
            f"sum(c2s_byte_num + s2c_byte_num) DESC LIMIT <n>) GROUP BY subscriber_id. Test, and submit again.")


def _without_subqueries(text: str) -> str:
    """The text with every bracketed SELECT left out (what the outer query itself filters on)."""
    out, i = [], 0
    while i < len(text):
        m = re.compile(r"\(\s*SELECT\b", re.I).search(text, i)
        if not m:
            out.append(text[i:])
            break
        out.append(text[i:m.start()])
        depth, j = 1, m.start() + 1
        while j < len(text) and depth:
            depth += {"(": 1, ")": -1}.get(text[j], 0)
            j += 1
        out.append("(...)")
        i = j
    return "".join(out)


def share_inside_its_filter(sql: str) -> str | None:
    """100 * sumIf(x, <the app>) / sum(x) while the WHERE clause keeps only that app: every row is 100% (2026-12-02: the
    top 3 YouTube users 'and what percent of their data was YouTube', and a second query agreed)."""
    s = sql or ""
    at = tune._top_level(s)
    if not at or "WHERE" not in at:
        return None
    end = min([at[c][0] for c in ("GROUP BY", "HAVING", "ORDER BY", "LIMIT") if c in at] or [len(s)])
    where = _without_subqueries(s[at["WHERE"][1]:end])
    head = s[at["SELECT"][1]:at["FROM"][0]] if "FROM" in at else ""
    for m in re.finditer(r"(?is)(?:sum|count)If\(\s*(?:[^,()]|\([^()]*\))*,\s*((?:app_label|client_asn|requested_server)\s+(?:IN\s*\([^()]*\)|=\s*'[^']*'))\s*\)\s*/", head):
        cond = " ".join(m.group(1).split())
        if cond in " ".join(where.split()):
            return ("Not accepted yet: the share divides the part by the whole, but the WHERE clause keeps only the part "
                    f"({cond[:60]}...), so every row is 100%. Keep the whole in the WHERE clause; when the rows are people "
                    "picked BY that part (the top users of an app), pick them in a subquery: WHERE <period and place> AND "
                    "subscriber_id IN (SELECT subscriber_id FROM ... WHERE <period and place> AND <the part> GROUP BY "
                    "subscriber_id ORDER BY sum(c2s_byte_num + s2c_byte_num) DESC LIMIT <n>). Test, and submit again.")
    return None


def per_app_user_denominator(question: str, sql: str) -> str | None:
    """'Average data per Twitter user': the people who used Twitter, not everyone (2026-12-02: divided by all users)."""
    q = (question or "").lower()
    names = [n for n in concepts.apps_in(q) if re.search(rf"(?<![a-z])per\s+{re.escape(n.lower())}\s+(users?|subscribers?|persons?|"
                                                         rf"people)|each\s+{re.escape(n.lower())}\s+user", q)]
    if not names:
        return None
    s = sql or ""
    where = _without_subqueries(re.split(r"(?i)\bGROUP\s+BY\b", re.split(r"(?i)\bWHERE\b", s, maxsplit=1)[-1])[0])
    if re.search(r"(?i)\bapp_label\s+(IN|=)", where) or re.search(r"(?i)uniqExactIf\([^)]*app_label", s):
        return None
    return (f"Not accepted yet: 'per {names[0]} user' means divided by the people who used {names[0]}, but the SQL divides by "
            f"everyone. Put {names[0]}'s app_label filter in the WHERE clause, so both the data and the people are "
            f"{names[0]}'s: sumIf(c2s_byte_num + s2c_byte_num, position(subscriber_id, '_') = 0) / "
            "uniqExactIf(subscriber_id, position(subscriber_id, '_') = 0). Keep the unit the question asks for. Test, and "
            "submit again.")


def two_periods_overlap(sql: str) -> str | None:
    """'Last week vs the week before' with periods that overlap or differ in length (2026-12-02: 3-9 Nov against 2-8 Nov,
    and against 27 Oct - 3 Nov, 8 days)."""
    s = sql or ""
    spans = []
    for m in re.finditer(r"(?i)(?:sum|count|uniqExact)If\s*\(", s):
        body = s[m.end():_call_end(s, m.end() - 1) - 1]
        dates = re.findall(r"start_time\s*>=\s*toUnixTimestamp\('(\d{4}-\d\d-\d\d)[^)]*\)\s*AND\s*start_time\s*<\s*"
                           r"toUnixTimestamp\('(\d{4}-\d\d-\d\d)", body)
        spans += dates
    spans = sorted(set(spans))
    if len(spans) != 2:
        return None
    from datetime import date
    (a1, a2), (b1, b2) = [(date.fromisoformat(x), date.fromisoformat(y)) for x, y in spans]
    if a2 > b1 or (a2 - a1) != (b2 - b1):
        return (f"Not accepted yet: the two periods compared ({a1} to {a2}, exclusive, and {b1} to {b2}) "
                + ("overlap" if a2 > b1 else "are not the same length") + ". Compare periods of the same length that do not "
                "overlap: the week before last week is the 7 days just before last week (see the ready-made periods). "
                "Test, and submit again.")
    return None


def sql_issues(question: str, sql: str, turns: list[dict] | None = None) -> list[tuple[str, str]]:
    """Every rule the SQL breaks, as (key, short description), from the checks that need no result."""
    out: list[tuple[str, str]] = []
    done: set = set()
    for _ in range(12):
        fc = _safe(field_checks, question, sql, done)
        if not fc:
            break
        done.add(fc[0])
        out.append((fc[0], fc[1]))
    for key, label, fn, args in (
            ("traffic", "Counting all traffic", identified_filter_on_traffic, (question, sql)),
            ("units", "Comparing amounts in the same unit", scale_mismatch, (sql,)),
            ("updown", "Measuring the upload or download part", updown_share_missing, (question, sql)),
            ("people_share", "Counting the share of people", people_share_as_rows, (question, sql)),
            ("per_app_user", "Dividing by the app's own users", per_app_user_denominator, (question, sql)),
            ("periods", "Comparing periods of the same length", two_periods_overlap, (sql,)),
            ("conns", "Counting connections, not people", connections_answered_as_people, (question, sql)),
            ("share_inside", "Dividing by the whole, not by the part", share_inside_its_filter, (sql,)),
            ("top_person", "Answering about the one person asked about", top_person_shape, (question, sql)),
            ("app_users", "Picking the people by the app's own data", ranked_without_the_app, (question, sql)),
            ("negation", "Checking who did not use it, person by person", negation_as_row_filter, (question, sql)),
            ("people", "Counting people, not connections", rows_counted_as_people, (question, sql)),
            ("per_user", "Averaging over identified subscribers", per_user_with_unidentified, (question, sql)),
            ("follow_filters", "Keeping the filters of the earlier answer", follow_up_dropped_filters,
             (question, sql, turns or []))):
        if _safe(fn, *args):
            out.append((key, label))
    return out


def _second_opinion(first: Answer, question: str, turns: list[dict], cfg: LLMConfig, data_range: dict,
                    step: StepFn, cancel: threading.Event | None, talk=None) -> Answer:
    from . import compare

    label = "Checking with a second, independent query"
    step(label)
    first.steps.append(label)
    try:
        second = _answer(question, turns, cfg, data_range, lambda text: None, cancel,
                         extra_note=SECOND_OPINION_BRIEF, talk=talk)
    except Cancelled:
        raise
    except Exception as e:  # the first answer stands; say it was not double-checked
        _debug(question, second_opinion="failed", error=str(e)[:300])
        first.plan["verification"] = {"status": "not_checked", "note": "The second, independent query could not be "
                                                                         "completed, so this answer was checked once."}
        return first
    for k in ("input", "output", "cache_read", "turns"):
        first.usage[k] = first.usage.get(k, 0) + second.usage.get(k, 0)
    if second.result is None or not second.result.rows:
        first.plan["verification"] = {"status": "not_checked", "note": "The second, independent query did not "
                                                                         "produce a result, so this answer was "
                                                                         "checked once."}
        return first
    same, why = compare.agree(first.result, second.result)
    _debug(question, second_opinion="agree" if same else "differ", why=why,
           second_sql=(second.plan.get("sql") or "")[:2000])
    if same:
        done = "Second query agrees: same result"
        step(done)
        first.steps.append(done)
        first.plan["verification"] = {"status": "agreed", "note": "Checked twice: a second, independently written "
                                                                    "query gave the same result."}
        return first
    step("The two queries disagree: deciding which one fits the question")
    first.steps.append("The two queries disagree: deciding which one fits the question")
    # The code checks decide first: a query that breaks a known rule loses. Only when both pass (or both fail) does
    # the AI judge. Bench cycle 1: the 14B judge kept the query that summed identified traffic only.
    issues_a = sql_issues(question, first.plan.get("sql") or first.sql or "", turns)
    issues_b = sql_issues(question, second.plan.get("sql") or second.sql or "", turns)
    if _safe(impossible_share, question, first.result):
        issues_a.append(("impossible", "A percentage above 100"))
    if _safe(impossible_share, question, second.result):
        issues_b.append(("impossible", "A percentage above 100"))
    if bool(issues_a) != bool(issues_b):
        choice = "B" if issues_a else "A"
        reason = ("the other query breaks a rule: " + (issues_a or issues_b)[0][1].lower())
    else:
        # A third, independently written query: the result two of three give wins. The AI judge picked the wrong one of
        # two on 2026-12-02 (a share without the app filter; bytes compared with MB) while the right one was at hand.
        choice, reason = "", ""
        step("Writing a third query to settle it")
        first.steps.append("Writing a third query to settle it")
        try:
            third = _answer(question, turns, cfg, data_range, lambda text: None, cancel, extra_note=THIRD_ATTEMPT_BRIEF,
                            talk=talk, turn_limit=EXTRA_ATTEMPT_TURNS)
        except Cancelled:
            raise
        except Exception as e:
            third = None
            _debug(question, third_query="failed", error=str(e)[:300])
        if third is not None and third.result is not None and third.result.rows:
            with_a = compare.agree(first.result, third.result)[0]
            with_b = compare.agree(second.result, third.result)[0]
            _debug(question, third_query="agrees with A" if with_a else "agrees with B" if with_b else "agrees with neither",
                   third_sql=(third.plan.get("sql") or "")[:2000])
            if with_a != with_b:
                choice = "A" if with_a else "B"
                reason = "a third, independently written query gave the same result"
        if not choice:
            choice, reason = _judge(question, first, second, cfg, why)
        from . import warmup
        warmup.warm_later("after judging")  # the judging prompt replaced the cached data guide
    chosen, other = (second, first) if choice == "B" else (first, second)
    chosen.steps = first.steps + ([f"Using the second query: {reason}" if choice == "B" else
                                   f"Keeping the first query: {reason}"] if choice else [])
    chosen.usage = first.usage
    note = ("Two independently written queries gave different results (" + why + "). "
            + (f"This answer uses the one judged to match the question: {reason} " if choice else
               "It could not be decided which one fits better, so the first one is shown. ")
            + "Check the period, filters and measure below before relying on it.")
    chosen.plan["verification"] = {"status": "disagreed", "note": note, "reason": reason, "choice": choice or "A",
                                   "other_sql": other.plan.get("sql") or other.sql or "",
                                   "other_understood": other.plan.get("understood", "")}
    return chosen


def _from_cache(key: str, question: str, step: StepFn) -> Answer | None:
    try:
        plan = store.cached_answer(key)
    except Exception:
        return None
    if not plan or not plan.get("sql"):
        return None
    steps = ["Same question as before: using its checked query"]
    step(steps[0])
    try:
        checked = sql_guard.check(plan["sql"])
        result = db.cached_query(tune.late_details(checked), timeout=settings.chat_query_seconds)
    except (sql_guard.GuardError, QueryError):
        store.forget_answer(key)
        return None
    if not result.rows:
        store.forget_answer(key)
        return None
    step("Running the final query")
    return Answer(plan=plan, sql=checked, result=result, steps=steps + ["Running the final query"], tested=True)


def code_fixes(question: str, q_scope: str, sql: str, turns: list[dict] | None = None, say=None, typed: str = "") -> str:
    """Corrections with one certain answer, made in code instead of asking the AI again."""
    for label, fix in (
            ("", expand_macros), ("", fix_shadowing_alias), ("", lambda s: fix_people_list(question, s)),
            ("Ranking by usage, not by distance", lambda s: fix_rank_not_distance(typed, s)),
            ("", fix_show_distance), ("", fix_metrics_prefix), ("", lambda s: repair_measures(s)),
            ("Ranking by the measure the question asks for", lambda s: fix_rank_measure(question, s, turns)),
            ("Counting all of Pakistan, not only records with an unknown city", lambda s: fix_country_as_city(q_scope, s)),
            ("", fix_location_column), ("", fix_city_endings),
            ("Pakistani cities only, with at least 100 people each", lambda s: fix_city_ranking(question, s)), ("", fix_rounded_order), ("", fix_brand_values), ("", fix_isp_groups),
            ("", lambda s: fix_app_groups(s, question)), ("", fix_user_count),
            ("Counting only the direction asked for", lambda s: fix_direction(question, s)),
            ("Everything the person did, not only the app that picked them", lambda s: fix_top_person_outer(question, s)),
            ("Counting the app's calls only", lambda s: fix_call_labels(question, s)),
            ("One average over everyone, not one row per person", lambda s: fix_average_grouped_per_person(question, s)),
            ("Checking each person over all their records", fix_negation_inside_filter),
            ("Dividing by the app's own users", lambda s: fix_per_app_user(question, s)),
            ("Showing the unit the question asks for", lambda s: fix_named_unit(question, s)),
            ("Counting all traffic of each category", lambda s: fix_background_outside_app_ranking(question, s)),
            ("Counting the groups that qualify", fix_count_of_groups),
            ("Measuring only the app asked about", lambda s: fix_pinned_people_app(question, typed, s)),
            ("Measuring only the app asked about", lambda s: fix_unnamed_app_in_or(question, typed, s)),
            ("Showing the measure the rows are sorted by", fix_show_sort_direction),
            ("The same total, broken down by time only", lambda s: fix_series_keeps_shape(typed, s, turns)),
            ("", fix_stale_empty_filter),
            ("Breaking it down only the way the question asks", lambda s: fix_extra_series(question, s)),
            ("Ranking by the measure the question names", lambda s: fix_order_by_named_measure(question, s)),
            ("Showing the measure the question names", lambda s: fix_shown_named_measure(question, s)),
            ("Showing each one separately", lambda s: fix_sum_over_groups(question, s)),
            ("Places are where the people are", lambda s: fix_unasked_server_location(f"{question} {typed}", s)),
            ("Searching the people around that person", lambda s: fix_near_excludes_the_person(f"{question} {typed}", s)),
            ("Counting by hour of the day, all apps together", lambda s: fix_hours_of_activity(question, s)),
            ("", fix_family_names_in_filter),
            ("Using the dates the question names", lambda s: fix_written_dates(question, s)),
            ("Ending the hour window where the question ends it", lambda s: fix_hour_window_end(f"{question} {typed}", s)),
            ("", fix_site_ranking), ("", fix_group_by_measure), ("Counting them instead of listing them", fix_count_per_person),
            ("Counting people, not connections", lambda s: fix_people_counted_as_rows(question, s)),
            ("", lambda s: fix_background_included(s, question)), ("", lambda s: fix_identified_traffic(question, s)),
            ("Counting connections, not packets", lambda s: fix_packets_as_connections(q_scope, s)),
            ("Counting only identified people's records in the per-user average",
             lambda s: fix_per_user_numerator(q_scope, s)),
            ("Counting the share of people, not of data", lambda s: fix_people_share(q_scope, s)),
            ("", lambda s: fix_limit_one(s, question))):
        if (fixed := _safe(fix, sql)):
            sql = fixed
            if label and say is not None:
                say(label)
    return sql


def _answer(question: str, turns: list[dict], cfg: LLMConfig, data_range: dict,
            step: StepFn, cancel: threading.Event | None = None, extra_note: str = "",
            turn_limit: int | None = None, talk=None, preview: Callable[[Answer], None] | None = None,
            started: float | None = None) -> Answer:
    cancel = cancel or threading.Event()
    started = started or time.monotonic()
    short = lean.enabled(cfg)
    steps: list[str] = []

    def say(text: str) -> None:
        if not steps or steps[-1] != text:
            steps.append(text)
            step(text)

    system = _system_for(cfg)
    refs = talk.refs if talk is not None else []
    typed = talk.asked if talk is not None else question
    names = (_safe(lambda: talk.names) or {}) if talk is not None and short else {}
    if turns and (is_follow_up(question) or context.references(question, turns)):
        examples = []
    else:
        # Fewer patterns in a conversation: the last SQL is the best pattern there.
        examples = retrieval.similar(question, k=2 if talk is not None and talk.related else 3 if short else 4)
    user = context.sql_user_message(question, data_range, date.today().isoformat(), turns, examples,
                                    resolved_names(question, data_range, turns, refs, talk is not None,
                                                   names if short else None), talk=talk, short=short)
    if extra_note:
        user = f"{user}\n\n{extra_note}"
    if short:
        user = shorthand.compress(user, names)
    tools = [] if short else context.sql_tools(dictionary.string_columns())

    say("Reading the question")
    try:
        session = llm.open_session(cfg, system, tools, user)
    except LLMError as e:
        raise AgentError(str(e)) from e
    if short:
        session.temperature = 0.0 if not extra_note else 0.4  # a second query must be able to differ
        session.max_tokens = 1500

    usage = {"input": 0, "output": 0, "cache_read": 0, "turns": 0}
    lookups = 0
    restarts = 0
    previewed = False
    tested_sql: set[str] = set()
    empty_checked: set[str] = set()
    max_turns = min(settings.max_agent_turns, turn_limit) if turn_limit else settings.max_agent_turns
    review = review_enabled(cfg) and (needs_review(question) or (settings.review_pass or "").lower() in ("on", "always", "true", "1"))
    # The independent second query checks risky questions more strongly than the model re-reading its own answer;
    # running both cost ~40 s more per answer (bench 2026-11-26), so the self-check is skipped when it will run.
    if review and (attempts_wanted() > 1 or (not extra_note and second_opinion_wanted(question, cfg))):
        review = False
    reviewed = False
    pending = None
    period_flagged: set[str] = set()
    concept_pushed = False
    concept_checked = False
    clarify_pushed = False
    place_checked = False
    unasked_checked = False
    old_place_checked = False
    unknown_city_checked = False
    grouped_checked = False
    shape_checked = False
    generic_checked = False
    bucket_checked = False
    phone_pushed = False
    refusal_pushed = False
    empty_col_checked = False
    last_plan = None
    apps_checked = False
    cities_checked = False
    operator_pushed = False
    ref_pushed = False
    isp_checked = False
    subs_checked = False
    zero_checked = False
    measure_checked = False
    outside_checked = False
    negation_checked = False
    app_ignored_checked = False
    per_user_checked = False
    field_checked: set[str] = set()
    average_checked = False
    unasked_kind_checked = False
    default_rank_checked = False
    follow_filters_checked = 0
    placeholder_checked = False
    people_count_checked = False
    follow_period_checked = False
    empty_group_checked = False
    total_checked = False
    brand_checked = False
    labels_checked = False
    share_checked = False
    identified_checked = False
    ref_checked = False

    ties_checked = False
    impossible_checked = False
    # A short follow-up ("only for jazz users") is read together with the previous question by the shape checks, so
    # they do not treat it as a new question that names no apps (bench 2026-11-26: an app ranking became one total).
    q_scope = question
    if turns and (is_follow_up(question) or len(question.split()) <= 6 or context.references(question, turns)):
        prev = next((m.get("content", "") for m in reversed(turns) if m.get("role") == "user"), "")
        q_scope = f"{prev} {question}".strip()
    if short:
        begun: set[str] = set()

        def run_early(sql: str) -> None:
            try:
                db.cached_query(tune.late_details(sql_guard.check(code_fixes(question, q_scope, lean.plain_sql(sql, names), turns, None, typed))),
                                timeout=settings.chat_query_seconds)
            except Exception:  # the reply's own run reports it
                pass

        def writing(text: str) -> None:
            if text.count("```") >= 2 and (sql := lean.finished_sql(text)) and sql not in begun:
                begun.add(sql)
                _pool.submit(progress.bind(run_early), sql)

        session.on_text = writing

        def start_again(problem: str):
            """A fresh attempt: a model that repeats a failing query keeps repeating it in the same conversation
            (2026-12-01: the same query ten times, 174 s). It gets the complete question without the earlier SQL, what
            went wrong, and some freedom to write it differently."""
            names.clear()
            fresh = context.sql_user_message(question, data_range, date.today().isoformat(), [],
                                             retrieval.similar(question, k=4), resolved_names(question, data_range, [], refs, True),
                                             short=True)
            fresh += (f"\n\n<failed_before>A query for this question failed: {problem} Work out afresh what one row of "
                      "the answer is, group by exactly those columns, and write a simpler query.</failed_before>")
            s = llm.open_session(cfg, system, [], shorthand.compress(fresh))
            s.temperature, s.max_tokens, s.on_text = 0.6, 1500, writing
            return s
    review_turn = None
    failures: dict[str, int] = {}
    heavy_errors: list[QueryError] = []
    ran = None
    for turn_no in range(max_turns):
        if cancel.is_set():
            raise Cancelled()
        if pending is not None and review_turn is not None and turn_no - review_turn > REVIEW_TURNS:
            break
        if turn_no:
            say("Working on the query")
        progress.emit(kind="ai", phase="thinking", turn=turn_no + 1)
        try:
            turn = session.send()
        except LLMError as e:
            if cancel.is_set():
                raise Cancelled() from e
            raise AgentError(str(e)) from e
        usage["turns"] += 1
        for k in ("input", "output", "cache_read"):
            usage[k] += turn.usage.get(k, 0)
        if cancel.is_set():
            raise Cancelled()
        if turn.stop == "refusal":
            raise AgentError("The AI declined to answer this request.")
        if turn.stop == "max_tokens":
            raise AgentError("The AI answer was cut off. Try a narrower question.")

        _debug(question, turn=turn_no, ai_s=getattr(session, "timing", None), tokens=turn.usage, calls=[{"tool": c.name, "sql": str(c.args.get("sql", ""))[:400] or None,
                                               "search": c.args.get("search")} for c in turn.tool_calls]
               or None, text=(turn.text or "")[:300] if not turn.tool_calls else None)
        confirms = [c for c in turn.tool_calls if c.name == "confirm_answer"]
        if confirms and pending is not None:
            say("Answer confirmed")
            p_plan, p_sql, p_result, p_key = pending
            return Answer(plan=note_missing(align_period_text(p_plan, p_plan.get("sql", "")), question), sql=p_sql, result=p_result, steps=steps,
                          usage=usage, tested=p_key in tested_sql)
        submits = [c for c in turn.tool_calls if c.name == "submit_answer"]
        others = [c for c in turn.tool_calls if c.name not in ("submit_answer", "confirm_answer")]

        results: list[tuple[ToolCall, str, bool]] = [
            (c, "Nothing to confirm yet. Submit your answer with submit_answer.", True) for c in confirms]
        if others:
            for c in others:
                say(_describe(c))
            results += list(_pool.map(progress.bind(lambda c: _run_tool(c, data_range)), others))
            for c, text, err in results:
                if c.name == "run_sql" and not err:
                    tested_sql.add(_norm_sql(str(c.args.get("sql", ""))))
                if err:
                    _debug(question, turn=turn_no, tool_error=c.name, message=str(text)[:400])

        plan_raw = None
        submit_call = None
        if submits:
            submit_call = submits[0]
            plan_raw = submit_call.args
            for extra in submits[1:]:
                results.append((extra, "Ignored: submit only one answer.", True))
        elif not turn.tool_calls:
            if short and lookups < 2 and (wanted := lean.lookup(turn.text)):
                lookups += 1
                say(f"Looking up “{wanted[1]}” in {wanted[0]}")
                try:
                    found = _tool_find_values(wanted[0], wanted[1], data_range)
                except (sql_guard.GuardError, QueryError) as e:
                    found = f"Error: {e}"
                session.add_user(f"{found}\nNow reply in the form UNDERSTOOD, ```sql, TITLE, NOTE.")
                continue
            plan_raw = (lean.parse(turn.text, names) if short else None) or _plan_from_text(turn.text)
            if plan_raw is None and pending is not None:
                say("Answer confirmed")
                p_plan, p_sql, p_result, p_key = pending
                return Answer(plan=note_missing(align_period_text(p_plan, p_plan.get("sql", "")), question), sql=p_sql,
                              result=p_result, steps=steps, usage=usage, tested=p_key in tested_sql)
            if plan_raw is None and _REFUSAL_TEXT.search((turn.text or "").strip()):
                plan_raw = {"status": "cannot_answer", "message": turn.text.strip()[:500], "understood": "", "sql": ""}
            if plan_raw is None:
                session.add_user("Reply in the form UNDERSTOOD, ```sql, TITLE, NOTE (or one ASK or CANNOT line)." if short
                                 else "Call the submit_answer tool with your answer. Do not answer in plain text.")
                continue

        if plan_raw is not None:
            plan = _normalize_plan(plan_raw)
            if last_plan is not None:
                for k in ("understood", "title", "explanation", "assumptions"):
                    if not plan[k] or (short and k == "explanation" and not plan_raw.get("explanation")):
                        plan[k] = last_plan[k]
                if not plan["chart"].get("type"):
                    plan["chart"] = last_plan["chart"]
            if plan["status"] == "ok" and not plan["understood"]:
                plan["understood"] = _fallback_understood(question, turns)
            if plan["status"] == "ok" and not plan["title"]:
                plan["title"] = " ".join(question.split()).rstrip("?. ")[:90]
            if plan["status"] == "ok":
                last_plan = plan
            feedback = None
            asks_missing = bool(_UNAVAILABLE.search(question.lower())) and not _STORED_IDS.search(question.lower())
            concept_hint = (concepts.hint_for(question)
                            if plan["status"] != "ok" and not concept_pushed and not asks_missing else "")
            fallback = concept_fallback(question, data_range) if plan["status"] != "ok" else None
            if concept_hint:
                concept_pushed = True
                say("Reconsidering the meaning of the question")
                ready = (f" A query that answers it (adapt it if the question asks for more):\n{fallback[4]}"
                         if fallback else "")
                if (city := concepts.city_in(question)):
                    ready += f" '{city}' is a city: filter with {concepts.city_filter(city + ' Pakistan')}."
                feedback = (f"Not accepted yet. {concept_hint} The data can answer the question with these apps, so "
                            "write the query using the concept's app_label list (state your interpretation as an "
                            f"assumption), test it, and submit it.{ready} Only if it truly cannot be answered, submit "
                            f"{plan['status']} again with the reason and what can be answered instead.")
            elif plan["status"] != "ok" and not ref_pushed and (pushed := refs or context.references(question, turns)):
                ref_pushed = True
                say("Using the rows of the earlier answer")
                feedback = ("Not accepted yet: the question can be answered without asking the user. " +
                            " ".join(context.reference_lines(pushed, wants_profile(question))) + " " + " ".join(shape_hints(question)) +
                            " Write the query, test it, and submit it.")
            elif plan["status"] == "clarify" and not clarify_pushed and not asks_missing and _lazy_clarify(question, plan):
                clarify_pushed = True
                say("Looking again before asking you")
                city = concepts.city_in(question)
                where = f" '{city}' is a city: use {concepts.city_filter(city + ' Pakistan')}." if city else ""
                feedback = ("Not accepted yet: the question can be answered without asking the user." + where +
                            " Look names up in the right column (cities: the last part of loc, neighbourhoods and "
                            "roads in loc, apps in app_label or app_concepts), use the defaults for anything not "
                            "stated, write the query, test it, and submit it. Ask the user only about a real "
                            "ambiguity, such as a place that exists in several cities.")
            elif plan["status"] != "ok" and not phone_pushed and (numbers := context.phones(question)):
                phone_pushed = True
                say("Looking the number up in its stored form")
                feedback = (f"Not accepted yet: a number is matched in subscriber_id exactly as it was typed. Query "
                            f"the question's period with {context.phone_sql(numbers)}, test it, and "
                            "submit it. Say the number has no records only if that query returns no rows.")
            elif plan["status"] != "ok" and not operator_pushed and (op_note := context.operator_note(question)):
                operator_pushed = True
                say("Using the operator codes")
                feedback = (f"Not accepted yet: the data can answer this. {op_note} Write the query with that filter, "
                            "test it, and submit it.")
            elif (plan["status"] == "cannot_answer" and not refusal_pushed and not asks_missing
                  and not (fallback and concept_pushed) and not _CHANGE_DATA.search(question.lower())):
                refusal_pushed = True
                say("Answering with the defaults")
                understood = (plan.get("understood") or "").strip()
                feedback = ("Not accepted yet: the data can answer this. Use the data dictionary's defaults for anything "
                            "the question does not state (all of Pakistan when no place is named, the last 7 full days "
                            "when no period is named, users with connections and volume_gb when no measure is named)"
                            + (f" and answer the question as you understood it: \"{understood}\"" if understood else "")
                            + ". Write the SQL and submit it. Submit cannot_answer again only if the data truly does not "
                            "hold what is asked, and then say exactly what is missing.")
            elif plan["status"] != "ok" and fallback and concept_pushed:
                ans = _answer_with_fallback(fallback, plan, steps, usage, say)
                if ans is not None:
                    return ans
                return Answer(plan=plan, steps=steps, usage=usage)
            elif plan["status"] != "ok":
                if (refusal_pushed or clarify_pushed) and _is_vague(question):
                    overview = _default_overview(question, data_range, steps, usage, say)
                    if overview is not None:
                        return overview
                if refusal_pushed and plan["status"] == "cannot_answer" and not missing_in(question.lower()):
                    fallback = _safe(profile_fallback, question, turns, data_range)
                    if fallback is not None:
                        say("Looking up the stored details directly")
                        f_plan, f_sql, f_result = fallback
                        return Answer(plan=f_plan, sql=f_sql, result=f_result, steps=steps, usage=usage, tested=True)
                return Answer(plan=plan, steps=steps, usage=usage)
            elif plan_raw.get("bad_name"):
                say("Fixing a name")
                feedback = (f"Not accepted. {plan_raw['bad_name']}. Use a name that is under <resolved> or in the data "
                            "guide, or filter the column directly (app_label, client_asn, requested_server).")
            elif not plan["sql"]:
                feedback = "The answer has status ok but no SQL. Submit again with the tested SQL."
            else:
                say("Checking the answer")
                submitted_key = _norm_sql(plan["sql"])
                plan["sql"] = code_fixes(question, q_scope, plan["sql"], turns, say, typed)
                if submitted_key in tested_sql:
                    tested_sql.add(_norm_sql(plan["sql"]))
                try:
                    checked = sql_guard.check(plan["sql"])
                    say("Running the final query")
                    result = db.cached_query(tune.late_details(checked), timeout=settings.chat_query_seconds)
                    # Fixes with one certain answer are made in code and the query run again (about a second)
                    # instead of sending it back to the model (about 25-40 s a round).
                    for label, problem, fixer in (
                            ("Showing small amounts in a smaller unit",
                             lambda r, s: not _NAMED_UNIT.search(question.lower()) and _safe(rounded_to_zero, r),
                             lambda s: _safe(fix_small_unit, s)),
                            ("Leaving out background traffic",
                             lambda r, s: _safe(generic_in_ranking, question, s, r),
                             lambda s: _safe(fix_background_excluded, s, question)),
                            ("Breaking ties in the ranking",
                             lambda r, s: _safe(ties_without_tiebreak, s, r), lambda s: _safe(fix_tiebreak, s)),
                            ("Counting them instead of listing them",
                             lambda r, s: _safe(total_as_list, question, r, turns),
                             lambda s: _safe(fix_count_of_list, question, s)),
                            ("Leaving out records with no value",
                             lambda r, s: _safe(empty_group_in_ranking, r, s), lambda s: _safe(fix_empty_group, s)),
                            ("Keeping identified subscribers only",
                             lambda r, s: _safe(unidentified_in_list, s, r), lambda s: _safe(fix_list_identified, s))):
                        if not problem(result, plan["sql"]) or not (better := fixer(plan["sql"])):
                            continue
                        try:
                            better_checked = sql_guard.check(better)
                            better_result = db.cached_query(tune.late_details(better_checked), timeout=settings.chat_query_seconds)
                        except (sql_guard.GuardError, QueryError):
                            continue
                        if better_result.rows and not problem(better_result, better):
                            say(label)
                            if _norm_sql(plan["sql"]) in tested_sql:
                                tested_sql.add(_norm_sql(better))
                            plan["sql"], checked, result = better, better_checked, better_result
                except (sql_guard.GuardError, QueryError) as e:
                    kind = getattr(e, "kind", "")
                    if kind == "cancelled" or cancel.is_set():
                        raise Cancelled() from e
                    if kind in ("network", "stalled"):
                        raise AgentError(str(e)) from e
                    failed_key = _norm_sql(plan["sql"])
                    failures[failed_key] = failures.get(failed_key, 0) + 1
                    if kind in ("timeout", "memory", "limit"):
                        heavy_errors.append(e)
                        if len(heavy_errors) >= 2:
                            raise AgentError(str(e)) from e
                        say("Making the query lighter")
                        feedback = (f"Not accepted. The query is too heavy for the database: {e} Write a lighter query "
                                    "that still answers the same question with the same period and filters: read the "
                                    "table once (no self-join, no IN-subquery over the whole period unless the question "
                                    "needs it); when listing subscribers keep only identified ones "
                                    "(position(subscriber_id, '_') = 0); give counts (uniqExact) instead of lists of "
                                    "every server, app or address per row unless the question asks for the lists; "
                                    "keep a LIMIT. Test it with run_sql, then submit.")
                    elif short and failures[failed_key] > 1:
                        restarts += 1
                        if restarts > 2:
                            break
                        say("Writing the query again in another way")
                        session = start_again(str(e)[:300])
                        continue
                    elif failures[failed_key] > 1:
                        say("Fixing the query")
                        feedback = (f"Not accepted. You submitted the SAME SQL again and it fails the same way: {e}. "
                                    "Do not resend it. Write a simpler query: no subquery unless it is needed, and select "
                                    "the table's columns directly (a column renamed inside a subquery is only known by "
                                    "its new name outside it). Test it with run_sql, then submit.")
                        if _AVERAGE.search(q_scope.lower()) and not _BREAKDOWN_WORDS.search(question.lower()):
                            # Bench 2026-11-26: the same failing average query was sent five times (12 rounds).
                            feedback += (" This is one average over the period: no subquery is needed. Use exactly: "
                                         f"SELECT {average_formula(q_scope)} FROM {settings.full_table} WHERE <the "
                                         "period and filters of your query>.")
                    else:
                        say("Fixing the query")
                        feedback = f"Not accepted. The SQL failed when run: {e}. Fix it, test it with run_sql, then submit again."
                else:
                    key = _norm_sql(plan["sql"])
                    empty_col = uses_empty_column(plan["sql"])
                    if result.rows and not empty_col:
                        ran = (plan, checked, result, key)
                    if empty_col and empty_col_checked:
                        cols = ", ".join(c for c in (dictionary.base().get("empty_columns") or {}).get("list", [])
                                         if c in plan["sql"])
                        return Answer(plan={**plan, "status": "cannot_answer", "sql": "",
                                            "message": f"This data has no {cols.replace('_', ' ')} information (the "
                                                       "column is empty in every record), so this cannot be answered. "
                                                       "Ask about apps, places, times, servers or subscribers instead."},
                                      steps=steps, usage=usage)
                    if empty_col:
                        empty_col_checked = True
                        say("Checking the columns used")
                        feedback = empty_col
                    elif not result.rows and key not in empty_checked:
                        empty_checked.add(key)
                        say("Double-checking an empty result")
                        feedback = ("Not accepted yet: the query returned no rows. Check the names with find_values, "
                                    "the period and the filters. If no rows is truly the right answer, submit the same "
                                    "SQL again and say so in the explanation.")
                    elif (wrong := period_mismatch(question, plan["sql"], data_range)) and key not in period_flagged:
                        period_flagged.add(key)
                        say("Fixing the dates")
                        feedback = wrong
                    elif not ref_checked and (dropped := _safe(reference_dropped, question, plan["sql"], turns, refs)):
                        ref_checked = True
                        say("Using the rows of the earlier answer")
                        feedback = dropped
                    elif (stranger := _safe(wrong_person, question, plan["sql"])):
                        # Never shown, not even as a draft, and checked on every round.
                        ran = None
                        say("Making sure it is about the right person")
                        feedback = stranger
                    elif not isp_checked and (no_name := _safe(entity_missing, question, plan["sql"], turns,
                                                               _limited_to(refs, plan["sql"]))):
                        isp_checked = True
                        say("Adding the names the question gives")
                        feedback = no_name
                    elif not labels_checked and (gaps := _safe(app_labels_incomplete, question, plan["sql"])):
                        labels_checked = True
                        say("Including every label of the app")
                        feedback = gaps
                    elif not brand_checked and not _GROUPS_BY_SUB.search(plan["sql"]) and (
                            brands := _safe(isp_split_in_ranking, result)):
                        brand_checked = True
                        say("One row per ISP brand")
                        feedback = brands
                    elif not total_checked and (one := _safe(total_as_list, question, result, turns)):
                        total_checked = True
                        say("Returning one total")
                        feedback = one
                    elif not share_checked and (whole := _safe(share_of_itself, question, plan["sql"], result)):
                        share_checked = True
                        say("Dividing by the whole")
                        feedback = whole
                    elif not identified_checked and (alltraffic := _safe(identified_filter_on_traffic, question, plan["sql"])):
                        identified_checked = True
                        say("Counting all traffic")
                        feedback = alltraffic
                    elif not people_count_checked and (rows_people := _safe(rows_counted_as_people, question, plan["sql"])):
                        people_count_checked = True
                        say("Counting people, not connections")
                        feedback = rows_people
                    elif not follow_period_checked and (fperiod := _safe(follow_up_period_changed, question, plan["sql"], turns)):
                        follow_period_checked = True
                        say("Keeping the earlier period")
                        feedback = fperiod
                    elif not placeholder_checked and (holder := _safe(placeholder_in_sql, plan["sql"])):
                        placeholder_checked = True
                        say("Using real values")
                        feedback = holder
                    elif follow_filters_checked < 2 and (kept := _safe(follow_up_dropped_filters, question, plan["sql"], turns)):
                        follow_filters_checked += 1
                        say("Keeping the filters of the earlier answer")
                        feedback = kept
                    elif not unasked_kind_checked and (kind_extra := _safe(unasked_app_filter, question, plan["sql"], turns)):
                        unasked_kind_checked = True
                        say("Removing filters the question did not ask for")
                        feedback = kind_extra
                    elif not app_ignored_checked and (ignored := _safe(app_ignored, question, plan["sql"])):
                        app_ignored_checked = True
                        say("Adding the app the question names")
                        feedback = ignored
                    elif (one_person := _safe(top_person_shape, question, plan["sql"])) and "top_person" not in field_checked:
                        field_checked.add("top_person")
                        say("Answering about the one person asked about")
                        feedback = one_person
                    elif (inside := _safe(share_inside_its_filter, plan["sql"])) and "share_inside" not in field_checked:
                        field_checked.add("share_inside")
                        say("Dividing by the whole, not by the part")
                        feedback = inside
                    elif (rows_share := _safe(people_share_as_rows, question, plan["sql"])) and "people_share" not in field_checked:
                        field_checked.add("people_share")
                        say("Counting the share of people")
                        feedback = rows_share
                    elif (per_app := _safe(per_app_user_denominator, question, plan["sql"])) and "per_app_user" not in field_checked:
                        field_checked.add("per_app_user")
                        say("Dividing by the app's own users")
                        feedback = per_app
                    elif (overlap := _safe(two_periods_overlap, plan["sql"])) and "periods" not in field_checked:
                        field_checked.add("periods")
                        say("Comparing periods of the same length")
                        feedback = overlap
                    elif (conns := _safe(connections_answered_as_people, question, plan["sql"])) and "conns" not in field_checked:
                        field_checked.add("conns")
                        say("Counting connections, not people")
                        feedback = conns
                    elif (updown := _safe(updown_share_missing, question, plan["sql"])) and "updown" not in field_checked:
                        field_checked.add("updown")
                        say("Measuring the upload or download part")
                        feedback = updown
                    elif (wrong_unit := _safe(scale_mismatch, plan["sql"])) and "units" not in field_checked:
                        field_checked.add("units")
                        say("Comparing amounts in the same unit")
                        feedback = wrong_unit
                    elif (app_rank := _safe(ranked_without_the_app, question, plan["sql"])) and "app_users" not in field_checked:
                        field_checked.add("app_users")
                        say("Picking the people by the app's own data")
                        feedback = app_rank
                    elif not average_checked and (avg_missing := _safe(average_missing, question, plan["sql"])):
                        average_checked = True
                        say("Computing the average per user")
                        feedback = avg_missing
                    elif not per_user_checked and (per_user := _safe(per_user_with_unidentified, question, plan["sql"])):
                        per_user_checked = True
                        say("Averaging over identified subscribers")
                        feedback = per_user
                    elif (fc := _safe(field_checks, question, plan["sql"], field_checked)):
                        field_checked.add(fc[0])
                        say(fc[1])
                        feedback = fc[2]
                    elif not negation_checked and (neg := _safe(negation_as_row_filter, question, plan["sql"])):
                        negation_checked = True
                        say("Checking who did not use it, person by person")
                        feedback = neg
                    elif not outside_checked and (outside := _safe(period_outside_data, plan["sql"], data_range)):
                        outside_checked = True
                        say("Using dates inside the data")
                        feedback = outside
                    elif not default_rank_checked and (default_rank := _safe(default_ranking_measure, question, plan["sql"], turns)):
                        default_rank_checked = True
                        say("Ranking by the default measure")
                        feedback = default_rank
                    elif not measure_checked and (asked := _safe(measure_or_limit_mismatch, question, plan["sql"], turns)):
                        measure_checked = True
                        say("Ranking by the measure the question asks for")
                        feedback = asked
                    elif not zero_checked and not _NAMED_UNIT.search(question.lower()) and (zeros := _safe(rounded_to_zero, result)):
                        zero_checked = True
                        say("Showing small amounts in a smaller unit")
                        feedback = zeros
                    elif not subs_checked and (subs := _safe(subscriber_shape, question, plan["sql"], result)):
                        subs_checked = True
                        say("Listing individual subscribers")
                        feedback = subs
                    elif not place_checked and not _limited_to(refs, plan["sql"]) and (
                            wrong_place := place_mismatch(question, plan["sql"])):
                        place_checked = True
                        say("Fixing the place")
                        feedback = wrong_place
                    elif not shape_checked and (shape := ranking_as_total(q_scope, result)
                                                or unasked_app_breakdown(q_scope, result)):
                        shape_checked = True
                        say("Ranking instead of one total")
                        feedback = shape
                    elif not grouped_checked and (split := labels_not_grouped(question, result)):
                        grouped_checked = True
                        say("Showing one row per app")
                        feedback = split
                    elif not empty_group_checked and (empty := _safe(empty_group_in_ranking, result, plan["sql"])):
                        empty_group_checked = True
                        say("Leaving out records with no value")
                        feedback = empty
                    elif not unknown_city_checked and (unknown := unknown_city_in_ranking(result)):
                        unknown_city_checked = True
                        say("Leaving out records with no known city")
                        feedback = unknown
                    elif not old_place_checked and (old_place := follow_up_kept_old_place(question, plan["sql"], turns)):
                        old_place_checked = True
                        say("Switching to the new place")
                        feedback = old_place
                    elif not unasked_checked and (extra_place := unasked_place(question, plan["sql"], turns)):
                        unasked_checked = True
                        say("Removing places the question did not name")
                        feedback = extra_place
                    elif not generic_checked and (noise := generic_in_ranking(question, plan["sql"], result)):
                        generic_checked = True
                        say("Leaving out background traffic")
                        feedback = noise
                    elif not impossible_checked and (odd := _safe(impossible_share, q_scope, result)):
                        impossible_checked = True
                        say("Checking the percentage")
                        feedback = odd
                    elif not ties_checked and (tied := _safe(ties_without_tiebreak, plan["sql"], result)):
                        ties_checked = True
                        say("Breaking ties in the ranking")
                        feedback = tied
                    elif not bucket_checked and (extra := extra_other_bucket(question, result)):
                        bucket_checked = True
                        say("Leaving out groups the question did not ask for")
                        feedback = extra
                    elif not apps_checked and (gone := named_app_missing(question, plan["sql"])):
                        apps_checked = True
                        say("Adding the apps the question names")
                        feedback = gone
                    elif not cities_checked and (merged := cities_merged(question, plan["sql"])):
                        cities_checked = True
                        say("Showing each city separately")
                        feedback = merged
                    elif not concept_checked and (gap := concept_incomplete(question, plan["sql"])):
                        concept_checked = True
                        say("Checking the app group is complete")
                        feedback = gap
                    elif review and not reviewed and turn_no < max_turns - 2:
                        reviewed = True
                        review_turn = turn_no
                        pending = (plan, checked, result, key)
                        say("Checking the query against the question")
                        feedback = _review_request(plan, result, context.date_helpers(data_range))
                    else:
                        return Answer(plan=note_missing(align_period_text(plan, plan["sql"]), question), sql=checked, result=result, steps=steps, usage=usage,
                                      tested=key in tested_sql)
            waited = time.monotonic() - started
            _debug(question, turn=turn_no, status=plan.get("status"), feedback=(feedback or "")[:400],
                   sql=(plan.get("sql") or "")[:2000] or None, waited=round(waited, 1))
            if ran is not None and not extra_note and review_turn == turn_no and pending is not None:
                # Only a result that passed every check is shown early: as a draft while the AI checks it once more.
                # A result a check rejected is never shown (2026-12-02: a 100% share stayed on screen as a draft).
                shown = Answer(plan=note_missing(align_period_text(dict(ran[0]), ran[0]["sql"]), question), sql=ran[1],
                               result=ran[2], steps=list(steps), usage=dict(usage), tested=ran[3] in tested_sql)
                if preview is not None and not previewed and waited > 0.5 * settings.time_budget:
                    previewed = True
                    preview(_draft(shown, f"{steps[-1]}." if steps else ""))
            if submit_call is not None:
                results.append((submit_call, feedback, True))
            else:
                session.add_user(lean.feedback(feedback) if short else feedback)
                continue

        if results:
            left = max_turns - turn_no - 1
            if left <= 2:
                call, text, err = results[-1]
                results[-1] = (call, text + f"\n\n(Only {left} turn(s) left: submit your best tested answer now, or call confirm_answer if the answer under review is right.)", err)
            session.add_tool_results(results)

    if pending is not None:
        say("Using the answer that passed the checks")
        p_plan, p_sql, p_result, p_key = pending
        return Answer(plan=note_missing(align_period_text(p_plan, p_plan.get("sql", "")), question), sql=p_sql,
                      result=p_result, steps=steps, usage=usage, tested=p_key in tested_sql)
    if ran is not None:
        say("Showing the last answer that ran")
        r_plan, r_sql, r_result, r_key = ran
        r_plan = dict(r_plan)
        r_plan["explanation"] = ((r_plan.get("explanation") or "").rstrip() + " Note: the AI ran out of time while "
                                 "improving this answer, so check the period and filters shown before relying on it.").strip()
        return Answer(plan=note_missing(align_period_text(r_plan, r_plan.get("sql", "")), question), sql=r_sql,
                      result=r_result, steps=steps, usage=usage, tested=r_key in tested_sql)
    fallback = _safe(profile_fallback, question, turns, data_range)
    if fallback is not None:
        say("Looking up the stored details directly")
        f_plan, f_sql, f_result = fallback
        return Answer(plan=f_plan, sql=f_sql, result=f_result, steps=steps, usage=usage, tested=True)
    if heavy_errors:
        raise AgentError(str(heavy_errors[-1]))
    raise AgentError("The AI could not produce a working query for this question. Try rephrasing it, or be more specific.")


_PROFILE_DEFAULT = ("arrayStringConcat(arraySort(groupUniqArrayIf(loc, loc != '')), ' | ') AS address, arrayStringConcat(arraySort(groupUniqArrayIf(client_asn, client_asn != '')), ' | ') AS isp, "
                    f"arrayStringConcat(arraySort(groupUniqArrayIf({concepts.LOC_CITY}, loc != '')), ' | ') AS city")


def profile_fallback(question: str, turns: list[dict] | None, data_range: dict):
    from datetime import timedelta
    refs = context.references(question, turns) if turns else []
    if not refs or refs[0]["column"] != "subscriber_id" or not wants_profile(question):
        return identifier_fallback(question, turns, data_range)
    ids = context._stored_values("subscriber_id", refs[0]["values"])
    hint = shape_hints(question)
    m = re.search(r"SELECT subscriber_id, (.*?) \.\.\. GROUP BY", " ".join(hint))
    cols = m.group(1) if m else _PROFILE_DEFAULT
    span = follow_up_period(question, turns) or (lambda p: (p[1], p[2]) if p else None)(question_period(question, data_range))
    if not span:
        return None
    start, end = span
    tz = settings.timezone
    id_list = ", ".join("'" + i.replace("'", "") + "'" for i in ids)
    sql = (f"SELECT subscriber_id, {cols}\nFROM {settings.full_table}\n"
           f"WHERE start_time >= toUnixTimestamp('{start.isoformat()} 00:00:00', '{tz}')\n"
           f"  AND start_time <  toUnixTimestamp('{(end + timedelta(days=1)).isoformat()} 00:00:00', '{tz}')\n"
           f"  AND subscriber_id IN ({id_list})\nGROUP BY subscriber_id")
    checked = sql_guard.check(sql)
    result = db.cached_query(tune.late_details(checked), timeout=settings.chat_query_seconds)
    if not result.rows:
        return None
    plan = {"understood": f"Stored details of the {len(ids)} subscriber(s) from the earlier answer, {_fmt_period(start, end)}.",
            "status": "ok", "title": "Subscriber details", "sql": sql,
            "explanation": "The stored details (address, ISP, city and what else was asked) of the subscribers in the "
                           "earlier answer, looked up directly.",
            "assumptions": [], "chart": {"type": "table", "x": "", "y": "", "series": ""}, "message": ""}
    return align_period_text(plan, sql), checked, result


def identifier_fallback(question: str, turns: list[dict] | None, data_range: dict):
    from datetime import timedelta
    ents = catalog.entities(question)
    subs = [e for e in ents if e.kind == "subscriber" and "_" not in e.name]
    keys = [e for e in ents if e.kind in ("imsi", "imei", "ip")]
    if not subs and not keys:
        return None
    span = follow_up_period(question, turns) or (lambda p: (p[1], p[2]) if p else None)(question_period(question, data_range))
    if not span:
        return None
    start, end = span
    tz = settings.timezone
    period = (f"start_time >= toUnixTimestamp('{start.isoformat()} 00:00:00', '{tz}')\n"
              f"  AND start_time <  toUnixTimestamp('{(end + timedelta(days=1)).isoformat()} 00:00:00', '{tz}')")
    if keys and not subs:
        e = keys[0]
        sql = (f"SELECT subscriber_id, count() AS connections, anyIf(client_asn, client_asn != '') AS isp, "
               f"anyIf({concepts.LOC_CITY}, loc != '') AS city\nFROM {settings.full_table}\nWHERE {period}\n  AND {e.sql}\n"
               f"GROUP BY subscriber_id\nORDER BY connections DESC\nLIMIT 50")
        title, what = f"Who has {e.kind.upper() if e.kind != 'ip' else 'IP'} {e.name}", f"the subscribers seen with {e.name}"
    elif subs and wants_profile(question):
        hint = shape_hints(question)
        m = re.search(r"SELECT subscriber_id, (.*?) \.\.\. GROUP BY", " ".join(hint))
        cols = m.group(1) if m else _PROFILE_DEFAULT
        flt = " OR ".join(f"({e.sql})" for e in subs)
        sql = (f"SELECT subscriber_id, {cols}\nFROM {settings.full_table}\nWHERE {period}\n  AND ({flt})\n"
               f"GROUP BY subscriber_id")
        title, what = "Subscriber details", "the stored details of " + ", ".join(e.name for e in subs)
    else:
        return None
    checked = sql_guard.check(sql)
    result = db.cached_query(tune.late_details(checked), timeout=settings.chat_query_seconds)
    if not result.rows:
        return None
    plan = {"understood": f"{title}, {_fmt_period(start, end)}.", "status": "ok", "title": title, "sql": sql,
            "explanation": f"Looked up directly: {what}, {_fmt_period(start, end)}.",
            "assumptions": [], "chart": {"type": "table", "x": "", "y": "", "series": ""}, "message": ""}
    return align_period_text(plan, sql), checked, result


_PERIOD_WORDS = [
    (re.compile(r"\b(day before yesterday|parso|parson)\b"), "day_before"),
    (re.compile(r"\b(yesterday|yday|kal|today|aaj|aj|last night|tonight)\b"), "day"),
    (re.compile(r"\b(last|past|pichl[aeiy]*)\s*(3|three|teen)\s*(days?|din)\b"), "3d"),
    (re.compile(r"\b(last|past|pichl[aeiy]*)\s*(7|seven|saat)\s*(days?|din)\b|\b(last|past|pichl[aeiy]*)\s*(week|wk|hafta|hafte|haftay)\b"), "7d"),
    (re.compile(r"\b(last|past)\s*(10|ten)\s*days?\b"), "10d"),
    (re.compile(r"\b(last|past)\s*(14\s*days?|2\s*weeks?|two\s*weeks?)\b"), "14d"),
    (re.compile(r"\b(last|past)\s*30\s*days?\b"), "30d"),
    (re.compile(r"\b(this month|is mahine|is mahinay)\b"), "this_month"),
    (re.compile(r"\b(last|past)\s*24\s*(hours?|hrs?)\b"), "day"),
    (re.compile(r"\b(last|past|previous)\s*fortnight\b"), "14d"),
    (re.compile(r"\b(previous|prior)\s*(week|7 days)\b"), "7d"),
    (re.compile(r"\bthis\s*(week|hafta|hafte)\b"), "this_week"),
    (re.compile(r"\b(last|previous|prior|pichl[aeiy]*)\s*(month|mahin[ae])\b|\b(in|during|for|of)\s+october\b(?!\s*\d)"),
     "prev_month"),
    (re.compile(r"\b(whole|entire|full|all the|all)\s+(data|period|dataset|records)\b|\ball[- ]time\b|"
                r"\bsince the (start|beginning)\b"), "all"),
    (re.compile(r"\b(last|this|past|over the|on the|at the|previous)\s*weekend\b"), "weekend"),
]
_TIME_REF = re.compile(
    r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\b|\b20\d\d\b|\b\d{1,2}[/.-]\d{1,2}\b"
    r"|\b\d{1,2}(st|nd|rd|th)\b|\b(today|yesterday|yday|tomorrow|kal|aaj|aj|parso|last night|tonight|week|weeks|wk|"
    r"weekly|month|months|monthly|mahine|mahina|hafta|hafte|haftay|days?|din|"
    r"weekend|all time|all data|overall|ever|total period|monday|tuesday|wednesday|thursday|friday|saturday|sunday|"
    r"somwar|mangal|budh|jumerat|jumma|juma|itwar)\b"
    r"|\b(since|between|from|until|till|during|after|before)\s+(the\s+)?((?!\d{1,2}(:\d\d)?\s*(am|pm|baje|o'?clock|:|h\b|"
    r"hrs|hours))\d|last|this|past|previous|yesterday|today|kal|"
    r"jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec|mon|tue|wed|thu|fri|sat|sun)")
_FOLLOW_UP = re.compile(r"^(and|aur|or|also|now|only|same|what about|how about|ab|sirf|phir)\b")
_SUBJECT = re.compile(r"(?<![a-z])(apps?|users?|people|ppl|log|data|traffic|usage|volume|connections?|sites?|servers?|"
                      r"subscribers?|records?|hour|peak|cities|city)(?![a-z])")


def is_follow_up(question: str) -> bool:
    q = question.strip().lower()
    if len(q.split()) > 6:
        return False
    if _FOLLOW_UP.search(q):
        return True
    if not q.rstrip().endswith("?"):
        return False
    return not (_SUBJECT.search(q) or concepts.match(q) or concepts.apps_in(q))


def _answer_with_fallback(fallback, model_plan: dict, steps: list, usage: dict, say) -> Answer | None:
    c, start, end, city, sql, total = fallback
    name = c["key"].replace("_", " ")
    say(f"Answering with the standard {'count' if total else 'ranking'} of {name} apps")
    try:
        checked = sql_guard.check(sql)
        result = db.cached_query(tune.late_details(checked), timeout=settings.chat_query_seconds)
    except (sql_guard.GuardError, QueryError):
        return None
    if not result.rows:
        return None
    where = f" in {city}" if city else ""
    when = f" on {_fmt_period(start, end)}" if start == end else f" from {_fmt_period(start, end)}"
    plan = {
        "understood": f"Which {name} apps were used the most{where}{when}?",
        "status": "ok",
        "title": f"Most used {name} apps{', ' + city if city else ''}",
        "sql": sql,
        "explanation": (f"Ranks every app in the '{name}' group ({c['description']}) by identified users, then by "
                        "connections. Produced by the system's standard ranking, because the AI did not complete this "
                        "question."),
        "assumptions": [{"label": "Group", "value": f"{name}: {concepts.summary(c['key'])}"},
                        {"label": "Measure", "value": "Identified users, then connections"}]
                       + ([{"label": "Area", "value": f"{city} (city level)"}] if city else []),
        "chart": {"type": "bar", "x": "app", "y": "users", "series": ""},
        "message": "",
    }
    if total:
        one = c["labels"][0] if len(c["labels"]) == 1 or name.lower() in c["labels"][0].lower() else ""
        what = one or f"{name} apps"
        plan.update({
            "understood": f"How many people used {what}{where}{when}?",
            "title": f"People using {what}{', ' + city if city else ''}",
            "explanation": (f"Counts the identified users of every app in the '{name}' group ({c['description']}) "
                            "together, each person once, with their connections and data volume. Produced by the "
                            "system's standard count, because the AI did not complete this question."),
            "chart": {"type": "table", "x": "", "y": "", "series": ""},
        })
        plan["assumptions"][1] = {"label": "Measure", "value": "Identified users (each counted once), connections, volume"}
    return Answer(plan=align_period_text(plan, sql), sql=checked, result=result, steps=steps, usage=usage, tested=True)


def labels_not_grouped(question: str, result) -> str | None:
    names = concepts.apps_in(question)
    if len(names) < 2 or result is None or not result.rows:
        return None
    cat = concepts.catalogue()
    for i, c in enumerate(result.columns):
        if c["name"].lower() not in ("app", "app_label", "application"):
            continue
        values = {str(r[i]) for r in result.rows}
        split = [n for n in names if len(values & set(cat[n]["labels"] if n in cat else concepts.app_names()[n])) > 1]
        if split:
            groups = ", ".join(
                f"'{n}' for app_label IN (" + ", ".join(f"'{x}'" for x in (cat[n]["labels"] if n in cat else concepts.app_names()[n])) + ")"
                for n in names)
            return (f"Not accepted yet: the question compares apps, but {', '.join(split)} "
                    f"{'is' if len(split) == 1 else 'are'} split over several rows, one per label. Show one row per app "
                    f"(and per city if the question names several): name each app with multiIf ({groups}) and group by "
                    "that name, so uniqIf counts each person once per app. Test, and submit again.")
    return None


def ranking_as_total(question: str, result) -> str | None:
    q = question.lower()
    # "used by Jazz users" is not a ranking (2026-12-02: a correct share was sent back and replaced by a list of apps)
    ranked = re.sub(r"(?<![a-z])by\s+(?!(apps?|cit(y|ies)|isps?|operators?|networks?|days?|dates?|hours?|websites?|sites?|"
                    r"domains?|categor(y|ies)|areas?|countr(y|ies)|servers?|brands?)\b)", " ", q)
    # "Data volume per day ... on 20 October": one day gives one row (2026-12-02: sent back, answered as top apps).
    ranked = re.sub(r"(?<![a-z])(per|each|every|by)\s+(the\s+)?(day|date|hour|week|month)s?\b(\s+of\s+the\s+day)?", " ", ranked)
    if result is None or len(result.rows) != 1 or concepts.wants_total(q) or not concepts._RANK_INTENT.search(ranked):
        return None
    if re.search(r"(?<![a-z])(share|percent|percentage|proportion|ratio|fraction|what part|how much of|hissa)(?![a-z])|%", q):
        return None
    if _AVERAGE.search(q) or _TOTAL_WORDS.search(q):
        return None
    if any("String" in str(c.get("type", "")) for c in result.columns):
        return None
    return ("Not accepted yet: the question asks which is used the most, so it needs a ranking, but the result is one "
            "total. List the apps (or places, or hours) the question is about with their users, connections and "
            "volume_gb, ordered by the team's default, test, and submit again.")


_TOTAL_WORDS = re.compile(r"(?<![a-z])(total|overall|altogether|in all|kul|how much|kitna|kitni|how many|kitne|count|"
                          r"count of|number of|sum of|average|avg|mean|ratio|times more|kitne guna|guna)(?![a-z])")
_BREAKDOWN_WORDS = re.compile(
    r"(?<![a-z])(per(?!\s+(user|person|subscriber|head|customer|connection|session|people))|each(?!\s+(user|person|subscriber))|"
    r"every(?!\s+(user|person|subscriber))|wise|breakdown|split|which|top|most|least|rank|ranking|list|vs|versus|compare|kon|kaun|"
    r"konsi|kaunsi|trend|daily|hourly|by\s+(apps?|city|cities|isps?|operators?|networks?|days?|dates?|hours?|websites?|"
    r"sites?|domains?|categor(?:y|ies)|areas?|users?|subscribers?|countr(?:y|ies)|servers?|weekday))(?![a-z])")


def isp_split_in_ranking(result) -> str | None:
    if result is None or len(result.rows) < 2:
        return None
    for i, c in enumerate(result.columns):
        if "String" not in str(c.get("type", "String")):
            continue
        split = concepts.isp_brands_split([str(r[i]) for r in result.rows])
        if split:
            return (f"Not accepted yet: {', '.join(split)} appear{'s' if len(split) == 1 else ''} on several rows, one per "
                    "stored name, so the brand's total and rank are wrong. Group by brand instead: "
                    f"{concepts.isp_brand_sql()} AS isp ... GROUP BY isp. Test, and submit again.")
    return None


_FILTER_COLS = ("client_location", "client_asn", "app_label", "app_category", "requested_server", "subscriber_id",
                "server_location", "server_asn", "imei", "imsi", "client_ip", "server_ip", "mnc")
_ENTITY_COLUMN = {"city": "client_location", "region": "client_location", "place": "client_location",
                  "isp": "client_asn", "sim": "mnc", "website": "requested_server", "area": "loc", "road": "loc",
                  "subscriber": "subscriber_id", "server_country": "server_location", "server_org": "server_asn",
                  "imei": "imei", "imsi": "imsi", "ip": "client_ip", "category": "app_category"}
_CONTINUES = re.compile(r"^\s*(and|also|same|now|only|just|what about|how about|then|aur|sirf|ab)(?![a-z])")


def _where_filters(sql: str) -> list[tuple[str, list[str], str]]:
    where = re.split(r"(?i)\bWHERE\b", sql or "", maxsplit=1)
    if len(where) < 2:
        return []
    w = re.split(r"(?i)\bGROUP\s+BY\b|\bORDER\s+BY\b|\bLIMIT\b|\bHAVING\b", where[1])[0]
    out = []
    cols = "|".join(_FILTER_COLS)
    for m in re.finditer(rf"(?<![\w.])(NOT\s+)?({cols})\s*(=|IN)\s*(\([^)]*\)|'[^']*')", w, re.I):
        if m.group(1):
            continue
        vals = re.findall(r"'((?:[^'\\]|\\.)*)'", m.group(4))
        if vals:
            out.append((m.group(2).lower(), vals, m.group(0)))
    for m in re.finditer(r"\bloc\s+I?LIKE\s+'%?([^'%]+)%?'", w, re.I):
        out.append(("loc", [m.group(1)], m.group(0)))
    for m in re.finditer(r"endsWith\(\s*server_location\s*,\s*'([^']+)'\s*\)", w, re.I):
        out.append(("server_location", [m.group(1)], m.group(0)))
    if re.search(r"block_type\s*(>|!=|<>)\s*0", w, re.I):
        out.append(("block_type", ["block_type"], "block_type > 0"))
    return out


_HOW_MANY_PEOPLE = re.compile(r"(?<![a-z])(how many|number of|count of|kitne|kitni)\s+(\w+\s+){0,3}?"
                              r"(users?|people|persons?|subscribers?|customers?|of them|of these|of those|numbers?|log)(?![a-z])")


def _call_end(s: str, open_at: int) -> int:
    depth, i = 1, open_at + 1
    while i < len(s) and depth:
        depth += {"(": 1, ")": -1}.get(s[i], 0)
        i += 1
    return i


_CONNECTION_WORDS = re.compile(r"(?<![a-z])(connections?|sessions?|records?|hits?|visits?|requests?|flows?|times)(?![a-z])")


def asks_people_count(question: str) -> bool:
    """How many PEOPLE: 'how many users ...', 'Hyderabad users of Instagram who never used IMO, how many?'. Not when the
    count is of connections ('count of connections from Telenor subscribers')."""
    q = (question or "").lower()
    if _CONNECTION_WORDS.search(q):
        return False
    return bool(_HOW_MANY_PEOPLE.search(q) or (
        re.search(r"(?<![a-z])(how many|number of|count of|kitne|kitni)(?![a-z])", q)
        and re.search(r"(?<![a-z])(users?|people|persons?|subscribers?|customers?)(?![a-z])", q)))


def connections_answered_as_people(question: str, sql: str) -> str | None:
    """The question counts connections ('count of connections from Telenor subscribers'), the SQL counts people."""
    q = (question or "").lower()
    if not re.search(r"(?<![a-z])(connections?|sessions?)(?![a-z])", q) or re.search(r"(?<![a-z])(per user|per person|"
                                                                                  r"average|avg|share|percent)", q):
        return None
    head = re.split(r"(?i)\bFROM\b", sql or "", maxsplit=1)[0]
    if re.search(r"(?i)\bcount\s*\(|countIf\s*\(", head) or not re.search(r"(?i)uniq\w*\(\s*subscriber_id", head):
        return None
    return ("Not accepted yet: the question counts CONNECTIONS (records), but the SQL counts people. Use count() AS "
            "connections (keep every filter: the subscribers' ISP or city filters the records). Test, and submit again.")


def fix_people_counted_as_rows(question: str, sql: str) -> str | None:
    """countIf(<condition>) AS vpn_users counts connections, not people (2026-12-02: 137,226 'VPN users', a 115% share,
    and the second and third queries did the same). When the question asks how many people and a countIf is named as
    people, every countIf with that condition becomes the number of identified people with it."""
    if not asks_people_count(question):
        return None
    s = sql or ""
    named = []
    for m in re.finditer(r"(?i)\bcountIf\s*\(", s):
        end = _call_end(s, m.end() - 1)
        alias = re.match(r"(?is)\s*AS\s+(\w+)", s[end:])
        if alias and re.search(r"(?i)users?|people|persons?|subscribers?|customers?", alias.group(1)) and not re.search(
                r"(?i)conn|record|session|hit|request|row", alias.group(1)):
            named.append(s[m.end():end - 1].strip())
    if not named:
        return None
    out, i = [], 0
    for m in re.finditer(r"(?i)\bcountIf\s*\(", s):
        if m.start() < i:
            continue
        end = _call_end(s, m.end() - 1)
        cond = s[m.end():end - 1].strip()
        if cond in named:
            out.append(s[i:m.start()] + f"uniqExactIf(subscriber_id, position(subscriber_id, '_') = 0 AND ({cond}))")
            i = end
    out.append(s[i:])
    new = "".join(out)
    return new if new != s else None


def rows_counted_as_people(question: str, sql: str) -> str | None:
    q = (question or "").lower()
    if not asks_people_count(question):
        return None
    select = re.split(r"(?i)\bFROM\b", sql or "", maxsplit=1)[0]
    if re.search(r"(?i)uniq\w*\(\s*subscriber_id|count\s*\(\s*DISTINCT", select) or re.search(r"(?i)\bFROM\s*\(", sql or ""):
        return None
    if not re.search(r"(?i)\bcount(?:If)?\s*\(", select):
        return None
    return ("Not accepted yet: the question asks how many PEOPLE, but count() / countIf() counts connections (rows). "
            "Count people (for a split, uniqExactIf(subscriber_id, <condition> AND position(subscriber_id, '_') = 0) per "
            "part, or GROUP BY the part) "
            "with uniqExactIf(subscriber_id, position(subscriber_id, '_') = 0) AS users (or, for given subscribers, "
            "uniq(subscriber_id)), keep every filter, test, and submit again.")


def follow_up_period(question: str, turns: list[dict] | None):
    if not turns:
        return None
    q = (question or "").lower()
    own = {key for rx, key in _PERIOD_WORDS if rx.search(q)} or _TIME_REF.search(q) or any(rx.search(q) for rx in _WEEKDAYS)
    if own:
        return None
    if not (context.refers_back(question) or is_follow_up(question) or _CONTINUES.search(q)
            or (len(q.split()) <= 6 and not catalog.entities(question))):
        return None
    prev = next((m for m in reversed(turns) if m.get("role") == "assistant" and m.get("kind") == "result"
                 and (m.get("data") or {}).get("sql")), None)
    return sql_period(prev["data"]["sql"]) if prev else None


def follow_up_period_changed(question: str, sql: str, turns: list[dict] | None) -> str | None:
    want = follow_up_period(question, turns)
    got = sql_period(sql or "")
    if not want or not got or want == got:
        return None
    from datetime import timedelta
    s, e = want
    return (f"Not accepted yet: this follow-up names no period, so it keeps the earlier answer's period, {_fmt_period(s, e)}, "
            f"but the SQL uses {_fmt_period(*got)}. Use start_time >= toUnixTimestamp('{s.isoformat()} 00:00:00', "
            f"'{settings.timezone}') AND start_time < toUnixTimestamp('{(e + timedelta(days=1)).isoformat()} 00:00:00', "
            f"'{settings.timezone}'), test, and submit again.")


def placeholder_in_sql(sql: str) -> str | None:
    found = re.findall(r"'(<[^'<>]{2,60}>|\{[^'{}]{2,60}\}|\[[A-Za-z_ ]{2,40}\])'", sql or "")
    if not found:
        return None
    return ("Not accepted yet: the SQL holds placeholder text instead of real values: " + ", ".join(found)
            + ". Use the exact values from <resolved> or from the earlier answer's rows (or look them up), test, and "
              "submit again.")


def follow_up_dropped_filters(question: str, sql: str, turns: list[dict] | None) -> str | None:
    if not turns:
        return None
    prev = None
    for m in reversed(turns):
        if m.get("role") == "user":
            if prev is not None and not wants_profile(m.get("content", "")):
                break
            if prev is not None:
                prev = None
            continue
        if m.get("kind") == "result" and (m.get("data") or {}).get("sql") and prev is None:
            prev = m
    if prev is None:
        return None
    q = (question or "").lower()
    mine = _safe(catalog.entities, question) or []
    own_kinds = {_ENTITY_COLUMN.get(e.kind) for e in mine}
    if concepts.apps_in(q) or concepts.match(q):
        own_kinds.add("app_label")
    continues = (context.refers_back(question) or is_follow_up(question) or _CONTINUES.search(q)
                 or (len(q.split()) <= 6 and not own_kinds))
    if not continues:
        return None
    s = sql or ""
    profile = wants_profile(question)
    dropped, kept_old = [], []
    for col, vals, text in _where_filters(prev["data"]["sql"]):
        if profile and col != "subscriber_id":
            continue
        present = any(f"'{v}'" in s or f", {v}'" in s or (col == "loc" and v.lower() in s.lower())
                      for v in vals) or \
            (col == "block_type" and "block_type" in s)
        if col in own_kinds:
            replaces = re.search(r"(?<![a-z])(same|now|only|just|instead|rather|sirf)(?![a-z])", q)
            if present and col != "client_location" and replaces and not _ADDS_PLACE.search(q):
                kept_old.append(text)
            continue
        if not present:
            dropped.append(text)
    if not dropped and not kept_old:
        return None
    parts = []
    if dropped:
        parts.append("this follow-up continues the previous answer, but the SQL drops its filters: "
                     + "; ".join(dropped) + ". Keep them (they define who 'they' / 'them' / 'his' are)")
    if kept_old:
        parts.append("the follow-up replaces " + "; ".join(kept_old) + " with what it names, but the SQL still keeps "
                     "the old value")
    return ("Not accepted yet: " + ". Also, ".join(parts) + ". Fix the WHERE clause, keep the earlier period unless the "
            "question changes it, state the full question in the understood field, test, and submit again. If the "
            "question really starts afresh, submit the same SQL again.")


def unasked_app_filter(question: str, sql: str, turns: list[dict] | None = None) -> str | None:
    s = sql or ""
    said = " ".join([question or ""] + [m.get("content", "") for m in (turns or []) if m.get("role") == "user"])
    said_kinds = {c["key"] for c in concepts.match(said)}
    said_apps = set(concepts.apps_in(said))
    for m in (turns or []):
        for v in str(((m.get("data") or {}).get("sql") or "")).split("'"):
            said_apps |= {n for n, labs in concepts.app_names().items() if v in labs}
    cat = concepts.catalogue()
    where = re.split(r"(?i)\bWHERE\b", s, maxsplit=1)[-1]
    if re.search(r"(?i)app_label\s+NOT\s+IN", where) and not re.search(r"(?i)app_label\s+(IN|=)", where.replace("NOT IN", "")):
        return None
    extra = []
    covered = {lab for k in said_kinds | said_apps if k in cat for lab in cat[k]["labels"]}
    covered |= {lab for n in said_apps for lab in concepts.app_names().get(n, [])}
    for key, c in cat.items():
        if key in said_kinds or key in said_apps or len(c["labels"]) < 3 or c["includes"]:
            continue
        used = [lab for lab in c["labels"] if f"'{lab}'" in where and lab not in covered]
        own = {n for n, labs in concepts.app_names().items() if set(labs) & set(used)}
        if len(used) >= 3 and not (own & said_apps):
            extra.append(key.replace("_", " "))
    if not extra:
        return None
    return ("Not accepted yet: the SQL filters on " + ", ".join(extra) + " apps, but the question does not mention "
            + ("it" if len(extra) == 1 else "them") + " (a filter copied from an example?). Answer exactly the question "
            "asked: remove that filter, keep only what the question names, update the understood question, test, and "
            "submit again.")


_EXCLUDING = re.compile(r"(?<![a-z])(leaving out|leave out|leave|apart from|except( for)?|excluding|exclude|besides|other "
                        r"than|not counting|without|but not|ignoring|ignore)\s+(.+?)(?=[,?.;:]|$|\s(whose|which|who|what|how|"
                        r"where|when|top|in|on|for|by|from|last|yesterday)\s)")


def excluded_words(question: str) -> set[str]:
    out = set()
    for m in _EXCLUDING.finditer((question or "").lower()):
        out |= {w for w in re.split(r"[\s,&/]+|\band\b|\bor\b", m.group(3)) if w}
    return out


def app_ignored(question: str, sql: str) -> str | None:
    s = sql or ""
    left_out = excluded_words(question)
    names = [n for n in concepts.apps_in(question) if n not in left_out and n not in s.lower()]
    if not names:
        return None
    if re.search(r"app_label\s*(=|IN\b|I?LIKE\b)|match\(\s*app_label|startsWith\(\s*app_label", s, re.I):
        return None
    if re.search(r"(?<![a-z])(top|most|popular|rank|which apps?|kon si apps?)(?![a-z])", (question or "").lower()) \
            and re.search(r"GROUP\s+BY[^;]*app", s, re.I):
        return None
    cat = concepts.catalogue()
    calls = concepts.call_labels(question)
    lines = []
    for n in names:
        labels = calls.get(n) or (cat[n]["labels"] if n in cat else concepts.app_names()[n])
        lines.append(f"{n}: app_label IN (" + ", ".join(f"'{x}'" for x in labels) + ")")
    return ("Not accepted yet: the question is about " + ", ".join(names) + ", but the SQL has no filter on "
            + ("it" if len(names) == 1 else "them") + ", so it answers for all apps. Add " + "; ".join(lines)
            + " to the WHERE clause, answer exactly what is asked about it (a ratio is sum(a) / sum(b)), update the "
              "understood question, test, and submit again.")


def per_user_with_unidentified(question: str, sql: str) -> str | None:
    s = sql or ""
    if not re.search(r"/\s*(uniq\w*\(\s*subscriber_id|users\b)", s, re.I):
        return None
    if re.search(r"position\(\s*subscriber_id\s*,\s*'_'\s*\)\s*=\s*0", re.split(r"(?i)\bWHERE\b", s, maxsplit=1)[-1].split(
            "GROUP BY")[0], re.I) or re.search(r"(sumIf|countIf)\([^;]*?position\(\s*subscriber_id", s, re.I):
        return None
    if not re.search(r"sum\(\s*(c2s_byte_num|s2c_byte_num|duration|\(?\s*c2s)|count\(\s*\)\s*/\s*\(?\s*(uniq|users\b)",
                     s, re.I):
        return None
    return ("Not accepted yet: the average divides ALL traffic (including the half with no identified subscriber) by "
            "identified users, so it is about twice too big. Per-user values use identified subscribers' traffic only: "
            "sumIf(c2s_byte_num + s2c_byte_num, position(subscriber_id, '_') = 0) / uniqExactIf(subscriber_id, "
            "position(subscriber_id, '_') = 0) (or add position(subscriber_id, '_') = 0 to the WHERE). Test, and "
            "submit again.")


_NAMED_PORTS = [(re.compile(r"(?<![a-z])(apple push|apns|ios push|iphone push)"), 5223, "Apple push"),
                (re.compile(r"(?<![a-z])(android push|google push|fcm|firebase cloud messaging|gcm)(?![a-z])"), 5228,
                 "Android push"),
                (re.compile(r"(?<![a-z])(dns over tls|dns-over-tls|dot dns)(?![a-z])"), 853, "DNS over TLS"),
                (re.compile(r"(?<![a-z])(imap over ssl|imaps|imap ssl)(?![a-z])"), 993, "IMAP over SSL")]
_PORT_NUMBER = re.compile(r"(?<![a-z])(source |client |server |destination )?port\s*(?:number\s*)?[:=]?\s*(\d{2,5})(?!\d)|"
                          r"(?<!\d)(\d{2,5})\s+port(?![a-z])")


def ports_in(question: str) -> list[tuple[str, int, str]]:
    q = (question or "").lower()
    out = []
    for m in _PORT_NUMBER.finditer(q):
        side, num = m.group(1), int(m.group(2) or m.group(3))
        out.append(("client_port" if side in ("source ", "client ") else "server_port", num, f"port {num}"))
    for rx, num, name in _NAMED_PORTS:
        if rx.search(q) and not any(p == num for _, p, _ in out):
            out.append(("server_port", num, name))
    return out


_LAT_WORDS = re.compile(r"(?<![a-z])(latitude|lat|north of|south of|northern|southern|northernmost|southernmost)(?![a-z])")
_LON_WORDS = re.compile(r"(?<![a-z])(longitude|lon|lng|east of|west of|eastern|western|easternmost|westernmost)(?![a-z])")
_OPEN_END = re.compile(r"(?<![a-z])(since|onwards|onward|so far|until now|till now|up to now|to date|all time|"
                       r"whole data|entire data|all data|all the data)(?![a-z])")


def field_checks(question: str, sql: str, done: set) -> tuple[str, str, str] | None:
    q = (question or "").lower()
    s = sql or ""
    low = s.lower()
    select = re.split(r"(?i)\bFROM\b", s, maxsplit=1)[0]
    where = re.split(r"(?i)\bGROUP\s+BY\b|\bORDER\s+BY\b", re.split(r"(?i)\bWHERE\b", s, maxsplit=1)[-1])[0]

    def first(key, step, text):
        return None if key in done else (key, step, text)

    if (re.search(r"/\s*uniq\w*\(\s*subscriber_id", select, re.I) and not _SHARE_WORDS.search(q)
            and not re.search(r"(?<![a-z])(average|avg|mean|per user|per person|per subscriber|per head|each user|"
                              r"typical|ausat|har user|fi user)(?![a-z])", q)
            and re.search(r"(?<![a-z])(total|in total|altogether|overall|in all|combined|sum)(?![a-z])", q)):
        if (r := first("per_user_unasked", "Returning the total, not a per-user value",
                       "Not accepted yet: the question asks for a TOTAL, but the SQL divides by the number of users, "
                       "which gives a per-user value. Return the total itself (for time: sum(duration) / 3.6e6 AS "
                       "hours over all rows; for data: sum(c2s_byte_num + s2c_byte_num) / 1e9 AS volume_gb), keep every "
                       "filter, test, and submit again.")):
            return r

    geo_part = re.findall(r"splitByChar\(\s*','\s*,\s*(?:any\w*\(\s*)?(?:client_|server_)?geo\s*\)?\s*\)\s*\[\s*([12])\s*\]",
                          s, re.I)
    if geo_part:
        lat_q, lon_q = bool(_LAT_WORDS.search(q)), bool(_LON_WORDS.search(q))
        if (lat_q and not lon_q and set(geo_part) == {"1"}) or (lon_q and not lat_q and set(geo_part) == {"2"}):
            if (r := first("geo_axis", "Reading latitude and longitude the right way round",
                           "Not accepted yet: coordinates are stored as 'lon,lat', so splitByChar(',', geo)[1] is the "
                           "LONGITUDE and splitByChar(',', geo)[2] is the LATITUDE. The SQL uses the wrong part for what "
                           "the question asks. Fix it, test, and submit again.")):
                return r

    if (re.search(r"(?<![a-z])ipv[46](?![a-z0-9])|(?<![a-z])ip ?v ?[46] ", q) and "server" not in q
            and not re.search(r"client_ip\s*(=|in\s*\()", low)
            and not any(e.kind == "ip" for e in catalog.entities(question))):
        if not re.search(r"client_ip\s*,\s*':'|client_ip\s+(not\s+)?i?like\s+'%:%'|isipv[46]string\(\s*client_ip"
                         r"|client_ip\s*,\s*'\.'", low):
            if (r := first("ip_version", "Testing the subscriber's IP version",
                           "Not accepted yet: IPv6 means the SUBSCRIBER's address client_ip is IPv6: position(client_ip, "
                           "':') > 0 (IPv4: position(client_ip, ':') = 0). server_ip is the far end and does not say "
                           "how the subscriber connected. Use that condition, test, and submit again.")):
                return r

    if re.search(r"(?<![a-z])(same|shared?|one|common)\s+(phone|handset|device|mobile|imei|set|mobile set)(?![a-z])", q) \
            and "imei" not in low:
        subs = [e.name for e in catalog.entities(question) if e.kind == "subscriber"]
        who = (f"subscriber_id IN ({', '.join(repr(f) for f in context.phone_forms(subs[0]))})" if subs and subs[0].isdigit()
               else f"subscriber_id = '{subs[0]}'" if subs else "<the person>")
        if (r := first("same_handset", "Matching the handset (IMEI)",
                       "Not accepted yet: 'the same phone' is the same handset, i.e. the same imei. Find the person's "
                       f"IMEIs and then everyone else on them: ... WHERE imei IN (SELECT DISTINCT imei FROM "
                       f"{settings.full_table} WHERE <same period> AND {who} AND imei != '') AND NOT ({who}) GROUP BY "
                       "subscriber_id. Test, and submit again.")):
            return r

    if (re.search(r"start_time\s*>=?", where, re.I) and not re.search(r"start_time\s*<|start_time\s+BETWEEN", where, re.I)
            and not _OPEN_END.search(q)):
        if (r := first("open_period", "Closing the period",
                       "Not accepted yet: the WHERE clause has a start for the period (start_time >= ...) but no end, so "
                       "it runs to the end of the data. Add start_time < toUnixTimestamp('<day after the last day> "
                       "00:00:00', 'Asia/Karachi') for the period the question names. Test, and submit again.")):
            return r

    if _SHARE_WORDS.search(q) and re.search(r"(?<![a-z])(connections?|times|requests?|sessions?|flows?)(?![a-z])", q) \
            and not re.search(r"(?<![a-z])(data|volume|traffic|bytes|gb|mb|usage|bandwidth)(?![a-z])", q) \
            and re.search(r"byte_num|duration", select) and not re.search(r"(?i)count(If)?\s*\(", select):
        if (r := first("share_measure", "Taking the share of connections",
                       "Not accepted yet: the question asks for a share of CONNECTIONS, but the SQL divides data volume "
                       "or time. Use 100 * countIf(<the part>) / count() AS share_pct. Test, and submit again.")):
            return r

    if re.search(r"(?<![a-z])(upstream|upload(ed|s)?|uplink)(?![a-z])", q) and _SHARE_WORDS.search(q) \
            and re.search(r"(?<![a-z])(their|its|own)(?![a-z])", q) and re.search(r"(?i)\bOVER\s*\(", select):
        if (r := first("own_share", "Dividing by each group's own traffic",
                       "Not accepted yet: the question asks what share of EACH group's own traffic is upload, but the "
                       "SQL divides by the total of all groups (OVER ()). Use sum(c2s_byte_num) / sum(c2s_byte_num + "
                       "s2c_byte_num) per group, order by it, test, and submit again.")):
            return r

    for col, num, name in ports_in(question):
        if not re.search(rf"(?<!\d){num}(?!\d)", s):
            if (r := first(f"port_{num}", "Using the port the question names",
                           f"Not accepted yet: the question names {name}, but the SQL does not filter on it. Add "
                           f"{col} = {num} to the WHERE clause. The port defines the traffic by itself: do not also "
                           "limit it to app labels unless the question names an app. Keep the other filters (place, "
                           "period). Test, and submit again.")):
                return r

    if re.search(r"only (the )?province|province[- ]only|province is known|province level", q) and \
            re.search(r"(client_location|\])\s+NOT\s+IN\s*\([^)]*Punjab Pakistan", s, re.I):
        if (r := first("province_only", "Keeping the province-only records",
                       "Not accepted yet: records where only the province is known ARE the values 'Punjab Pakistan', "
                       "'Sindh Pakistan', 'Khyber Pakhtunkhwa Pakistan' (and 'Balochistan Pakistan' if present). Keep "
                       f"them with {concepts.LOC_CITY} IN (...) instead of leaving them out. Test, and submit again.")):
            return r

    if re.search(r"(?<![a-z])(come|came|coming|comes|connect(ed|ing)?|connections?|users?|subscribers?|people) from(?![a-z])",
                 q) and "server" not in q and "server_location" in low and not re.search(r"client_location|(?<![\w.])loc(?![\w])", low):
        if (r := first("from_place", "Using where the subscribers are",
                       "Not accepted yet: where connections come FROM is the subscriber's place, the last part of "
                       f"loc, {concepts.LOC_CITY} (foreign places: loc != '' AND NOT endsWith({concepts.LOC_CITY}, "
                       "'Pakistan')). server_location is where the servers are. Use loc, test, and submit again.")):
            return r

    if (re.search(r"(?<![a-z])(foreign|abroad|outside (of )?pakistan|other countries|overseas|international|"
                  r"not in pakistan)(?![a-z])", q) and "server" not in q and re.search(r"client_location|(?<![\w.])loc(?![\w])", low)
            and not re.search(r"not\s*\(?\s*endswith\(\s*(client_location|splitbystring\(\s*', '\s*,\s*loc\s*\)\[-1\])"
                              r"\s*,\s*'\s*pakistan'|(client_location|\])\s+not\s+i?like\s+'%pakistan'"
                              r"|not\s+match\(\s*(client_location|splitbystring)", low)):
        if (r := first("foreign_place", "Keeping only places outside Pakistan",
                       "Not accepted yet: the question is about places OUTSIDE Pakistan, but the SQL keeps Pakistani "
                       f"cities. Add loc != '' AND NOT endsWith({concepts.LOC_CITY}, 'Pakistan') to the WHERE "
                       "clause (this leaves the foreign values such as 'Kabul Afghanistan', 'United States'). Test, and "
                       "submit again.")):
            return r

    if re.search(r"(?<![a-z])account (codes?|ids?|numbers?)(?![a-z])", q) and "match(subscriber_id" not in low.replace(" ", ""):
        if (r := first("account_codes", "Telling account codes from phone numbers",
                       "Not accepted yet: phone numbers are stored as 92 + 10 digits or 03 + 9 digits; every other "
                       "identified subscriber_id is an account code. Use position(subscriber_id, '_') = 0 AND NOT "
                       "match(subscriber_id, '^(92[0-9]{10}|03[0-9]{9})$') and count people with uniqExact(subscriber_id). "
                       "Test, and submit again.")):
            return r

    if re.search(r"(?<![a-z])categor(y|ies)(?![a-z])", q) and "app_category" not in low:
        cats = [e for e in catalog.entities(question) if e.kind == "category"]
        if cats:
            if (r := first("category", "Using the app category",
                           f"Not accepted yet: the question names the category {cats[0].name}; filter on the stored "
                           f"category itself: {cats[0].sql} (every app in it, none left out). Test, and submit again.")):
                return r

    if (r := _per_person_threshold(q, s, where)) and (r := first("per_person_threshold", "Applying the limit to each "
                                                                  "person's total", r)):
        return r
    if (r := _negation_lets_blanks_in(s, where)) and (r := first("negation_blanks", "Leaving out records with no "
                                                                 "value", r)):
        return r
    if (r := _cell_without_area(s)) and (r := first("cell_identity", "Identifying cells by area and cell ID", r)):
        return r
    if (r := _every_day_condition(q, s)) and (r := first("every_day", "Counting people active on every day", r)):
        return r
    if (r := _part_without_share(q, s)) and (r := first("part_share", "Showing the part as a share of the whole", r)):
        return r
    if (r := _hour_window_end(q, s)) and (r := first("hour_window", "Ending the hour window at the right hour", r)):
        return r
    if (r := _server_words_on_client_columns(q, s)) and (r := first("server_side", "Using the server's columns for "
                                                                    "the servers", r)):
        return r
    if (r := _connection_average_per_user(q, s)) and (r := first("per_connection_avg", "Averaging per connection", r)):
        return r
    if (r := _divided_by_users_unasked(q, s)) and (r := first("per_user_unasked2", "Returning totals, not per-user "
                                                              "values", r)):
        return r
    if (r := _distinct_people_with_unidentified(s)) and (r := first("distinct_people", "Counting identified people "
                                                                    "only", r)):
        return r
    if (r := _peak_not_ranked(q, s)) and (r := first("peak_ranked", "Putting the peak first", r)):
        return r
    if (r := people_share_not_people(q, s)) and (r := first("people_share", "Counting the share of people", r)):
        return r
    if (r := packets_as_connections(q, s)) and (r := first("packets_conn", "Counting connections, not packets", r)):
        return r
    return None


_PER_CONNECTION = re.compile(r"(?<![a-z])(average|avg|mean|typical)\s+(\w+\s+)?(connection|session|flow|call)\s+"
                             r"(duration|length|time)|(duration|length) (of|per) (a |each |one )?(connection|session|"
                             r"flow|call)|(connections?|sessions?|calls?) (last|lasts?) on average")
_DIV_USERS = re.compile(r"(?is)/\s*\(?\s*(uniq\w*|count\s*\(\s*distinct)\s*\(?\s*subscriber_id|/\s*\(?\s*uniqExactIf\(")


def _connection_average_per_user(q: str, sql: str) -> str | None:
    if not _PER_CONNECTION.search(q) or not _DIV_USERS.search(sql or ""):
        return None
    return ("Not accepted yet: the question asks for the average length of a CONNECTION, so average over connections: "
            "avg(duration) / 1000 AS avg_seconds (duration is in milliseconds) over every record that matches. Dividing "
            "the total time by the number of users gives time per person instead. Test, and submit again.")


def _divided_by_users_unasked(q: str, sql: str) -> str | None:
    """Daily call minutes, data per city...: the SQL divides by the number of users although the question asks for no
    average or per-person value. Bench: 'Daily WhatsApp call minutes' came back as minutes per user."""
    select = re.split(r"(?i)\bFROM\b", sql or "", maxsplit=1)[0]
    if not _DIV_USERS.search(select) or _AVERAGE.search(q) or _SHARE_WORDS.search(q) or _PER_CONNECTION.search(q):
        return None
    if re.search(r"(?<![a-z])(each|every|har) (user|person|subscriber)|(per|a|an) (user|person|subscriber|head)"
                 r"|(user|person|subscriber) (on average|typically)", q):
        return None
    return ("Not accepted yet: the question asks for a total (all the time, data or connections together), but the "
            "SQL divides by the number of users, which gives a per-person value nobody asked for. Return the total "
            "itself (time: sum(duration) / 6e4 AS minutes or / 3.6e6 AS hours; data: sum(c2s_byte_num + s2c_byte_num)) "
            "and keep users as a separate column if useful. Test, and submit again.")


def _distinct_people_with_unidentified(sql: str) -> str | None:
    """COUNT(DISTINCT CASE WHEN <app> THEN subscriber_id END) also counts '<ip>_<port>' records, each a different
    'person'. Bench: 39,038 Netflix-only 'users' instead of 4,598."""
    s = sql or ""
    if not re.search(r"(?is)(count\s*\(\s*distinct\s+(case\s+when|if\s*\()|uniq\w*\s*\(\s*(case\s+when|if\s*\())"
                     r"[^;]*?subscriber_id", s):
        return None
    if re.search(r"(?i)position\s*\(\s*subscriber_id\s*,\s*'_'\s*\)\s*=\s*0", s):
        return None
    return ("Not accepted yet: a distinct count of subscriber_id inside CASE / if also counts unidentified records "
            "('<ip>_<port>' ids, a different one on almost every record), so the number of people is far too high. "
            "Count people with uniqExactIf(subscriber_id, position(subscriber_id, '_') = 0 AND <condition>), or for "
            "'used X but not Y' decide it per person: SELECT count() FROM (SELECT subscriber_id ... AND "
            "position(subscriber_id, '_') = 0 GROUP BY subscriber_id HAVING countIf(<X>) > 0 AND countIf(<Y>) = 0). "
            "Test, and submit again.")


_PEAK_Q = re.compile(r"(?<![a-z])(what|which|at what|kis|kab)\s+(\w+\s+){0,3}?(hour|time|day|weekday|date)\b"
                     r"|(peak|busiest|quietest|rush) (hour|time|day)|(hour|time|day) (with|of) the (most|least|fewest|"
                     r"highest|lowest)")
_PEAK_DIR = re.compile(r"(?<![a-z])(most|highest|peak|busiest|maximum|max|zyada|ziada|top)(?![a-z])")
_LOW_DIR = re.compile(r"(?<![a-z])(least|fewest|lowest|quietest|minimum|min|kam)(?![a-z])")


def _peak_not_ranked(q: str, sql: str) -> str | None:
    if not _PEAK_Q.search(q) or not (_PEAK_DIR.search(q) or _LOW_DIR.search(q)):
        return None
    s = sql or ""
    orders = [m for m in re.finditer(r"(?i)\bORDER\s+BY\b", s) if s[:m.start()].count("(") == s[:m.start()].count(")")]
    if not orders:
        first_key = ""
    else:
        first_key = _split_top(re.split(r"(?i)\bLIMIT\b|;", s[orders[-1].end():])[0])[0].strip().lower()
    time_key = re.match(r"(hour_of_day|hour|day|weekday|date|day_of_week|time|h|d)\b(\s+asc)?$", first_key) or \
        re.match(r"to(hour|date|startofhour|dayofweek)\(", first_key)
    if first_key and not time_key:
        return None
    way = "ASC" if _LOW_DIR.search(q) and not _PEAK_DIR.search(q) else "DESC"
    return (f"Not accepted yet: the question asks WHICH hour or day has the {'least' if way == 'ASC' else 'most'}, so "
            f"the answer must start with it: ORDER BY the measure {way} (then the time column), not by time. Keep "
            "every row so the others can be compared. Test, and submit again.")


# "People who used TikTok on every day of last week" is a condition on each person (active on all N days), not a
# list of daily counts. Bench 2026-11-25: 7 daily rows instead of one number.
_EVERY_DAY = re.compile(r"(?<![a-z])(every (single )?day|each and every day|all (\d+|two|three|four|five|six|seven|"
                        r"thirty) days|har roz|rozana|daily without (a )?(break|gap|miss))(?![a-z])")
_HOW_MANY = re.compile(r"(?<![a-z])(how many|number of|count|kitne|kitnay|which (users|people|subscribers)|who)(?![a-z])")


def _every_day_condition(q: str, sql: str) -> str | None:
    if not (_EVERY_DAY.search(q) and _HOW_MANY.search(q) and _THR_PEOPLE.search(q)):
        return None
    if re.search(r"(?is)HAVING[^;]*uniq\w*\(\s*(toDate|toStartOfDay|toYYYYMMDD|day)", sql) or \
            re.search(r"(?is)HAVING[^;]*(days|active_days)\s*(=|>=)", sql):
        return None
    return ("Not accepted yet: 'on every day' is a condition on each person: they must appear on ALL days of the "
            "period. Decide it per subscriber and count them: SELECT count() AS users FROM (SELECT subscriber_id FROM "
            "... WHERE <period and filters> AND position(subscriber_id, '_') = 0 GROUP BY subscriber_id HAVING "
            "uniqExact(toDate(toDateTime(start_time, 'Asia/Karachi'))) = <number of days in the period>). Do not "
            "return one row per day. Test, and submit again.")


# "How much of Karachi's traffic happens at night" asks for a part of a whole. Bench: 45.92 GB was returned instead of
# 3.8% (the GB alone does not answer "how much of").
_PART_OF = re.compile(r"(?<![a-z])(how much of|what part of|which part of|what portion of|how big a part of|"
                      r"kitna hissa|kitna hisa)(?![a-z])")


def _part_without_share(q: str, sql: str) -> str | None:
    if not _PART_OF.search(q):
        return None
    select = re.split(r"(?i)\bFROM\b", sql or "", maxsplit=1)[0]
    # A share divides by a whole (a sum / count of all rows, or a window); "/ 1e9" only changes the unit.
    if re.search(r"(?i)/\s*\(?\s*(sum|count|uniq\w*)\s*\(|\bOVER\s*\(", select):
        return None
    return ("Not accepted yet: 'how much of X' asks what part of the whole X is. Keep the WHOLE in WHERE (the period, "
            "the place, the app) and put the part's condition inside sumIf / countIf, then return both the part and "
            "its share: SELECT round(sumIf(c2s_byte_num + s2c_byte_num, <part condition>) / 1e9, 2) AS part_gb, "
            "round(100 * sumIf(c2s_byte_num + s2c_byte_num, <part condition>) / sum(c2s_byte_num + s2c_byte_num), 2) "
            "AS share_pct FROM ... (use countIf / count() for connections). Test, and submit again.")


# "Midnight to 5am", "12-5am", "till 6 pm": the window ends BEFORE that hour. toHour(...) BETWEEN 0 AND 5 also takes
# 05:00-05:59. Bench: the Zong night ranking used BETWEEN 0 AND 5.
_HOUR_END = re.compile(r"(?:to|till|until|untill|upto|up to|-|–|se)\s*(\d{1,2})(?::00)?\s*(am|pm|a\.m\.|p\.m\.|baje)?"
                       r"(?![\d:])")


def _clock_ends(q: str) -> set[int]:
    """Hours where a clock-time window ends ('to 23 o'clock', 'and 16:00', 'till 5 am'): that hour is not inside."""
    q = (q or "").lower()
    ends = set()
    for m in _HOUR_END.finditer(q):
        h = int(m.group(1))
        unit = (m.group(2) or "").replace(".", "")
        clock = re.match(r"\s*(:00|o'?\s?clock|baje|hrs|h\b)", q[m.end(1):])
        if not unit and not clock and not re.search(r"(?<![a-z])(am|pm|midnight|night|morning|evening|raat|subah)(?![a-z])", q):
            continue
        if h > 24 or (h == 0 and not unit):
            continue
        if unit.startswith("p") and h < 12:
            h += 12
        if unit.startswith("a") and h == 12:
            h = 0
        if h:
            ends.add(h)
    for m in re.finditer(r"\band\s+(\d{1,2})(?::00|\s*o'?\s?clock)", q):  # 'between 12:00 and 16:00'
        if 0 < int(m.group(1)) <= 24:
            ends.add(int(m.group(1)))
    return ends


def fix_hour_window_end(question: str, sql: str) -> str | None:
    """'From 20 to 23 o'clock', 'between 12:00 and 16:00': the window ends at the start of the last hour, so
    toHour(...) BETWEEN 20 AND 23 becomes >= 20 AND < 23 (2026-12-02: 15 % more connections from 23:00-23:59)."""
    s = sql or ""
    if "toHour(" not in s:
        return None
    new = s
    for h in _clock_ends(question):
        new = re.sub(rf"(?is)(toHour\((?:[^()]|\([^()]*\))*\))\s+BETWEEN\s+(\d+)\s+AND\s+{h}(?!\d)",
                     lambda m: f"{m.group(1)} >= {m.group(2)} AND {m.group(1)} < {h}", new)
        new = re.sub(rf"(?is)(toHour\((?:[^()]|\([^()]*\))*\))\s*<=\s*{h}(?!\d)", lambda m: f"{m.group(1)} < {h}", new)
    return new if new != s else None


def _hour_window_end(q: str, sql: str) -> str | None:
    if not re.search(r"(?i)toHour\(", sql or ""):
        return None
    ends = set()
    for m in _HOUR_END.finditer(q):
        h = int(m.group(1))
        unit = (m.group(2) or "").replace(".", "")
        if not unit and not re.search(r"(?<![a-z])(am|pm|midnight|night|morning|evening|raat|subah)(?![a-z])", q):
            continue
        if h > 24 or (h == 0 and not unit):
            continue
        if unit.startswith("p") and h < 12:
            h += 12
        if unit.startswith("a") and h == 12:
            h = 0
        ends.add(h)
    for h in ends:
        if h == 0:
            continue
        if re.search(rf"(?is)toHour\([^;]*?\)\s*(BETWEEN\s+\d+\s+AND\s+{h}|<=\s*{h})(?!\d)", sql):
            return (f"Not accepted yet: the question's window ends at {h:02d}:00, so that hour itself is not part of it. "
                    f"toHour(...) BETWEEN ... AND {h} (or <= {h}) also takes {h:02d}:00-{h:02d}:59. Use toHour(...) < "
                    f"{h} (with >= for the start). Test, and submit again.")
    return None


# "Cloudflare's servers from Karachi": the company is the SERVER owner (server_asn) and the city is where the
# subscriber is (client_location). Bench: client_asn = 'Cloudflare, Inc.' AND server_location = 'Karachi Pakistan'.
def _server_words_on_client_columns(q: str, sql: str) -> str | None:
    if "server" not in q:
        return None
    s = sql or ""
    for m in re.finditer(r"(?i)client_asn\s*(?:=|IN\s*\()\s*'([^']+)'", s):
        words = [w for w in re.findall(r"[a-z]{4,}", m.group(1).lower()) if w not in ("limited", "private", "company")]
        for w in words[:2]:
            if re.search(rf"(?<![a-z]){w}('s)?\s+(\w+\s+)?servers?|servers?\s+(of|by|owned by|from|at)\s+{w}", q):
                return (f"Not accepted yet: '{w}' is named as the owner of the SERVERS, which is server_asn (the "
                        f"organisation that owns the server IP). client_asn is the subscriber's own ISP. Filter "
                        f"server_asn ILIKE '%{w}%' (or the exact stored name from find_values on server_asn) instead. "
                        "Test, and submit again.")
    # "server ports in Islamabad": ports used by the people in Islamabad (2026-12-03: filtered on server_location).
    qp = re.sub(r"server[\s_-]+(ports?|ips?|names?|address\w*)", r"\1", q)
    for city in concepts.cities_in(q):
        c = city.lower()
        if re.search(rf"servers?\s+(\w+\s+){{0,2}}(in|at)\s+{re.escape(c)}|hosted\s+in\s+{re.escape(c)}", qp):
            continue
        if re.search(rf"(?i)server_location\s*(=|IN\s*\(|LIKE|ILIKE)[^)]*{re.escape(city)}", s) and \
                not re.search(r"(?i)client_location|(?<![\w.])loc(?![\w])", s):
            return (f"Not accepted yet: {city} is where the SUBSCRIBERS are, which is "
                    f"{concepts.city_filter(city + ' Pakistan')}. server_location is where the servers are. Test, and "
                    "submit again.")
    return None


# A limit on a person's total ("users who crossed 500 MB", "people with more than 2 hours of YouTube") written as a
# WHERE condition on single records. Found by the accuracy bench (2026-11-25): 240 instead of 243.
_THR_WORDS = re.compile(r"(?<![a-z])(crossed|cross|exceeded|exceed|more than|over|above|at least|beyond|less than|"
                              r"under|below|at most|fewer than|se zyada|se ziada|se kam)(?![a-z])|[<>]=?")
_THR_AMOUNT = re.compile(r"\d[\d,.]*\s*(kb|mb|gb|tb|bytes?|hours?|hrs?|minutes?|mins?|seconds?|secs?|connections?|"
                     r"times|visits|hits|sessions)(?![a-z])")
_THR_PEOPLE = re.compile(r"(?<![a-z])(users?|people|persons?|subscribers?|numbers|customers|log|who|kis ne|kaun)(?![a-z])")
_THR_PER_RECORD = re.compile(r"(?<![a-z])(a|one|single|any|each|every|per) (connection|session|flow|record|download|call)"
                         r"|(connection|session|flow|record|call)s? (longer|bigger|larger|shorter|over|above|of more)")
_THR_ROW_MEASURE = re.compile(r"(?<![\w.])(c2s_byte_num|s2c_byte_num|duration|c2s_pkt_num|s2c_pkt_num)(?![\w])[^,;]*?(>|<)",
                          re.I)


def _per_person_threshold(q: str, sql: str, where: str) -> str | None:
    if not (_THR_WORDS.search(q) and _THR_AMOUNT.search(q) and _THR_PEOPLE.search(q)) or _THR_PER_RECORD.search(q):
        return None
    # In WHERE, or hidden in an aggregate's condition (uniqExactIf(subscriber_id, ... AND bytes > 500e6)): both test
    # single connections. A HAVING on the per-person total is the right form.
    if re.search(r"(?i)\bHAVING\b", sql) or not (_THR_ROW_MEASURE.search(where) or re.search(
            r"(?is)\b(uniq\w*If|count\w*If|countIf)\s*\([^;]*?(c2s_byte_num|s2c_byte_num|duration)[^;]*?[<>]", sql)):
        return None
    return ("Not accepted yet: the limit in the question is on each PERSON'S TOTAL for the period, but the SQL puts it "
            "in WHERE, so it is tested on single connections (a person with 600 MB in many small connections is "
            "missed). Total per subscriber first, then apply the limit: SELECT count() AS users FROM (SELECT "
            "subscriber_id FROM ... WHERE <period and filters> AND position(subscriber_id, '_') = 0 GROUP BY "
            "subscriber_id HAVING sum(c2s_byte_num + s2c_byte_num) > 500e6) (sum(duration) for time, count() for "
            "connections; for a list, select subscriber_id and the total from that query). Test, and submit again.")


# A negative pattern ("outside Pakistan", "not a .com site") lets empty values through: client_location NOT LIKE
# '%Pakistan' also counts records with no location (1,748 instead of 1,515 on the bench).
_TEXT_COLUMNS = r"(client_location|server_location|requested_server|server_asn|client_asn|loc|app_label|app_category)"
_NEG_PATTERN = re.compile(
    rf"(?<![\w.]){_TEXT_COLUMNS}\s+NOT\s+I?LIKE\b"
    rf"|\bNOT\s*\(?\s*(?:endsWith|startsWith|match|like|ilike|positionCaseInsensitive|position)\s*\(\s*{_TEXT_COLUMNS}\b"
    rf"|\b(?:position|positionCaseInsensitive)\s*\(\s*{_TEXT_COLUMNS}\s*,[^)]*\)\s*=\s*0", re.I)


def _negation_lets_blanks_in(sql: str, where: str) -> str | None:
    cols = set()
    for m in _NEG_PATTERN.finditer(where):
        cols.add(next(g for g in m.groups() if g).lower())
    missing = [c for c in sorted(cols)
               if not re.search(rf"(?<![\w.]){c}\s*(!=|<>)\s*''|notEmpty\(\s*{c}\s*\)|length\(\s*{c}\s*\)\s*>\s*0"
                                rf"|(?<![\w.]){c}\s*(=|IN|LIKE|ILIKE)\s*\(?\s*'[^']", where, re.I)]
    if not missing:
        return None
    col = missing[0]
    return (f"Not accepted yet: a negative pattern on {col} (NOT LIKE / NOT endsWith / position(...) = 0) is also true "
            f"for records where {col} is empty, so unknown values are counted as matches (for example 'outside "
            f"Pakistan' would include every record with no location). Add AND {col} != '' next to it. Test, and "
            "submit again.")


def _cell_without_area(sql: str) -> str | None:
    m = re.search(r"(?is)\bGROUP\s+BY\b(.*?)(?=\bHAVING\b|\bORDER\s+BY\b|\bLIMIT\b|$)", sql or "")
    if not m or not re.search(r"(?<![\w.])cid(?![\w])", m.group(1)) or re.search(r"(?<![\w.])lac(?![\w])", m.group(1)):
        return None
    return ("Not accepted yet: a cell ID (cid) is not unique on its own: the same cid exists in different location "
            "areas, so grouping by cid alone adds different cells together. A cell is (lac, cid): GROUP BY lac, cid and "
            "show both columns. Test, and submit again.")


# Words that ask for several ranked rows, whatever measure follows ("the 10 biggest apps by number of users").
_RANKED = re.compile(r"(?<![a-z])(biggest|largest|highest|lowest|heaviest|leading|popular|busiest|quietest|"
                     r"top\s+\d+|the\s+\d+\s+\w+|\d+\s+(apps?|cities|isps?|websites?|sites?|areas?|users?|people|"
                     r"categories|servers?|days?|hours?))(?![a-z])")


def total_as_list(question: str, result, turns: list[dict] | None = None) -> str | None:
    q = (question or "").lower()
    if result is None or len(result.rows) < 2 or not _TOTAL_WORDS.search(q) or _BREAKDOWN_WORDS.search(q):
        return None
    if _RANKED.search(q):
        return None
    if wants_subscriber_list(question):
        return None
    refs = context.references(question, turns) if turns else []
    if refs and len(refs[0]["values"]) > 1:
        return None
    if _AVERAGE.search(q):
        return ("Not accepted yet: the question asks for one average, but the result is a list of "
                f"{len(result.rows)} rows. Return one row: {average_formula(question)} (keep every filter). Test, and "
                "submit again.")
    return ("Not accepted yet: the question asks for one total, but the result is a list of "
            f"{len(result.rows)} rows. Return one row with the total (keep every filter). To count people who meet a "
            "condition (used both apps, more than N connections), keep the per-subscriber query as a subquery and "
            "count its rows: SELECT count() AS users FROM (SELECT subscriber_id FROM ... GROUP BY subscriber_id "
            "HAVING ...). Test, and submit again.")


_AVERAGE = re.compile(r"(?<![a-z])(average|avg|the mean|mean value|mean of|ausat|per user|per person|per subscriber|"
                      r"per head|each user|do people spend|does a user spend|do users spend|people spend|users spend|"
                      r"typical user|a user spends?)(?![a-z])")


def average_formula(question: str) -> str:
    q = (question or "").lower()
    users = "uniqExactIf(subscriber_id, position(subscriber_id, '_') = 0)"
    if re.search(r"(?<![a-z])(time|duration|watch|hours|minutes|kitni der|spend|spent)(?![a-z])", q):
        what, unit = "sumIf(duration, position(subscriber_id, '_') = 0)", (" / 6e4 AS minutes_per_user" if "minute" in q
                                                                           else " / 3.6e6 AS hours_per_user")
    elif re.search(r"(?<![a-z])(upload|uploads|uplink)(?![a-z])", q):
        what, unit = "sumIf(c2s_byte_num, position(subscriber_id, '_') = 0)", " / 1e6 AS upload_mb_per_user"
    elif re.search(r"(?<![a-z])(download|downloads|downlink)(?![a-z])", q):
        what, unit = "sumIf(s2c_byte_num, position(subscriber_id, '_') = 0)", " / 1e6 AS download_mb_per_user"
    elif re.search(r"(?<![a-z])(connections?|sessions?|times|visits?)(?![a-z])", q):
        what, unit = "countIf(position(subscriber_id, '_') = 0)", " AS connections_per_user"
    else:
        what, unit = "sumIf(c2s_byte_num + s2c_byte_num, position(subscriber_id, '_') = 0)", " / 1e6 AS mb_per_user"
    per_day = " / <days in the period>" if re.search(r"per day|daily|a day|roz", q) else ""
    return f"round({what} / {users}{per_day}{unit.split(' AS ')[0]}, 2) AS {unit.split(' AS ')[1]}"


def average_missing(question: str, sql: str) -> str | None:
    q = (question or "").lower()
    select = re.split(r"(?i)\bFROM\b", sql or "", maxsplit=1)[0]
    items = _split_top(re.sub(r"(?is)^\s*SELECT\s+(DISTINCT\s+)?", "", select))
    for item in items:
        m = re.search(r"(?is)^(.*)\s+AS\s+(\w*per_(?:user|person|subscriber|head)\w*)\s*$", item.strip())
        if m and not re.search(r"(?i)/\s*(uniq|users|count|\(?\s*SELECT)|/\s*\w+_users\b|\bavg\s*\(", m.group(1)):
            return (f"Not accepted yet: the column {m.group(2)} is named per user, but it is a total: nothing is divided "
                    f"by the number of users. Return {average_formula(question)} (identified subscribers' total divided "
                    "by identified users; keep every filter). Test, and submit again.")
    if not _AVERAGE.search(q) or wants_subscriber_list(question):
        return None
    if re.search(r"(?i)\bavg\s*\(|/\s*(uniq|users|count|\(?\s*SELECT)|/\s*\w+_users\b", select):
        return None
    return ("Not accepted yet: the question asks for an average per user, but the SQL only returns totals, so nothing "
            f"is divided. Return {average_formula(question)} (identified subscribers' traffic divided by identified "
            "users; keep every filter). Test, and submit again.")


_SHARE_WORDS = re.compile(r"(?<![a-z])(share|percent|percentage|proportion|fraction|portion|hissa|hisa|contribution)(?![a-z])|%")


def share_of_itself(question: str, sql: str, result) -> str | None:
    if result is None or not result.rows or not _SHARE_WORDS.search((question or "").lower()):
        return None
    nums = [v for r in result.rows for v in r if isinstance(v, (int, float))]
    if len(result.rows) == 1 and any(abs(v - 100) < 1e-9 for v in nums):
        return ("Not accepted yet: the share is 100% because the WHERE clause keeps only the thing being measured, so "
                "it is divided by itself. Keep the WHERE to the whole (period, place) and put the part in the numerator: "
                "100 * sumIf(c2s_byte_num + s2c_byte_num, <the part's filter>) / sum(c2s_byte_num + s2c_byte_num) AS "
                "share_pct (or countIf(...) / count() for connections). Test, and submit again.")
    return None


_PER_PERSON = re.compile(r"(?<![a-z])(per user|per person|per subscriber|each user|per head|average user|avg user|"
                         r"per customer|fi user|har user|do people spend|does a user spend|do users spend|people spend|"
                         r"time spent per|average|avg)(?![a-z])")


def _call_args(text: str, names: tuple[str, ...]) -> list[str]:
    """The argument text of every call to one of `names` (balanced brackets), e.g. sumIf(a, b) -> 'a, b'."""
    out = []
    for m in re.finditer(rf"(?i)\b({'|'.join(names)})\s*\(", text):
        depth, i = 1, m.end()
        while i < len(text) and depth:
            depth += {"(": 1, ")": -1}.get(text[i], 0)
            i += 1
        out.append(text[m.end():i - 1])
    return out


_IDENTIFIED = re.compile(r"position\(\s*subscriber_id\s*,\s*'_'\s*\)\s*=\s*0", re.I)


def identified_filter_on_traffic(question: str, sql: str) -> str | None:
    s = sql or ""
    where = re.split(r"(?i)\bGROUP\s+BY\b|\bORDER\s+BY\b", re.split(r"(?i)\bWHERE\b", s, maxsplit=1)[-1])[0]
    select = re.split(r"(?i)\bFROM\b", s, maxsplit=1)[0]
    # The same filter hidden in a traffic aggregate: sumIf(bytes, position(subscriber_id, '_') = 0). Bench cycle 1:
    # "compare tiktok and youtube data usage in karachi" came out at about half (562 GB instead of 1,184 GB).
    hidden = any(_IDENTIFIED.search(a) for a in _call_args(select, ("sumIf", "countIf", "avgIf")))
    if not (_IDENTIFIED.search(where) or hidden):
        return None
    q = (question or "").lower()
    per_person = _PER_PERSON.search(q) and not (
        re.search(r"(?<![a-z])(total|in total|altogether|overall|in all|combined)(?![a-z])", q)
        and not re.search(r"(?<![a-z])(average|avg|per user|per person|per subscriber|each user|per head)(?![a-z])", q))
    if (_GROUPS_BY_SUB.search(s) or re.search(r"subscriber_id\s*(IN\s*\(|=\s*')", s, re.I)
            or wants_subscriber_list(question) or wants_profile(question) or per_person):
        return None
    if not re.search(r"byte_num|count\(|countIf\(|duration", select, re.I):
        return None
    if hidden and not _IDENTIFIED.search(where):
        return ("Not accepted yet: the traffic is summed with sumIf / countIf(..., position(subscriber_id, '_') = 0), "
                "which drops about half of all traffic (records with no identified subscriber). Volume and connections "
                "of apps, places, ISPs, sites or times count every record: use sum(c2s_byte_num + s2c_byte_num) and "
                "count(). Only the users measure leaves unidentified records out. Test, and submit again.")
    return ("Not accepted yet: the WHERE clause has position(subscriber_id, '_') = 0, which drops about half of all traffic "
            "(records with no identified subscriber). Volume and connections of apps, places, ISPs, sites or times include "
            "every record; only the users measure leaves unidentified records out, and uniqIf already does that. Remove "
            "that condition from the WHERE clause, test, and submit again.")


def uses_empty_column(sql: str) -> str | None:
    empty = (dictionary.base().get("empty_columns") or {}).get("list", [])
    s = re.sub(r"'(?:[^'\\]|\\.)*'", "''", sql or "")
    aliases = {a.lower() for a in re.findall(r"(?i)\bAS\s+([A-Za-z_][A-Za-z0-9_]*)", s)}
    used = [c for c in empty if c.lower() not in aliases
            and re.search(rf"(?<![A-Za-z0-9_]){re.escape(c)}(?![A-Za-z0-9_])", s)]
    if not used:
        return None
    return (f"Not accepted: {', '.join(used)} {'is' if len(used) == 1 else 'are'} empty in every record of this table, so "
            "an answer that uses it is false (it can only give zero or nothing). If the question needs it, submit "
            "cannot_answer and say plainly that the data has no such information, and what can be answered instead. "
            "Otherwise remove it from the SQL, test, and submit again.")


_MEASURE_WORDS = re.compile(r"(?<![a-z])(users?|people|ppl|log|subscribers?|data|traffic|usage|volume|connections?|"
                            r"sessions?|duration|kitne|kitna|kitni)(?![a-z])")
_APP_WORDS = re.compile(r"(?<![a-z])(apps?|applications?|platforms?|services?|sites?|websites?|category|categories|"
                        r"labels?|which|kon|kaun|konsi|kaunsi|breakdown|split|each)(?![a-z])")


_APP_RANK = re.compile(r"(?<![a-z])(which|top|most|popular|rank|ranking|best|leading|highest|biggest|zyada|ziada|"
                       r"kon|kaun|konsi|kaunsi)(?![a-z])")


def unasked_app_breakdown(question: str, result) -> str | None:
    q = question.lower()
    if result is None or len(result.rows) < 2 or not _MEASURE_WORDS.search(q):
        return None
    if _APP_WORDS.search(q) or _APP_RANK.search(q) or concepts.apps_in(q):
        return None
    if not any(c["name"].lower() in ("app", "app_label", "application") for c in result.columns):
        return None
    return ("Not accepted yet: the question does not ask about apps, but the result is split by app. Answer at the "
            "level the question asks: one total for the place and period (or one row per day, hour or city when the "
            "question asks for that), with users, connections and volume_gb. Test, and submit again.")


_UNKNOWN_CITY = {"pakistan", "punjab pakistan", "punjab", "sindh pakistan", "sindh", "khyber pakhtunkhwa pakistan",
                 "khyber pakhtunkhwa", "balochistan pakistan", "balochistan", ""}


def unknown_city_in_ranking(result) -> str | None:
    if result is None or not result.rows:
        return None
    for i, c in enumerate(result.columns):
        if c["name"].lower() not in ("city", "client_location", "location", "area"):
            continue
        found = sorted({str(r[i]) for r in result.rows if str(r[i]).strip().lower() in _UNKNOWN_CITY})
        if found:
            return (f"Not accepted yet: the rows include {', '.join(repr(v) for v in found)}, which mean the city is "
                    f"unknown, not a city. Leave them out with loc != '' AND {concepts.LOC_CITY} NOT IN ('Pakistan', "
                    "'Punjab Pakistan', 'Sindh Pakistan', 'Khyber Pakhtunkhwa Pakistan'), "
                    "test, and submit again.")
    return None


def empty_group_in_ranking(result, sql: str = "") -> str | None:
    if result is None or len(result.rows) < 2:
        return None
    if _GROUPS_BY_SUB.search(sql or "") or re.search(r"subscriber_id\s*(IN\s*\(|=\s*')", sql or "", re.I):
        return None
    for i, c in enumerate(result.columns):
        if "String" not in str(c.get("type", "String")) or c["name"].lower() in ("subscriber_id", "imei", "imsi"):
            continue
        if any(r[i] == "" for r in result.rows):
            return (f"Not accepted yet: the result has a row whose {c['name']} is empty (''): those are records with no "
                    f"value, not a {c['name']}. Leave them out with <column> != '' in the WHERE clause (for websites "
                    "requested_server != ''), test, and submit again.")
        break
    return None


def fix_brand_values(sql: str) -> str | None:
    s = sql or ""
    if "client_asn" not in s:
        return None
    brands = {c["name"].lower(): c["asn"] for c in concepts.isp_catalogue().values() if c["asn"]}
    stored = {a.lower() for asns in brands.values() for a in asns}

    def expand(m):
        body = m.group(2)
        items = re.findall(r"'((?:[^'\\]|\\.)*)'", body)
        out, changed = [], False
        for it in items:
            low = it.lower()
            if low in brands and low not in stored:
                out += brands[low]
                changed = True
            else:
                out.append(it)
        if not changed:
            return m.group(0)
        vals = ", ".join("'" + v.replace("'", "\\'") + "'" for v in dict.fromkeys(out))
        return f"{m.group(1)}IN ({vals})"

    new = re.sub(r"(client_asn\s+(?:NOT\s+)?)IN\s*\(([^()]*)\)", expand, s, flags=re.I)
    new = re.sub(r"(client_asn\s*(?:!=|=)\s*)'([^']+)'", lambda m: (
        f"client_asn {'NOT ' if '!' in m.group(1) else ''}IN (" + ", ".join(f"'{v}'" for v in brands[m.group(2).lower()]) + ")"
        if m.group(2).lower() in brands and m.group(2).lower() not in stored else m.group(0)), new, flags=re.I)
    return new if new != s else None


def fix_isp_groups(sql: str) -> str | None:
    brand = concepts.isp_brand_sql()
    return None if brand == "client_asn" else _regroup(sql, "client_asn", brand, "isp")


def _regroup(sql: str, column: str, expr: str, default_alias: str) -> str | None:
    s = sql or ""
    if len(re.findall(r"(?i)\bSELECT\b", s)) != 1 or re.search(r"(?i)\bOVER\s*\(", s):
        return None
    m = re.search(r"(?is)\bGROUP\s+BY\b(.*?)(?=\bHAVING\b|\bORDER\s+BY\b|\bLIMIT\b|\bSETTINGS\b|;|$)", s)
    parts = re.split(r"(?i)\bFROM\b", s, maxsplit=1)
    if not m or len(parts) != 2 or "subscriber_id" in m.group(1):
        return None
    head, rest = parts
    alias_m = re.search(rf"(?i)(?<![\w.]){column}\s+AS\s+(\w+)", head)
    grouped = re.search(rf"(?<![\w.]){column}(?![\w])", m.group(1)) or (
        alias_m and re.search(rf"(?<![\w.]){re.escape(alias_m.group(1))}(?![\w])", m.group(1)))
    if not grouped:
        return None
    if alias_m:
        alias = alias_m.group(1)
        if alias.lower() == column:
            return None
        head = head[:alias_m.start()] + f"{expr} AS {alias}" + head[alias_m.end():]
    else:
        bare = re.search(rf"(?i)(?<![\w.'(]){column}(?=\s*,|\s*$)", head)
        if not bare:
            return None
        alias = default_alias
        head = head[:bare.start()] + f"{expr} AS {alias}" + head[bare.end():]

    def regroup(mm):
        return re.sub(rf"(?<![\w.']){column}(?![\w'])", alias, mm.group(0))
    rest = re.sub(r"(?is)\bGROUP\s+BY\b.*?(?=\bHAVING\b|\bLIMIT\b|\bSETTINGS\b|;|$)", regroup, rest)
    return head + "FROM" + rest


def _masked(sql: str):
    """The SQL with each bracketed SELECT replaced by a marker, and a function that puts them back."""
    parts, out, i = [], [], 0
    rx = re.compile(r"\(\s*SELECT\b", re.I)
    while (m := rx.search(sql, i)):
        end = _call_end(sql, m.start())
        out.append(sql[i:m.start()] + f"(__SUBQUERY_{len(parts)}__)")
        parts.append(sql[m.start() + 1:end - 1])
        i = end
    out.append(sql[i:])

    def back(text: str) -> str:
        for k, p in enumerate(parts):
            text = text.replace(f"__SUBQUERY_{k}__", p)
        return text
    return "".join(out), back


def fix_app_groups(sql: str, question: str = "") -> str | None:
    masked, back = _masked(sql or "")
    if masked != (sql or ""):
        grouped = _fix_app_groups(masked, question)
        return back(grouped) if grouped else None
    return _fix_app_groups(sql, question)


def _fix_app_groups(sql: str, question: str = "") -> str | None:
    q = (question or "").lower()
    if re.search(r"(?<![a-z])(labels?|types?|kinds?|parts?|breakdown of|split of|components?)(?![a-z])", q):
        return None
    families = concepts.app_families()
    expr = concepts.app_family_sql()
    if expr == "app_label":
        return None
    where = re.split(r"(?i)\bGROUP\s+BY\b", re.split(r"(?i)\bWHERE\b", sql or "", maxsplit=1)[-1])[0]
    for m in re.finditer(r"(?i)\bapp_label\s+IN\s*\(([^()]*)\)", where):
        vals = set(re.findall(r"'((?:[^'\\]|\\.)*)'", m.group(1)))
        if vals and any(vals <= set(labs) for labs in families.values()):
            return None
    return _regroup(sql, "app_label", expr, "app")


_RAW_USER_COUNT = re.compile(r"\b(?:count\s*\(\s*DISTINCT\s+subscriber_id\s*\)|uniq(?:Exact|Combined|HLL12)?\s*\(\s*subscriber_id\s*\))",
                             re.I)


def fix_user_count(sql: str) -> str | None:
    orig = sql or ""
    s = re.sub(r"(?i)\b(subscriber_id)\s+NOT\s+I?LIKE\s+'%_%'", r"position(\1, '_') = 0", orig)
    s = re.sub(r"(?i)\b(subscriber_id)\s+I?LIKE\s+'%_%'", r"position(\1, '_') > 0", s)
    s = re.sub(r"\buniq(?:Combined|HLL12|Theta)?If\s*\(\s*subscriber_id\s*,", "uniqExactIf(subscriber_id,", s)
    s = re.sub(r"(?i)\bcount\s*\(\s*subscriber_id\s*\)(?!\s+AS\s+\w*(connection|hit|record|row|time|visit|session|request))",
               "uniqExact(subscriber_id)", s)
    if not _RAW_USER_COUNT.search(s):
        return s if s != orig else None
    if re.search(r"position\(\s*subscriber_id\s*,\s*'_'\s*\)\s*=\s*0|subscriber_id\s*(IN\s*\(|=\s*')", s, re.I):
        s = re.sub(r"(?i)\buniq(?:Combined|HLL12|Theta)?\s*\(\s*subscriber_id\s*\)|\bcount\s*\(\s*DISTINCT\s+subscriber_id\s*\)",
                   "uniqExact(subscriber_id)", s)
        return s if s != orig else None
    return _RAW_USER_COUNT.sub("uniqExactIf(subscriber_id, position(subscriber_id, '_') = 0)", s)


def fix_limit_one(sql: str, question: str = "") -> str | None:
    s = sql or ""
    if re.search(r"(?<![a-z])(top 1|top one|only one|just one|single|sirf ek|only the top)(?![a-z0-9])",
                 (question or "").lower()):
        return None
    if not re.search(r"(?i)\bLIMIT\s+1\s*;?\s*$", s) or not re.search(r"(?i)\bGROUP\s+BY\b", s):
        return None
    tail = re.split(r"(?i)\bORDER\s+BY\b", s)[-1] if re.search(r"(?i)\bORDER\s+BY\b", s) else ""
    if not re.search(r"(?i)\bDESC\b", tail):
        return None
    return re.sub(r"(?i)\bLIMIT\s+1(\s*;?\s*)$", r"LIMIT 10\1", s.rstrip())


def note_partial_days(plan: dict, result, data_range: dict) -> dict:
    if result is None or not result.rows:
        return plan
    first, last = (data_range.get("first") or ""), (data_range.get("last") or "")
    partial = []
    if first[11:16] not in ("", "00:00"):
        partial.append((first[:10], f"starts at {first[11:16]}"))
    if last[:10] and last[:10] != data_range.get("last_full_day"):
        partial.append((last[:10], f"ends at {last[11:16]}"))
    days = {str(v)[:10] for c_i, c in enumerate(result.columns) if "Date" in str(c.get("type", ""))
            for v in (r[c_i] for r in result.rows)}
    hit = [f"{d} (data {why})" for d, why in partial if d in days]
    if hit:
        note = f"Partly recorded day{'s' if len(hit) > 1 else ''}: {', '.join(hit)}; lower numbers there are not a real drop."
        expl = plan.get("explanation") or ""
        if "Partly recorded" not in expl:
            plan = {**plan, "explanation": f"{expl} {note}".strip()}
    return plan


_ADDS_PLACE = re.compile(r"(?<![a-z])(bhi|dono|both|also|too|together|plus|compare|comparison|vs|versus|sath|saath)(?![a-z])")


def follow_up_kept_old_place(question: str, sql: str, turns: list[dict]) -> str | None:
    if not turns or not is_follow_up(question) or _ADDS_PLACE.search(question.lower()):
        return None
    new = set(concepts.cities_in(question))
    if not new:
        return None
    earlier = set()
    for m in turns:
        if m.get("role") == "user":
            earlier |= set(concepts.cities_in(m.get("content", "")))
    s = sql or ""
    kept = [c for c in sorted(earlier - new) if _filters_city(s, c)]
    if not kept:
        return None
    return (f"Not accepted yet: this follow-up asks the same question for {', '.join(sorted(new))} instead of "
            f"{', '.join(kept)}, but the SQL still includes {', '.join(kept)}, so the numbers mix the cities. Remove "
            f"{', '.join(kept)} from the filter and keep everything else (measure, period, other filters); update the "
            "understood question and title. Test, and submit again. If the question really asks for both, submit the "
            "same SQL again.")


def _filters_city(sql: str, city: str) -> bool:
    """The SQL filters on this city: 'Lahore Pakistan' in a list, endsWith(loc, ', Lahore Pakistan') or
    endsWith(loc, ', Lahore'), or loc LIKE '%Lahore%'. (2026-12-02: the endsWith form was missed, so an invented
    'in Lahore' on a first question went through.)"""
    c = re.escape(city)
    return bool(re.search(rf"'(?:,\s*)?{c}(?:\s+Pakistan)?'", sql or "", re.I)
                or re.search(rf"loc\s+I?LIKE\s+'%{c}%'", sql or "", re.I))


def unasked_place(question: str, sql: str, turns: list[dict]) -> str | None:
    s = sql or ""
    filtered = [c for c in concepts.CITIES if _filters_city(s, c)]
    if not filtered:
        return None
    said = " ".join([question] + [m.get("content", "") for m in turns or [] if m.get("role") == "user"])
    areas = [a for a in re.findall(r"loc\s+I?LIKE\s+'%([^%']+)%'", s, re.I)
             if a.strip().lower() not in {c.lower() for c in concepts.CITIES} and a.strip().lower() in said.lower()]
    if areas:
        return None
    named = set(concepts.cities_in(said))
    extra = [c for c in filtered if c not in named]
    if not extra:
        return None
    where = (f"the question is about {', '.join(sorted(named))} only" if named
             else "the question names no city, so it is about all of Pakistan")
    return (f"Not accepted yet: the SQL filters on {', '.join(extra)}, but {where}. Remove "
            f"{'that city' if len(extra) == 1 else 'those cities'} from the WHERE clause (and from the understood "
            "question, title and assumptions). Keep every place the question does name, such as a neighbourhood. "
            "Test, and submit again.")


def place_mismatch(question: str, sql: str) -> str | None:
    city = concepts.city_in(question)
    s = (sql or "").lower().replace("asia/karachi", "")
    if not city or city.lower() in s:
        return None
    return (f"Not accepted yet: the question is about {city}, but the SQL does not filter on it. For a follow-up, keep "
            f"everything else from the previous query and change only the place. Use "
            f"{concepts.city_filter(city + ' Pakistan')}; update the understood question, title and assumptions to {city} too; test, and submit again.")


_RANKING = re.compile(r"\b(top|most|popular|highest|biggest|zyada|ziada|sab se|sb se|leading|best|number one|"
                      r"no\. ?1|favou?rite)\b|#1\b")


def ties_without_tiebreak(sql: str, result) -> str | None:
    """The top rows have the same value of the only sort key, so their order (and which one is 'the top') is
    arbitrary. Bench 2026-11-25: every app category had 118,748 users; 'Streaming' came first by chance."""
    if result is None or len(result.rows) < 2:
        return None
    s = sql or ""
    orders = [m for m in re.finditer(r"(?i)\bORDER\s+BY\b", s) if s[:m.start()].count("(") == s[:m.start()].count(")")]
    if not orders or not re.search(r"(?i)\bGROUP\s+BY\b", s):
        return None
    clause = re.split(r"(?i)\bLIMIT\b|\bSETTINGS\b|;", s[orders[-1].end():])[0]
    keys = _split_top(clause)
    if len(keys) != 1:
        return None
    key = re.sub(r"(?i)\s+(ASC|DESC)\s*$", "", keys[0].strip())
    names = [c["name"] for c in result.columns]
    idx = names.index(key) if key in names else None
    if idx is None:
        kind = _measure_kind(key)
        idx = next((i for i, n in enumerate(names) if _measure_kind(n) == kind and kind), None)
    if idx is None:
        return None
    top = result.rows[0][idx]
    tied = sum(1 for r in result.rows if r[idx] == top)
    if tied < 2:
        return None
    other = "count() DESC" if _measure_kind(key) != "connections" else "sum(c2s_byte_num + s2c_byte_num) DESC"
    return (f"Not accepted yet: the first {tied} rows all have {names[idx]} = {top}, and the query sorts by that alone, "
            f"so their order (and which one comes first) is arbitrary. Add a second sort key that separates them "
            f"(ORDER BY {key.strip()} DESC, {other}) and return it as a column, and say in the explanation that the "
            "top rows tie on the first measure. Test, and submit again.")


_INCLUDE_BACKGROUND = re.compile(
    r"(?<![a-z])(includ\w*|with|plus|also)\s+(the\s+)?(background|generic|system|infrastructure)\s*(traffic|labels?|apps?)?"
    r"|(?<![a-z])(all|every|whole)\s+(the\s+)?(traffic|labels?)(?![a-z])|(do ?n[o']t|without)\s+exclud\w*"
    r"|(?<![a-z])including\s+(ssl|googleapi|amazons3)")


# ---- fixes made in code instead of another AI round ----------------------------------------------------------------
# Every round costs ~25 s of model writing on the team's GPU (2026-11-26: 15 tokens/s, ~360 tokens a round). In the
# debug log 704 rounds were sent back; these three fixes have one certain answer, so code applies them directly.

def _background_list_sql() -> str:
    generic = dictionary.base().get("value_lists", {}).get("generic_labels", {}).get("list", []) or []
    return "(" + ", ".join("'" + g.replace("'", "\\'") + "'" for g in generic) + ")"


def expand_macros(sql: str) -> str | None:
    """BACKGROUND_LABELS -> the stored list of background labels (the model writes the short name)."""
    s = sql or ""
    if "BACKGROUND_LABELS" not in s.upper():
        return None
    new = re.sub(r"(?i)\(\s*'?BACKGROUND_LABELS'?\s*\)|'BACKGROUND_LABELS'|\bBACKGROUND_LABELS\b",
                 lambda m: _background_list_sql(), s)
    return new if new != s else None


def fix_identified_traffic(question: str, sql: str) -> str | None:
    """Take position(subscriber_id, '_') = 0 off traffic measures when the question is about traffic, not people
    (the check identified_filter_on_traffic sent 42 rounds back)."""
    if not _safe(identified_filter_on_traffic, question, sql):
        return None
    s = sql or ""
    select = re.split(r"(?i)\bFROM\b", s, maxsplit=1)[0]
    if re.search(r"(?i)(uniq\w*|count)\s*\(\s*(distinct\s+)?subscriber_id\s*\)", select):
        return None  # a plain distinct count still relies on the filter; let the model decide
    cond = r"position\(\s*subscriber_id\s*,\s*'_'\s*\)\s*=\s*0"
    new = re.sub(rf"(?i)\s+AND\s+{cond}", "", s)
    new = re.sub(rf"(?i)\bWHERE\s+{cond}\s+AND\b", "WHERE", new)
    new = re.sub(rf"(?i)\bsumIf\(\s*([^;]*?)\s*,\s*{cond}\s*\)", lambda m: f"sum({m.group(1)})"
                 if m.group(1).count("(") == m.group(1).count(")") else m.group(0), new)
    new = re.sub(rf"(?i)\bcountIf\(\s*{cond}\s*\)", "count()", new)
    if new == s or _safe(identified_filter_on_traffic, question, new):
        return None
    return new


_UNIT_STEPS = [("1e9", "1e6", "gb", "mb"), ("1e6", "1e3", "mb", "kb"), ("3.6e6", "6e4", "hours", "minutes"),
               ("3600000", "60000", "hours", "minutes")]


_NAMED_UNIT = re.compile(r"(?<![a-z])(in\s+)?(mb|gb|kb|tb|megabytes?|gigabytes?|kilobytes?|minutes|hours|seconds)(?![a-z])")


def fix_small_unit(sql: str) -> str | None:
    """volume_gb that rounds to 0.00 -> volume_mb (and MB -> KB, hours -> minutes). Only the SELECT list and ORDER BY
    change (a scale never changes an order); a query that compares the value in HAVING or WHERE is left alone."""
    s = sql or ""
    if re.search(r"(?i)\bHAVING\b", s):
        return None
    for frm, to, u_from, u_to in _UNIT_STEPS:
        aliases = re.findall(rf"(?i)\bAS\s+(\w*?{u_from})\b", re.split(r"(?i)\bFROM\b", s, maxsplit=1)[0])
        if len(aliases) != 1:
            continue
        where = re.split(r"(?i)\bGROUP\s+BY\b|\bORDER\s+BY\b", re.split(r"(?i)\bWHERE\b", s, maxsplit=1)[-1])[0]
        if re.search(rf"/\s*{re.escape(frm)}\b", where):
            return None
        alias = aliases[0]
        new_alias = alias[: -len(u_from)] + (u_to if alias.islower() else u_to.upper())
        new = re.sub(rf"/\s*\(?\s*{re.escape(frm)}\s*\)?(?![\d.])", f"/ {to}", s)
        new = re.sub(rf"\b{re.escape(alias)}\b", new_alias, new)
        if new != s:
            return new
    return None


def fix_metrics_prefix(sql: str) -> str | None:
    """metrics.users / metrics.volume_gb (the data guide's section name written as a table) -> the real formula."""
    s = sql or ""
    if "metrics." not in s.lower():
        return None
    select_end = re.search(r"(?i)\bFROM\b", s)
    head, tail = (s[:select_end.start()], s[select_end.start():]) if select_end else (s, "")

    def in_select(m):
        name = m.group(1).lower()
        formula = _MEASURE_SQL.get(name)
        if not formula:
            return m.group(0)
        has_alias = re.match(r"\s+AS\b", head[m.end():], re.I)
        # Only a whole select item gets a name: inside round(...) or a division an alias breaks the SQL
        # (round(sum(x) / metrics.users AS users, 2)).
        before, after = head[:m.start()], head[m.end():]
        whole_item = (before.count("(") == before.count(")") and re.search(r"(?i)(SELECT|,)\s*$", before)
                      and re.match(r"\s*(,|$)", after))
        return formula if has_alias or not whole_item else f"{formula} AS {name}"

    def elsewhere(m):
        name = m.group(1).lower()
        return name if name in _MEASURE_SQL else m.group(0)

    new = re.sub(r"(?i)\bmetrics\.(\w+)", in_select, head) + re.sub(r"(?i)\bmetrics\.(\w+)", elsewhere, tail)
    return new if new != s else None


_ENTITY_GROUP = re.compile(r"(?is)\bGROUP\s+BY\s+(subscriber_id|imei|imsi|client_ip)\b")


_ONLY_USERS = re.compile(r"(?is)^\s*SELECT\s+uniqExactIf\(subscriber_id,\s*position\(subscriber_id,\s*'_'\)\s*=\s*0\)"
                         r"(?:\s+AS\s+\w+)?\s+FROM\b(?!.*\bSELECT\b)(.*?)\s+GROUP\s+BY\s+subscriber_id\s*(?:LIMIT\s+\d+)?\s*;?\s*$")


_AGGREGATE = re.compile(r"(?i)\b(count|countIf|sum|sumIf|avg|avgIf|min|max|uniq\w*|quantile\w*|round)\s*\(")


_UPLOAD_WORDS = re.compile(r"(?<![a-z])(uploads?|uploaded|uploading|uploaders?|uplink)(?![a-z])")
_DOWNLOAD_WORDS = re.compile(r"(?<![a-z])(downloads?|downloaded|downloading|downloaders?|downlink)(?![a-z])")
_BOTH_BYTES = re.compile(r"\(?\s*c2s_byte_num\s*\+\s*s2c_byte_num\s*\)?|\(?\s*s2c_byte_num\s*\+\s*c2s_byte_num\s*\)?")


def fix_direction(question: str, sql: str) -> str | None:
    """Only uploads (or only downloads) asked, but the SQL adds both directions: use the one asked. 2026-12-01: "only
    uploads" was answered with all data of records that had an upload."""
    q = (question or "").lower()
    up, down = bool(_UPLOAD_WORDS.search(q)), bool(_DOWNLOAD_WORDS.search(q))
    s = sql or ""
    if up == down or re.search(r"(?<![a-z])(share|percent\w*|ratio|compare\w*|versus|vs|total data|data volume|both|"
                               r"proportion|split)(?![a-z])|%", q):
        return None
    if "'" in "".join(re.findall(r"app_label\s*=\s*'[^']*upload[^']*'", s, re.I)):
        return None  # an app label of that name, not the direction
    one, other = ("c2s_byte_num", "s2c_byte_num") if up else ("s2c_byte_num", "c2s_byte_num")
    if not _BOTH_BYTES.search(s) or re.search(rf"sum(?:If)?\(\s*{one}\s*[,)]", s):
        return None  # the direction is there already, next to the total
    new = re.sub(r"sum(If)?\(\s*(\()?\s*(?:c2s_byte_num\s*\+\s*s2c_byte_num|s2c_byte_num\s*\+\s*c2s_byte_num)(?(2)\s*\))",
                 lambda m: f"sum{m.group(1) or ''}({one}", s)
    new = re.sub(rf"(?i)\s+AND\s+(?:{one}|{other})\s*>\s*0(?!\.)\b", "", new)
    word = "upload" if up else "download"
    new = re.sub(r"\bvolume_(gb|mb|kb|tb)\b", rf"{word}_\1", new)
    return new if new != s else None


_FRIENDLY = {"loc": "address", "client_asn": "isp", "geo": "coordinates", "imsi": "imsi_list", "imei": "imei_list",
             "client_ip": "ip", "requested_server": "websites", "app_label": "apps"}


def fix_shadowing_alias(sql: str) -> str | None:
    """LIST_OF(geo) AS geo hides the real column: every other use of geo (a distance, a city filter on loc) then reads
    the list and fails. The alias gets another name."""
    s = sql or ""
    parts = re.split(r"(?i)\bFROM\b", s, maxsplit=1)
    # FROM inside a scalar subquery of the SELECT list: cut at the first FROM outside brackets instead.
    cut = next((m.start() for m in re.finditer(r"(?i)\bFROM\b", s) if s[:m.start()].count("(") == s[:m.start()].count(")")), None)
    if cut is None or len(parts) != 2:
        return None
    head, rest = s[:cut], s[cut:]
    items = _split_top(re.sub(r"(?i)^\s*SELECT\b", "", head))
    columns = {c["name"] for c in dictionary.live_columns()}
    renamed = {}
    out = []
    for item in items:
        m = re.search(r"(?i)\bAS\s+(\w+)\s*$", item)
        alias = m.group(1) if m else ""
        uses = len(re.findall(rf"(?<![\w.']){re.escape(alias)}(?![\w'])", s)) if alias else 0
        own = len(re.findall(rf"(?<![\w.']){re.escape(alias)}(?![\w'])", item)) if alias else 0
        if alias in columns and _LISTED.search(item) and uses > own:
            name = _FRIENDLY.get(alias, f"{alias}_list")
            renamed[alias] = name
            item = item[:m.start()] + f"AS {name}"
        out.append(item)
    if not renamed:
        return None
    order = next((m for m in re.finditer(r"(?i)\bORDER\s+BY\b", rest)
                  if rest[:m.start()].count("(") == rest[:m.start()].count(")")), None)
    if order:  # sorted by that column itself: by its new name (never inside a formula, which means the real column)
        tail = rest[order.end():]
        stop = next((m.start() for m in re.finditer(r"(?i)\bLIMIT\b", tail)
                     if tail[:m.start()].count("(") == tail[:m.start()].count(")")), len(tail))
        keys = []
        for key in _split_top(tail[:stop]):
            m = re.fullmatch(r"(?is)(\s*)(\w+)(\s+(?:ASC|DESC))?(\s*)", key)
            keys.append(f"{m.group(1)}{renamed[m.group(2)]}{m.group(3) or ''}{m.group(4)}" if m and m.group(2) in renamed else key)
        rest = rest[:order.end()] + ",".join(keys) + tail[stop:]
    return "SELECT " + ",".join(out) + ("" if out[-1].endswith((" ", "\n")) else "\n") + rest


_LISTED = re.compile(r"(?i)\b(group(?:Uniq)?Array(?:If)?|any(?:If|Last)?|anyLastIf|max(?:If)?|min(?:If)?|argM(?:ax|in))\s*\(")


def fix_people_list(question: str, sql: str) -> str | None:
    """A list of people keeps identified people only, BEFORE it runs: without that a month has 800 million groups of one
    record each (2026-12-01: 90 s and no answer)."""
    s = sql or ""
    if not _GROUPS_BY_SUB.search(s) or len(re.findall(r"(?i)\bGROUP\s+BY\b", s)) != 1:
        return None
    if re.search(r"(?i)unidentified|anonymous|unknown (users?|subscribers?|people)", question or ""):
        return None
    if re.search(r"(?i)position\(\s*subscriber_id\s*,\s*'_'\s*\)|subscriber_id\s*(=|IN\s*\()\s*'|subscriber_id\s+(NOT\s+)?I?LIKE|"
                 r"endsWith\(\s*loc\b|\bimsi\s*(=|IN)|\bimei\s*(=|IN)|\bclient_ip\s*(=|IN)", s):
        if not re.search(r"(?i)subscriber_id\s+NOT\s+IN\b|subscriber_id\s*!=", s) or re.search(
                r"(?i)position\(\s*subscriber_id", s):
            return None
        if re.search(r"endsWith\(\s*loc\b", s):
            return None
    return fix_list_identified(s)


def fix_rank_not_distance(typed: str, sql: str) -> str | None:
    """"Which of them used TikTok the most", asked after a list of people nearby, is ranked by usage: the AI kept the
    distance order of the query it edited (2026-12-01)."""
    t = (typed or "").lower()
    if not re.search(r"(?<![a-z])(most|highest|top|heaviest|biggest|least|lowest|largest)(?![a-z])", t) or re.search(
            r"(?<![a-z])(near|nearest|nearby|close|closest|distance|far|farthest|around|km)(?![a-z])", t):
        return None
    s = sql or ""
    at = tune._top_level(s)
    if not at or "ORDER BY" not in at or "SELECT" not in at or "FROM" not in at:
        return None
    end = at["LIMIT"][0] if "LIMIT" in at else len(s)
    order = s[at["ORDER BY"][1]:end]
    km = re.search(r"(?is)greatCircleDistance.*\bAS\s+(\w+)", s[at["SELECT"][1]:at["FROM"][0]])
    first = _split_top(order)[0]
    if "greatCircleDistance" not in first and not (km and re.fullmatch(rf"(?i)\s*{km.group(1)}(\s+ASC)?\s*", first)):
        return None
    way = "ASC" if re.search(r"(?<![a-z])(least|lowest)(?![a-z])", t) else "DESC"
    measure = "count()" if _ASK_CONNECTIONS.search(t) else "sum(c2s_byte_num + s2c_byte_num)"
    return f"{s[:at['ORDER BY'][1]]} {measure} {way}\n{s[end:]}"


def fix_show_distance(sql: str) -> str | None:
    """Sorted by the distance but not showing it: show it as km."""
    s = sql or ""
    if "greatCircleDistance" not in s:
        return None
    at = tune._top_level(s)
    if not at or any(c not in at for c in ("SELECT", "FROM", "ORDER BY")):
        return None
    if "greatCircleDistance" in s[at["SELECT"][1]:at["FROM"][0]]:
        return None
    end = at["LIMIT"][0] if "LIMIT" in at else len(s)
    keys = _split_top(s[at["ORDER BY"][1]:end])
    i = next((k for k, key in enumerate(keys) if "greatCircleDistance" in key), None)
    if i is None:
        return None
    m = re.fullmatch(r"(?is)\s*(.*?)(\s+(?:ASC|DESC))?\s*", keys[i])
    keys[i] = f" km{m.group(2) or ''}"
    head = s[:at["FROM"][0]].rstrip()
    return f"{head},\n       {m.group(1)} AS km\n{s[at['FROM'][0]:at['ORDER BY'][1]]}{','.join(keys)}\n{s[end:]}"


def fix_average_grouped_per_person(question: str, sql: str) -> str | None:
    """'Average connections per user in Sialkot' written as count() / users GROUP BY subscriber_id: one row per person,
    each '1 person' (2026-12-02: 60 rows). The formula already divides by the people: the GROUP BY goes."""
    q = (question or "").lower()
    if not _AVERAGE.search(q) or _BREAKDOWN_WORDS.search(re.sub(r"(?<![a-z])per\s+(user|person|subscriber|head)", " ", q)):
        return None
    s = sql or ""
    at = tune._top_level(s)
    if not at or "GROUP BY" not in at or "SELECT" not in at or "FROM" not in at:
        return None
    end = min([at[c][0] for c in ("HAVING", "ORDER BY", "LIMIT") if c in at] or [len(s)])
    if s[at["GROUP BY"][1]:end].strip().lower() != "subscriber_id":
        return None
    head = s[at["SELECT"][1]:at["FROM"][0]]
    if any(re.fullmatch(r"(?is)\s*subscriber_id(\s+AS\s+\w+)?\s*", item) for item in _split_top(head)) or not re.search(
            r"(?i)/\s*\(?\s*uniq\w*\(\s*subscriber_id", head):
        return None
    return s[:at["GROUP BY"][0]].rstrip() + ("\n" + s[end:].lstrip() if end < len(s) else "")


def fix_pinned_people_app(question: str, typed: str, sql: str) -> str | None:
    """'Which of them used WhatsApp the most' about the top TikTok users: the people are already fixed by
    subscriber_id IN (...), so only WhatsApp is measured. 2026-12-02: the query kept (APP('tiktok') OR
    APP('whatsapp')) and ranked them by both apps together."""
    c = shorthand.compress(sql or "")
    if not re.search(r"(?i)\bsubscriber_id\s+IN\s*\(\s*'", c):
        return None
    m = re.search(r"\(\s*APP\('([^']+)'\)\s+OR\s+APP\('([^']+)'\)\s*\)", c)
    if not m:
        return None
    apps = [m.group(1), m.group(2)]
    said = [a for a in apps if a.lower() in (typed or "").lower()]
    if len(said) == 1:
        keep = said[0]
    else:
        q = (question or "").lower()
        who = [a for a in apps if re.search(rf"{re.escape(a.lower())}\s+(subscribers?|users?|people)\b", q)]
        if len(who) != 1:
            return None
        keep = next(a for a in apps if a != who[0])
    return shorthand.expand(c[:m.start()] + f"APP('{keep}')" + c[m.end():])


def fix_unnamed_app_in_or(question: str, typed: str, sql: str) -> str | None:
    """'and snapchat?' after a Netflix answer, restated for Snapchat alone, still queried (APP('netflix') OR
    APP('snapchat')) (2026-12-03, c15i). An app neither the question nor the message names is dropped from the OR."""
    c = shorthand.compress(sql or "")
    m = re.search(r"\(\s*APP\('([^']+)'\)\s+OR\s+APP\('([^']+)'\)\s*\)", c)
    if not m:
        return None
    named = set(concepts.apps_in(f"{question} {typed}"))
    if not named:
        return None

    def said(k: str) -> bool:
        n = re.sub(r"[\s_]+", "", k.lower())
        return any(a in n or n in a for a in named) or k.lower() in f"{question} {typed}".lower()

    keep = [k for k in (m.group(1), m.group(2)) if said(k)]
    if len(keep) != 1:
        return None
    return shorthand.expand(c[:m.start()] + f"APP('{keep[0]}')" + c[m.end():])


def fix_count_of_groups(sql: str) -> str | None:
    """'In how many cities did Spotify have more than 100 users' written as SELECT count(DISTINCT city) ... GROUP BY city
    HAVING ...: one row of 1 per city (2026-12-02). The groups that pass are counted instead."""
    s = (sql or "").strip().rstrip(";")
    at = tune._top_level(s)
    if not at or "GROUP BY" not in at or "HAVING" not in at or "SELECT" not in at or "FROM" not in at:
        return None
    head = s[at["SELECT"][1]:at["FROM"][0]].strip()
    m = re.fullmatch(r"(?is)(?:count\s*\(\s*DISTINCT\s+(.+?)\s*\)|uniq(?:Exact)?\s*\(\s*(.+?)\s*\))(?:\s+AS\s+(\w+))?", head)
    if not m:
        return None
    expr = (m.group(1) or m.group(2)).strip()
    end = min([at[c][0] for c in ("ORDER BY", "LIMIT") if c in at] or [len(s)])
    group = s[at["GROUP BY"][1]:at["HAVING"][0]].strip()
    if " ".join(group.split()).lower() != " ".join(expr.split()).lower():
        return None
    inner = f"SELECT {expr} AS grp {s[at['FROM'][0]:end].rstrip()}"
    return f"SELECT count() AS {m.group(3) or 'n'}\nFROM (\n{inner}\n)"


_UPDOWN_SHARE = re.compile(r"(?<![a-z])(upload|download)\s+(share|ratio|percent\w*|proportion)|(share|percent\w*|proportion|how much)"
                           r"\b[^?]*\b(was|is|were)\s+(upload\w*|download\w*)|(upload|download)\w*\s+part")


def updown_share_missing(question: str, sql: str) -> str | None:
    """'Upload share of Twitter data' = Twitter's upload / Twitter's total, not Twitter's share of all traffic."""
    q = (question or "").lower()
    m = _UPDOWN_SHARE.search(q)
    if not m:
        return None
    side = "c2s_byte_num" if "upload" in m.group(0) else "s2c_byte_num"
    head = re.split(r"(?i)\bFROM\b", sql or "", maxsplit=1)[0]
    if re.search(rf"(?i)sum\s*\(\s*{side}\s*\)", head):
        return None
    word = "upload" if side.startswith("c2s") else "download"
    return (f"Not accepted yet: the question asks what part of the traffic was {word}: sum({side}) divided by "
            "sum(c2s_byte_num + s2c_byte_num), over the traffic the question is about (the app or place in WHERE): "
            f"round(100 * sum({side}) / sum(c2s_byte_num + s2c_byte_num), 2) AS {word}_share_pct. Test, and submit again.")


def fix_group_by_measure(sql: str) -> str | None:
    """GROUP BY users (a measure's own alias) is an error in ClickHouse: take it out of the GROUP BY."""
    s = sql or ""
    groups = [m for m in re.finditer(r"(?is)\s+GROUP\s+BY\b(.*?)(?=\bHAVING\b|\bORDER\s+BY\b|\bLIMIT\b|;|$)", s)
              if s[:m.start()].count("(") == s[:m.start()].count(")")]
    if len(groups) != 1 or len(re.findall(r"(?i)\bSELECT\b", s)) != 1:
        return None
    head = re.split(r"(?i)\bFROM\b", s, maxsplit=1)[0]
    measures = {m.group(2).lower() for m in re.finditer(r"(?is)(?:SELECT|,)\s*((?:[^,()]|\((?:[^()]|\((?:[^()]|\([^()]*\))*\))*\))+?)"
                                                        r"\s+AS\s+(\w+)", head) if _AGGREGATE.search(m.group(1))}
    keys = [k.strip() for k in _split_top(groups[0].group(1)) if k.strip()]
    items = _split_top(re.sub(r"(?i)^\s*SELECT\b", "", head))
    keep = [k for k in keys if k.lower() not in measures and not _AGGREGATE.match(k)
            and not (k.isdigit() and 1 <= int(k) <= len(items) and _AGGREGATE.match(items[int(k) - 1].strip()))]
    if len(keep) == len(keys):
        return None
    return s[:groups[0].start()] + (f"\nGROUP BY {', '.join(keep)}\n" if keep else "\n") + s[groups[0].end():]


def fix_count_per_person(sql: str) -> str | None:
    """SELECT users ... GROUP BY subscriber_id gives a 1 for every person: without the GROUP BY it is the number asked."""
    m = _ONLY_USERS.match(sql or "")
    return re.sub(r"(?is)\s+GROUP\s+BY\s+subscriber_id\s*(?:LIMIT\s+\d+)?\s*;?\s*$", "", sql) if m else None


def fix_count_of_list(question: str, sql: str) -> str | None:
    """'How many people / handsets ...' answered with one row per person: count the rows instead. Only for lists of
    people or devices (never day or hour lists, which would give the number of days)."""
    if _RANKED.search((question or "").lower()):
        return None
    s = (sql or "").strip().rstrip(";")
    if not _ENTITY_GROUP.search(s) or not _HOW_MANY.search((question or "").lower()):
        return None
    if _BREAKDOWN_WORDS.search((question or "").lower()) or wants_subscriber_list(question):
        return None
    orders = [m for m in re.finditer(r"(?i)\bORDER\s+BY\b|\bLIMIT\b", s) if s[:m.start()].count("(") == s[:m.start()].count(")")]
    inner = s[:orders[0].start()].rstrip() if orders else s
    if inner.count("(") != inner.count(")"):
        return None
    name = "handsets" if re.search(r"(?i)GROUP\s+BY\s+imei", inner) else "users"
    return f"SELECT count() AS {name}\nFROM (\n{inner}\n)"


def fix_rank_measure(question: str, sql: str, turns: list[dict] | None = None) -> str | None:
    """The question names the ranking measure but ORDER BY uses another one: sort by the one asked (and show it)."""
    if not _safe(measure_or_limit_mismatch, question, sql, turns):
        return None
    q = (question or "").lower()
    asked = [k for k, rx in (("volume", _ASK_VOLUME), ("connections", _ASK_CONNECTIONS)) if rx.search(q)]
    if len(asked) != 1 or _ASK_DURATION.search(q):
        return None
    s = sql or ""
    orders = [m for m in re.finditer(r"(?i)\bORDER\s+BY\b", s) if s[:m.start()].count("(") == s[:m.start()].count(")")]
    if len(orders) != 1 or len(re.findall(r"(?i)\bSELECT\b", s)) != 1:
        return None
    start = orders[0].end()
    end_m = re.search(r"(?i)\bLIMIT\b|;", s[start:])
    end = start + end_m.start() if end_m else len(s)
    key = "sum(c2s_byte_num + s2c_byte_num) DESC" if asked[0] == "volume" else "count() DESC, sum(c2s_byte_num + s2c_byte_num) DESC"
    new = s[:start] + f" {key}" + (" " if end_m else "") + s[end:]
    head = re.split(r"(?i)\bFROM\b", new, maxsplit=1)[0]
    if asked[0] == "volume" and "byte_num" not in head:
        new = re.sub(r"(?i)\s+FROM\b", ",\n       round(sum(c2s_byte_num + s2c_byte_num) / 1e9, 2) AS volume_gb\nFROM", new, count=1)
    if asked[0] == "connections" and not re.search(r"(?i)count\(\s*\)", head):
        new = re.sub(r"(?i)\s+FROM\b", ",\n       count() AS connections\nFROM", new, count=1)
    return new if new != s else None


_BY_MEASURE = (
    ("connections", re.compile(r"\bby\s+(?:the\s+)?(?:number\s+of\s+|no\.?\s+of\s+|total\s+|most\s+)?(?:connections|sessions)\b")),
    ("users", re.compile(r"\bby\s+(?:the\s+)?(?:number\s+of\s+|most\s+)?(?:users|people|subscribers)\b(?!\s+of\b)")),
    ("upload", re.compile(r"\bby\s+(?:the\s+)?(?:upload(?:ed)?(?:\s+(?:data|volume))?|data\s+uploaded)\b")),
    ("download", re.compile(r"\bby\s+(?:the\s+)?(?:download(?:ed)?(?:\s+(?:data|volume))?|data\s+downloaded)\b")),
    ("volume", re.compile(r"\bby\s+(?:the\s+)?(?:data(?:\s+(?:volume|usage|used))?|volume|usage|traffic|total\s+data)\b")),
)
_ORDER_KEY = {"connections": "count() DESC", "users": "uniqExactIf(subscriber_id, position(subscriber_id, '_') = 0) DESC",
              "upload": "sum(c2s_byte_num) DESC", "download": "sum(s2c_byte_num) DESC",
              "volume": "sum(c2s_byte_num + s2c_byte_num) DESC"}


def _key_kind(expr: str) -> str | None:
    e = re.sub(r"\s+", "", expr.lower())
    if "uniq" in e or "distinct" in e:
        return "users"
    if re.search(r"sum\(c2s_byte_num\+s2c_byte_num\)|sum\(s2c_byte_num\+c2s_byte_num\)", e):
        return "volume"
    if "sum(c2s_byte_num)" in e:
        return "upload"
    if "sum(s2c_byte_num)" in e:
        return "download"
    if re.fullmatch(r"\(?count\(\)\)?", re.sub(r"(desc|asc)$", "", e)):
        return "connections"
    return None


def fix_order_by_named_measure(question: str, sql: str) -> str | None:
    """'Top 10 areas by number of connections, with upload volume' sorted by upload (2026-12-03). The measure after
    'by' decides the order; the other columns stay."""
    q = (question or "").lower()
    asked = {k for k, rx in _BY_MEASURE if rx.search(q)}
    if len(asked) != 1:
        return None
    want = asked.pop()
    s = sql or ""
    if len(re.findall(r"(?i)\bSELECT\b", s)) != 1:
        return None
    at = tune._top_level(s)
    if not at or "ORDER BY" not in at or "GROUP BY" not in at or "SELECT" not in at:
        return None
    end = min([at[c][0] for c in ("LIMIT", "SETTINGS") if c in at and at[c][0] > at["ORDER BY"][0]] or [len(s)])
    keys = _split_top(s[at["ORDER BY"][1]:end])
    if not keys:
        return None
    first = re.sub(r"(?i)\s+(ASC|DESC)\s*$", "", keys[0].strip())
    aliases = {m.group(2).lower(): m.group(1) for m in (re.fullmatch(r"(?is)\s*(.*?)\s+AS\s+(\w+)\s*", i)
                                                        for i in _split_top(s[at["SELECT"][1]:at["FROM"][0]])) if m}
    have = _key_kind(aliases.get(first.lower(), first))
    if have is None or have == want:
        return None
    keys[0] = " " + _ORDER_KEY[want]
    return s[:at["ORDER BY"][1]] + ",".join(keys).rstrip() + (" " if end < len(s) else "") + s[end:]


_SERIES_ONLY = re.compile(r"(?i)^\s*(?:(?:now|ok|and|please|then)\s+)*(?:break(?:ing)?\s+it\s+down\s+|show\s+it\s+|split\s+it\s+)?"
                          r"(?:per|by|each|every|for each)\s+(?:day|date|hour)(?:\s+of\s+the\s+day)?(?:\s+please)?\s*[?.!]*\s*$|"
                          r"^\s*(?:daily|hourly|day[- ]wise|hour[- ]wise)(?:\s+please)?\s*[?.!]*\s*$")
_TIME_KEY = re.compile(r"\b(DAY|HOUR|LOCAL_TIME|toDate|toHour|toStartOf\w+|toDayOfWeek|start_time)\b")


def fix_series_keeps_shape(typed: str, sql: str, turns: list[dict] | None) -> str | None:
    """'break it down per day' after one total: the same total per day, nothing else. 2026-12-03 (c15i): the total of
    blocked connections came back per server owner per day."""
    if not _SERIES_ONLY.search(typed or "") or not turns:
        return None
    last = next((m for m in reversed(turns) if m.get("role") == "assistant" and m.get("kind") == "result"), None)
    old = shorthand.compress(((last or {}).get("data") or {}).get("sql") or "")
    if not old or len(re.findall(r"(?i)\bSELECT\b", old)) != 1:
        return None
    at_old = tune._top_level(old)
    if not at_old or "GROUP BY" in at_old:
        return None
    c = shorthand.compress(sql or "")
    if len(re.findall(r"(?i)\bSELECT\b", c)) != 1:
        return None
    at = tune._top_level(c)
    if not at or "GROUP BY" not in at or "SELECT" not in at or "FROM" not in at:
        return None
    g_end = min([at[k][0] for k in ("HAVING", "ORDER BY", "LIMIT", "SETTINGS") if k in at] or [len(c)])
    groups = [g.strip() for g in _split_top(c[at["GROUP BY"][1]:g_end])]
    items = _split_top(c[at["SELECT"][1]:at["FROM"][0]])
    alias = {}
    for i in items:
        m = re.fullmatch(r"(?is)\s*(.*?)\s+AS\s+(\w+)\s*", i)
        if m:
            alias[m.group(2).lower()] = m.group(1).strip()
    drop = [g for g in groups if not _TIME_KEY.search(alias.get(g.lower(), g))]
    if not drop or len(drop) == len(groups):
        return None
    gone = {g.lower() for g in drop} | {alias.get(g.lower(), g).lower() for g in drop}
    items = [i for i in items if (re.fullmatch(r"(?is)\s*(.*?)(?:\s+AS\s+(\w+))?\s*", i).group(2) or "").lower() not in gone
             and i.strip().lower() not in gone]
    keep_groups = [g for g in groups if g not in drop]
    out = c[:at["SELECT"][1]] + ",".join(i if i.startswith(" ") else " " + i for i in items).rstrip() + " "
    out += c[at["FROM"][0]:at["GROUP BY"][1]] + " " + ", ".join(keep_groups) + " "
    rest = c[g_end:]
    r_at = tune._top_level("SELECT 1 FROM t " + rest)
    if r_at and "ORDER BY" in r_at:
        base = "SELECT 1 FROM t " + rest
        o_end = min([r_at[k][0] for k in ("LIMIT", "SETTINGS") if k in r_at] or [len(base)])
        keys = [k for k in _split_top(base[r_at["ORDER BY"][1]:o_end])
                if re.sub(r"(?i)\s+(ASC|DESC)\s*$", "", k.strip()).lower() not in gone]
        base = base[:r_at["ORDER BY"][1]] + ",".join(keys).rstrip() + (" " if o_end < len(base) else "") + base[o_end:]
        rest = base[len("SELECT 1 FROM t "):]
    out += rest
    # A top-N limit of the old grouping means nothing per day.
    out = re.sub(r"(?i)\s+LIMIT\s+\d+\s*$", "", out.strip()) if not re.search(r"(?i)\bLIMIT\b", old) else out
    return shorthand.expand(" ".join(out.split()))


_SHOWN_AS = {"volume": ("sum(c2s_byte_num + s2c_byte_num)", "data_gb"), "upload": ("sum(c2s_byte_num)", "upload_gb"),
             "download": ("sum(s2c_byte_num)", "download_gb")}


def fix_shown_named_measure(question: str, sql: str) -> str | None:
    """'Top 3 app categories by data volume' ranked by all data but showing a download column nobody asked for
    (2026-12-03, c15i): the column shown is the measure the question names."""
    q = (question or "").lower()
    asked = {k for k, rx in _BY_MEASURE if rx.search(q)}
    if len(asked) != 1:
        return None
    want = asked.pop()
    if want not in _SHOWN_AS:
        return None
    s = sql or ""
    if len(re.findall(r"(?i)\bSELECT\b", s)) != 1:
        return None
    at = tune._top_level(s)
    if not at or "SELECT" not in at or "FROM" not in at:
        return None
    items = _split_top(s[at["SELECT"][1]:at["FROM"][0]])
    kinds = [_key_kind(re.sub(r"(?is)\s+AS\s+\w+\s*$", "", i)) for i in items]
    if want in kinds:
        return None
    other = [n for n, k in enumerate(kinds) if k in _SHOWN_AS and k != want and k not in q
             and not (k == "volume" and re.search(r"\b(data|volume|usage|gb|mb)\b", q))]
    if len(other) != 1:
        return None
    expr, name = _SHOWN_AS[want]
    items[other[0]] = f" round({expr} / 1e9, 2) AS {name}"
    head = ",".join(i if i.startswith((" ", "\n")) else " " + i for i in items).rstrip()
    return s[:at["SELECT"][1]] + head + "\n" + s[at["FROM"][0]:]


_SERVER_PLACE_ASKED = re.compile(r"servers?\s+(located|hosted|based|sitting|placed)|(located|hosted)\s+(in|at|outside)|"
                                 r"server\s+(location|country|city|place)|servers?\s+(in|at|outside|abroad|from)\b|"
                                 r"where\s+(are|is)\s+the\s+servers?|abroad|(pakistani|local|domestic|international|foreign|"
                                 r"overseas|\w+an|\w+ese|\w+-based)\s+servers?")


def fix_unasked_server_location(question: str, sql: str) -> str | None:
    """A server_location filter nobody asked for: 'server ports in Hyderabad' got IN_CITY('Hyderabad') AND
    server_location = 'Hyderabad Pakistan' (empty), or endsWith(server_location, 'Pakistan') (2026-12-03)."""
    q = re.sub(r"server[\s_-]+(ports?|ips?|names?|address\w*)", r"\1", (question or "").lower())
    if _SERVER_PLACE_ASKED.search(q):
        return None
    s = sql or ""
    cond = (r"(?:endsWith\(\s*server_location\s*,\s*'[^']*'\s*\)|server_location\s*(?:=|!=|LIKE|ILIKE)\s*'[^']*'|"
            r"server_location\s+(?:NOT\s+)?IN\s*\([^()]*\))")
    if not re.search(cond, s, re.I):
        return None
    new = re.sub(rf"(?i)\s+AND\s+{cond}", "", s)
    new = re.sub(rf"(?i)(\bWHERE\s+){cond}\s+AND\s+", r"\1", new)
    return new if new != s else None


def fix_near_excludes_the_person(question: str, sql: str) -> str | None:
    """'5 users near the third one' limited to that person (subscriber_id IN ('139053upf')): the answer was the person
    alone (2026-12-03). Everyone else is searched."""
    if not re.search(r"(?i)\b(near\w*|closest|around|close to|nearby|paas)\b", question or ""):
        return None
    s = sql or ""
    c = shorthand.compress(s)
    who = re.findall(r"KM_FROM\('([^',]+)'\)", c)
    if not who:
        return None
    w = re.escape(who[0])
    # The person alone (subscriber_id = '...' or IN ('...'), one stored form; 2026-12-03).
    new = re.sub(rf"(?i)\bsubscriber_id\s+IN\s*\(([^()]*'{w}'[^()]*)\)",
                 lambda m: f"subscriber_id NOT IN ({m.group(1)}) AND IDENTIFIED", c)
    new = re.sub(rf"(?i)\bsubscriber_id\s*=\s*'{w}'(?!\s*\))", f"subscriber_id != '{who[0]}' AND IDENTIFIED", new)
    if new == c:
        return None
    return shorthand.expand(new)


def fix_hours_of_activity(question: str, sql: str) -> str | None:
    """'At which hours was the first one active, all apps, connections per hour' came back per calendar hour AND per
    app (2026-12-03). 'All apps' means no app filter, not one row per app; 'at which hours' means the hour of the day."""
    q = (question or "").lower()
    c = shorthand.compress(sql or "")
    new = c
    if re.search(r"\b(at\s+)?(which|what)\s+hours?\b|hours?\s+of\s+the\s+day", q) and not re.search(
            r"each day|per day|by day|daily|date|timeline|hour by hour|over the days", q):
        new = re.sub(r"toStartOfHour\(\s*LOCAL_TIME\s*\)", "HOUR", new)
    if re.search(r"\ball (the )?apps\b|\bany app\b|\bevery app\b", q) and not re.search(
            r"(per|each|by|which|what|every)\s+apps?\b|apps?[\s-]wise|for each app|breakdown|split", q):
        at = tune._top_level(new)
        if at and "GROUP BY" in at and "SELECT" in at:
            m = re.search(r"(?:APP_NAME|app_label)\s+AS\s+(\w+)\s*,\s*", new[at["SELECT"][1]:at["FROM"][0]])
            if m and (end := at.get("GROUP BY")):
                alias = m.group(1)
                head = new[:at["SELECT"][1]] + new[at["SELECT"][1]:at["FROM"][0]].replace(m.group(0), "", 1)
                rest = new[at["FROM"][0]:]
                rest = re.sub(rf"(?i)(GROUP BY\s+[^\n]*?),\s*{alias}\b", r"\1", rest)
                rest = re.sub(rf"(?i)(GROUP BY\s+){alias}\s*,\s*", r"\1", rest)
                new = head + rest
    return shorthand.expand(new) if new != c else None


def fix_family_names_in_filter(sql: str) -> str | None:
    """app_label IN ('TikTok', 'YouTube', 'WhatsApp') written with the names shown in an answer: YouTube and WhatsApp
    are no stored labels, so 3 of 5 apps came back (2026-12-03). Each shown name becomes its stored labels."""
    s = sql or ""
    shown = concepts.app_families()

    def widen(m):
        values = re.findall(r"'((?:[^'\\]|\\.)*)'", m.group(2))
        if not any(v in shown and v not in shown[v] for v in values):  # a shown name that is no stored label
            return m.group(0)
        out = context._stored_values("app_label", values)
        return f"app_label {m.group(1) or ''}IN (" + ", ".join("'" + v.replace("'", "\\'") + "'" for v in out) + ")"

    new = re.sub(r"(?i)\bapp_label\s+(NOT\s+)?IN\s*\(([^()]*)\)", widen, s)
    def widen_one(m):
        v = m.group(1)
        if v not in shown or v in shown[v]:
            return m.group(0)
        return "app_label IN (" + ", ".join("'" + x.replace("'", "\\'") + "'" for x in shown[v]) + ")"

    new = re.sub(r"(?i)\bapp_label\s*=\s*'((?:[^'\\]|\\.)*)'", widen_one, new)
    return new if new != s else None


def fix_written_dates(question: str, sql: str) -> str | None:
    """The question says 'on 9 Nov 2026' and the SQL reads 8 Nov (2026-12-03, after 'yesterday instead'): the
    period check only knew words like 'yesterday', so written dates went unchecked. The SQL takes the written dates
    when the question has one period and the SQL one DAYS(...)."""
    q = question or ""
    if re.search(r"(?i)\b(compar\w*|vs\.?|versus|before|previous|prior|earlier|change|growth|against|and the week|"
                 r"each of|separately|since|after|onwards?|until|till|up to|upto|through|starting|beginning|week of|"
                 r"first|last \d+|past \d+)\b", q):
        return None
    c = shorthand.compress(sql or "")
    days = re.findall(r"DAYS\('(\d{4}-\d\d-\d\d)'(?:,\s*'(\d{4}-\d\d-\d\d)')?\)", c)
    if len(days) != 1 or len(re.findall(r"\d{4}-\d\d-\d\d", c)) != len([d for d in days[0] if d]):
        return None
    from datetime import date
    have = (date.fromisoformat(days[0][0]), date.fromisoformat(days[0][1] or days[0][0]))
    want = dialogue.written_dates(q, have[1].year)
    if not want or tuple(want) == have or want[0] > want[1]:
        return None
    new = f"DAYS('{want[0].isoformat()}')" if want[0] == want[1] else f"DAYS('{want[0].isoformat()}', '{want[1].isoformat()}')"
    return shorthand.expand(re.sub(r"DAYS\('\d{4}-\d\d-\d\d'(?:,\s*'\d{4}-\d\d-\d\d')?\)", new, c, count=1))


def fix_sum_over_groups(question: str, sql: str) -> str | None:
    """'Quetta and Faisalabad, each city separately' answered as SELECT sum(x) FROM (... GROUP BY city): one total of
    both (2026-12-03). The grouped rows are the answer."""
    q = (question or "").lower()
    if not re.search(r"separately|each (city|one|app|isp)|per (city|app|isp)|side by side|compare|comparison|\bvs\b|versus", q):
        return None
    s = (sql or "").strip().rstrip(";")
    m = re.fullmatch(r"(?is)\s*SELECT\s+(.*?)\s+FROM\s*\((.*)\)\s*(?:AS\s+\w+\s*)?", s)
    if not m or not all(re.fullmatch(r"(?is)\s*sum\(\s*\w+\s*\)(\s+AS\s+\w+)?\s*", i) for i in _split_top(m.group(1))):
        return None
    inner = m.group(2).strip()
    at = tune._top_level(inner)
    if not at or "GROUP BY" not in at:
        return None
    return inner


def fix_extra_series(question: str, sql: str) -> str | None:
    """Grouped by day AND hour when the question asks for one of them: the other is dropped. 2026-12-02: 'per hour of
    the day' came back as day x hour rows, copied from the answer before."""
    q = (question or "").lower()
    hour = bool(dialogue._HOUR_SERIES.search(q) or "hour of the day" in q)
    day = bool(dialogue._DAY_SERIES.search(q))
    if hour == day:
        return None
    # Only a breakdown the question never mentions: "peak hour per day" keeps both, "which day" keeps the day.
    if day and re.search(r"(?<![a-z])(hours?|hourly|ghant\w*)(?![a-z])", q):
        return None
    if hour and re.search(r"(?<![a-z])(which|what|busiest|peak|top|best|worst|highest|lowest)\s+(day|date)s?(?![a-z])", q):
        return None
    c = shorthand.compress(sql or "")
    at = tune._top_level(c)
    if not at or "GROUP BY" not in at or "SELECT" not in at:
        return None
    drop = "DAY" if hour else "HOUR"
    want = "HOUR" if hour else "DAY"
    head_txt = c[at["SELECT"][1]:at["FROM"][0]]
    m = re.search(rf"(?<![\w(]){drop}\s+AS\s+(\w+)\s*,\s*", head_txt)
    keep = re.search(rf"(?<![\w(]){want}\s+AS\s+\w+", head_txt)
    only = re.search(rf"(?<![\w(]){drop}\s+AS\s+(\w+)", head_txt)
    if only and not keep:
        # Grouped only by the other one ('per day' answered per hour, 2026-12-03): swap it, alias included.
        old_alias = only.group(1)
        alias = "hour_of_day" if hour else "day"
        group = c[at["GROUP BY"][1]:].split("ORDER BY")[0].split("LIMIT")[0]
        if [g.strip() for g in group.split(",")] not in ([old_alias], [drop]):
            return None
        new = c[:at["SELECT"][1]] + head_txt.replace(only.group(0), f"{want} AS {alias}", 1) + c[at["FROM"][0]:]
        new = re.sub(rf"(?i)(GROUP BY|ORDER BY)(\s+){old_alias}\b", rf"\1\2{alias}", new)
        out = shorthand.expand(new)
        return out if out != sql else None
    if not m or not keep:
        return None
    alias = m.group(1)
    head = c[:at["SELECT"][1]] + c[at["SELECT"][1]:at["FROM"][0]].replace(m.group(0), "", 1)
    rest = c[at["FROM"][0]:]
    rest = re.sub(rf"(?i)(GROUP BY|ORDER BY)(\s+)(?:{alias}|{drop})\s*,\s*", r"\1\2", rest)
    rest = re.sub(rf"(?i),\s*(?:{alias}|{drop})\b(?!\s*\()", "", rest)
    new = shorthand.expand(head + rest)
    return new if new != sql else None


def fix_stale_empty_filter(sql: str) -> str | None:
    """client_asn != '' belongs to a ranking of ISPs; carried into the next ranking (areas) it drops records
    (2026-12-02: the area order changed). Removed when the column is used nowhere else in the query."""
    s = sql or ""
    new = s
    for col in ("client_asn", "requested_server", "server_asn", "server_location", "app_category"):
        cond = rf"{col}\s*!=\s*''"
        if not re.search(cond, new):
            continue
        if len(re.findall(rf"\b{col}\b", new)) != len(re.findall(cond, new)):
            continue
        new = re.sub(rf"(?i)\bAND\s+{cond}\s*", "", new)
        new = re.sub(rf"(?i){cond}\s+AND\s+", "", new)
    return new if new != s else None


def fix_show_sort_direction(sql: str) -> str | None:
    """Ranked by download (or upload) but only the total volume is shown: the person cannot see why the rows come in
    that order (2026-12-02: 'top 10 apps by download' showed volume_gb only). The sorted measure is added."""
    s = sql or ""
    at = tune._top_level(s)
    if not at or "ORDER BY" not in at or "SELECT" not in at or "FROM" not in at:
        return None
    end = min([at[c][0] for c in ("LIMIT", "SETTINGS") if c in at and at[c][0] > at["ORDER BY"][0]] or [len(s)])
    first = (_split_top(s[at["ORDER BY"][1]:end]) or [""])[0]
    m = re.match(r"(?is)\s*\(?\s*sum\(\s*(c2s_byte_num|s2c_byte_num)\s*\)", first)
    if not m:
        return None
    side = m.group(1)
    head = s[at["SELECT"][1]:at["FROM"][0]]
    if re.search(rf"(?i)sum\(\s*{side}\s*\)", head):
        return None
    unit, div = ("mb", "1e6") if re.search(r"(?i)/\s*1e6|_mb\b", head) else ("gb", "1e9")
    word = "download" if side == "s2c_byte_num" else "upload"
    items = _split_top(head)
    col = f" round(sum({side}) / {div}, 2) AS {word}_{unit}"
    items.insert(1 if len(items) > 1 else len(items), col)
    return s[:at["SELECT"][1]] + ",".join(items).rstrip() + "\n" + s[at["FROM"][0]:]


_GROUPABLE = ("client_asn", "requested_server", "loc", "server_asn", "server_location", "app_category")


def fix_empty_group(sql: str) -> str | None:
    """A ranking with an empty ('') group: leave records with no value out of the grouped column."""
    s = sql or ""
    m = re.search(r"(?is)\bGROUP\s+BY\b(.*?)(?=\bHAVING\b|\bORDER\s+BY\b|\bLIMIT\b|$)", s)
    if not m or len(re.findall(r"(?i)\bSELECT\b", s)) != 1 or not re.search(r"(?i)\bWHERE\b", s):
        return None
    key = _split_top(m.group(1))[0].strip()
    head = re.split(r"(?i)\bFROM\b", s, maxsplit=1)[0]
    alias = re.search(rf"(?is)([^,]*?)\s+AS\s+{re.escape(key)}\b", head)
    expr = alias.group(1) if alias else key
    cols = [c for c in _GROUPABLE if re.search(rf"(?<![\w.]){c}(?![\w])", expr)]
    if len(cols) != 1 or re.search(rf"(?i){cols[0]}\s*(!=|<>)\s*''", s):
        return None
    return re.sub(r"(?i)\bWHERE\b", f"WHERE {cols[0]} != '' AND", s, count=1)


_PCT_COLUMN = re.compile(r"(?i)(pct|percent|percentage|share)")


def impossible_share(question: str, result) -> str | None:
    """A percentage above 100 (or below 0) cannot be right: the SQL divided different things, usually connections by
    people. Bench 2026-11-26: 'what percentage of Jazz users in Lahore used TikTok' came back as 1,954%."""
    if result is None or not result.rows:
        return None
    asks_pct = bool(_SHARE_WORDS.search((question or "").lower()))
    for i, c in enumerate(result.columns):
        if not (_PCT_COLUMN.search(c["name"]) or (asks_pct and len(result.columns) == 1)):
            continue
        vals = [r[i] for r in result.rows if isinstance(r[i], (int, float)) and not isinstance(r[i], bool)]
        if vals and (max(vals) > 100.5 or min(vals) < -0.5):
            return (f"Not accepted yet: {c['name']} is {max(vals):,} - a percentage cannot be above 100, so the SQL "
                    "divides two different things (for example connections by people). A share of PEOPLE is 100 * "
                    "uniqExactIf(subscriber_id, position(subscriber_id, '_') = 0 AND <condition>) / "
                    "uniqExactIf(subscriber_id, position(subscriber_id, '_') = 0); a share of traffic is 100 * "
                    "sumIf(c2s_byte_num + s2c_byte_num, <condition>) / sum(c2s_byte_num + s2c_byte_num). Keep the "
                    "whole (period, place, ISP) in WHERE. Test, and submit again.")
    return None


_UNKNOWN_CITY_Q = re.compile(r"(?i)unknown (city|location|place)|city (is )?(unknown|not known)|no (known )?city|"
                             r"without a city|only the country")


def fix_country_as_city(question: str, sql: str) -> str | None:
    """'in Pakistan' means the whole country, but client_location = 'Pakistan' is the value for records whose city is
    unknown. Bench 2026-11-26: 'top 10 apps in pakistan' was 11 times too small."""
    s = sql or ""
    # the city written with client_location or read from loc (its last part)
    cond = (r"(?:client_location\s*(?:=\s*'Pakistan'|IN\s*\(\s*'Pakistan'\s*\))"
            r"|endsWith\(\s*loc\s*,\s*', Pakistan'\s*\)"
            r"|splitByString\(\s*', '\s*,\s*loc\s*\)\[-1\]\s*(?:=\s*'Pakistan'|IN\s*\(\s*'Pakistan'\s*\)))")
    if _UNKNOWN_CITY_Q.search(question or "") or not re.search(rf"(?i){cond}", s):
        return None
    new = re.sub(rf"(?i)\s+AND\s+{cond}", "", s)
    new = re.sub(rf"(?i)\bWHERE\s+{cond}\s+AND\b", "WHERE", new)
    return new if new != s else None


def _call_spans(text: str, names: tuple[str, ...]):
    """(start, end, name, args) of each top-level-or-nested call to one of `names`, brackets balanced."""
    for m in re.finditer(rf"(?i)(?<![\w.])({'|'.join(names)})\s*\(", text):
        depth, i = 1, m.end()
        while i < len(text) and depth:
            depth += {"(": 1, ")": -1}.get(text[i], 0)
            i += 1
        if depth == 0:
            yield m.start(), i, m.group(1), text[m.end():i - 1]


_PACKET_WORDS = re.compile(r"(?<![a-z])(packets?|pkts?)(?![a-z])")
_PKT_EXPR = re.compile(r"(?is)^[\s()+]*(c2s_pkt_num|s2c_pkt_num)([\s()+]*(c2s_pkt_num|s2c_pkt_num))?[\s()]*$")


def fix_packets_as_connections(question: str, sql: str) -> str | None:
    """'Connections' answered with a sum of packets: a connection is one record, so count records. Bench 2026-11-27
    (user report): 'average connections per user in Lahore in the last 7 days' gave 298,120 (packets per user), and
    the second query made the same mistake."""
    q = (question or "").lower()
    s = sql or ""
    if not _ASK_CONNECTIONS.search(q) or _PACKET_WORDS.search(q) or "pkt_num" not in s.lower():
        return None
    out, last = [], 0
    for start, end, name, args in _call_spans(s, ("sum", "sumIf")):
        if start < last:
            continue
        parts = _split_top(args)
        if name.lower() == "sum" and len(parts) == 1 and _PKT_EXPR.match(parts[0]):
            new = "count()"
        elif name.lower() == "sumif" and len(parts) == 2 and _PKT_EXPR.match(parts[0]):
            new = f"countIf({parts[1].strip()})"
        else:
            continue
        out.append(s[last:start] + new)
        last = end
    if not out:
        return None
    new_sql = "".join(out) + s[last:]
    return None if "pkt_num" in new_sql.lower() else new_sql


def packets_as_connections(question: str, sql: str) -> str | None:
    q = (question or "").lower()
    if not _ASK_CONNECTIONS.search(q) or _PACKET_WORDS.search(q) or "pkt_num" not in (sql or "").lower():
        return None
    return ("Not accepted yet: the question asks about CONNECTIONS, but the SQL uses packet counts (c2s_pkt_num / "
            "s2c_pkt_num). Every record is one connection: count them with count() or countIf(<condition>) (per user: "
            "countIf(position(subscriber_id, '_') = 0) / uniqExactIf(subscriber_id, position(subscriber_id, '_') = 0)). "
            "Use packets only when the question says packets. Test, and submit again.")


_ID_COND = "position(subscriber_id, '_') = 0"
_USERS_DIVISOR = re.compile(r"(?is)^\s*(/\s*\(?\s*[\d.]+(e\d+)?\s*\)?\s*)*/\s*\(?\s*uniqExactIf\s*\(\s*subscriber_id\s*,\s*"
                            r"position\s*\(\s*subscriber_id\s*,\s*'_'\s*\)\s*=\s*0")


def fix_per_user_numerator(question: str, sql: str) -> str | None:
    """'Average connections / data / time per user': the total must count identified people's records only, because
    the divisor counts identified people only. count() / users also counts the ip_port records (about half of all
    rows), which belong to nobody in the divisor. Bench 2026-11-26: 441.86 connections per user instead of 209.22."""
    q = (question or "").lower()
    s = sql or ""
    if not (_AVERAGE.search(q) or _PER_PERSON.search(q)) or _PER_CONNECTION.search(q):
        return None
    if len(re.findall(r"(?i)\bSELECT\b", s)) != 1:
        return None
    head_end = re.search(r"(?i)\bFROM\b", s)
    if not head_end:
        return None
    head = s[:head_end.start()]
    where = re.split(r"(?i)\bGROUP\s+BY\b|\bORDER\s+BY\b|\bHAVING\b", re.split(r"(?i)\bWHERE\b", s, maxsplit=1)[-1])[0]
    if _IDENTIFIED.search(where):
        return None
    out, last = [], 0
    for start, end, name, args in _call_spans(head, ("count", "countIf", "sum", "sumIf")):
        if start < last or not _USERS_DIVISOR.match(head[end:]) or _IDENTIFIED.search(args):
            continue
        n = name.lower()
        if n == "count":
            if args.strip() and args.strip() != "*":
                continue
            new = f"countIf({_ID_COND})"
        elif n == "countif":
            new = f"countIf(({args.strip()}) AND {_ID_COND})"
        elif n == "sum":
            new = f"sumIf({args.strip()}, {_ID_COND})"
        else:
            parts = _split_top(args)
            if len(parts) != 2:
                continue
            new = f"sumIf({parts[0].strip()}, ({parts[1].strip()}) AND {_ID_COND})"
        out.append(head[last:start] + new)
        last = end
    if not out:
        return None
    return "".join(out) + head[last:] + s[head_end.start():]


# "What percentage of Jazz users in Lahore used TikTok": a share of PEOPLE. Bench 2026-11-26: TikTok's share of the
# data (11.75%) came back instead of the share of people (100%), and the second query made the same mistake.
_PEOPLE_SHARE_Q = re.compile(r"(?<![a-z])(percent(age)?|share|proportion|fraction|portion|%)\s+of\s+(the\s+|all\s+)?"
                             r"(\w+\s+){0,3}?(users|people|subscribers|customers|persons)(?![a-z])"
                             # "Out of all subscribers in Sialkot, what % used ChatGPT?" (2026-12-02)
                             r"|(?<![a-z])(out of|of all|among)\s+(the\s+|all\s+)?(\w+\s+){0,2}?(users|people|subscribers|customers)"
                             r"\b[^?]*?(what|which)\s+(%|percent(age)?|share|proportion|fraction)")
_TRAFFIC_SHARE_Q = re.compile(r"(?<![a-z])(data|traffic|volume|bandwidth|usage|connections?|sessions?|bytes|gb|mb|"
                              r"time|duration|minutes|hours)(?![a-z])")
_BYTES = "c2s_byte_num + s2c_byte_num"


_ROW_SUM_SHARE = re.compile(r"(?is)sumIf\(\s*([^,()]*\([^()]*\)[^,()]*|[^,()]+)\s*,\s*([^()]*\([^()]*\)[^()]*|[^()]+)\)\s*/\s*sum\(\s*([^()]*\([^()]*\)[^()]*|[^()]+)\)")


def people_share_as_rows(question: str, sql: str) -> str | None:
    """'What % of people used ChatGPT' written as sumIf(<condition>, ...) / sum(<condition>): a sum of 0/1 conditions
    counts records, not people (2026-12-02: 0.87% instead of 83%)."""
    q = (question or "").lower()
    if not _PEOPLE_SHARE_Q.search(q) or _TRAFFIC_SHARE_Q.search(q):
        return None
    head = re.split(r"(?i)\bFROM\b", sql or "", maxsplit=1)[0]
    # A people count WITH the condition in the numerator is right; a people count only in the denominator is not
    # (2026-12-02: sumIf(1, <Snapchat>) / users = 1,387%).
    if re.search(r"(?i)uniqExactIf\(\s*subscriber_id\s*,[^/]*\bAND\b", head) or "byte_num" in head:
        return None
    if not re.search(r"(?i)sumIf\s*\(|countIf\s*\(", head):
        return None
    return ("Not accepted yet: the question asks what share of PEOPLE did something. A sum or count over records counts "
            "connections. Use: round(100 * uniqExactIf(subscriber_id, position(subscriber_id, '_') = 0 AND <the app's or "
            "condition's filter>) / uniqExactIf(subscriber_id, position(subscriber_id, '_') = 0), 2) AS share_pct, with "
            "only the period and place in WHERE. Test, and submit again.")


def fix_people_share(question: str, sql: str) -> str | None:
    """A share of people answered as a share of data or connections: rewrite the ratio as identified people with the
    condition / identified people."""
    q = (question or "").lower()
    s = sql or ""
    if not _PEOPLE_SHARE_Q.search(q) or _TRAFFIC_SHARE_Q.search(q):
        return None
    if len(re.findall(r"(?i)\bSELECT\b", s)) != 1:
        return None
    head_end = re.search(r"(?i)\bFROM\b", s)
    if not head_end:
        return None
    head = s[:head_end.start()]
    if re.search(r"(?i)uniq\w*\s*\(", head):
        return None
    people = f"uniqExactIf(subscriber_id, {_ID_COND})"
    for start, end, name, args in _call_spans(head, ("sumIf", "countIf")):
        parts = _split_top(args)
        if name.lower() == "sumif":
            if len(parts) != 2:
                continue
            cond = parts[1].strip()
            whole = r"sum\s*\(\s*\(?\s*c2s_byte_num\s*\+\s*s2c_byte_num\s*\)?\s*\)"
        else:
            if len(parts) != 1:
                continue
            cond = parts[0].strip()
            whole = r"count\s*\(\s*\*?\s*\)"
        m = re.match(rf"(?is)\s*\)?\s*(\*\s*100(\.0)?\s*)?/\s*\(?\s*{whole}\s*\)?", head[end:])
        if not m:
            continue
        new_head = (head[:start] + f"uniqExactIf(subscriber_id, {_ID_COND} AND ({cond}))" + head[end:end + m.start()]
                    + re.sub(rf"(?is){whole}", people, head[end + m.start():end + m.end()], count=1)
                    + head[end + m.end():])
        return new_head + s[head_end.start():]
    return None


def people_share_not_people(question: str, sql: str) -> str | None:
    """Feedback when fix_people_share could not rewrite the SQL itself."""
    q = (question or "").lower()
    if not _PEOPLE_SHARE_Q.search(q) or _TRAFFIC_SHARE_Q.search(q):
        return None
    head = re.split(r"(?i)\bFROM\b", sql or "", maxsplit=1)[0]
    if re.search(r"(?i)uniq\w*\s*\(", head) or not re.search(r"(?i)\b(sum|sumIf|count|countIf)\s*\(", head):
        return None
    return ("Not accepted yet: the question asks what share of PEOPLE did something, but the SQL divides data or "
            "connections. Count people: round(100 * uniqExactIf(subscriber_id, position(subscriber_id, '_') = 0 AND "
            "<condition>) / uniqExactIf(subscriber_id, position(subscriber_id, '_') = 0), 2) AS share_pct, with the "
            "whole (period, place, ISP) in WHERE and the condition (the app) only inside the first uniqExactIf. "
            "Test, and submit again.")


_ONE_ENDING = re.compile(r"(?<!OR )(?<!\()\bendsWith\(\s*loc\s*,\s*', ((?:[^'\\]|\\.)+?) Pakistan'\s*\)(?!\s*OR\s+endsWith)", re.I)


def fix_city_endings(sql: str) -> str | None:
    """A city filter the AI wrote by hand gets the team's form: with or without ' Pakistan' at the end."""
    s = sql or ""
    new = _ONE_ENDING.sub(lambda m: concepts.city_filter(f"{m.group(1)} Pakistan"), s)
    return new if new != s else None


_FOREIGN_WORDS = re.compile(r"(?<![a-z])(foreign|abroad|outside pakistan|other countries|countries|country|international|"
                            r"world|overseas|afghanistan|india|china|united states|usa|uae|dubai|kabul|singapore)(?![a-z])")


def fix_city_ranking(question: str, sql: str) -> str | None:
    """A ranking of cities is of Pakistani cities unless the question is about other countries (2026-12-02: Los Angeles
    and Beijing in 'which 5 cities'). A ranking by an average per person leaves out places with fewer than 100 people,
    where one or two heavy users decide the average (Malakwal: 120.9 MB per user)."""
    s = sql or ""
    if _FOREIGN_WORDS.search((question or "").lower()):
        return None
    at = tune._top_level(s)
    if not at or "GROUP BY" not in at or "WHERE" not in at:
        return None
    end_group = min([at[c][0] for c in ("HAVING", "ORDER BY", "LIMIT") if c in at] or [len(s)])
    group = s[at["GROUP BY"][1]:end_group]
    head = s[at["SELECT"][1]:at["FROM"][0]]
    alias = re.search(r"(?is)splitByString\(\s*', '\s*,\s*loc\s*\)\[-1\]\s*\)?(?:\s*,\s*' Pakistan'\s*,\s*''\s*\))?\s+AS\s+(\w+)", head)
    if "splitByString(', ', loc)[-1]" not in group and not (alias and re.search(rf"(?<![\w.]){alias.group(1)}(?!\w)", group)):
        return None
    where = s[at["WHERE"][1]:at["GROUP BY"][0]]
    new = s
    if not re.search(r"(?i)endsWith\(\s*loc\s*,\s*' Pakistan'\s*\)|endsWith\(\s*splitByString[^)]*\)\[-1\]\s*,\s*'Pakistan'", where):
        new = new[:at["GROUP BY"][0]].rstrip() + "\n  AND endsWith(loc, ' Pakistan')\n" + new[at["GROUP BY"][0]:]
    if not re.search(r"(?i)NOT\s+IN\s*\(\s*'Pakistan'", s):
        # 'Pakistan' alone is an unknown city and 'Punjab Pakistan' a province only: not cities (2026-12-02: 46 'cities')
        at1 = tune._top_level(new)
        new = (new[:at1["GROUP BY"][0]].rstrip() + f"\n  AND {concepts.LOC_CITY} NOT IN ('Pakistan', 'Punjab Pakistan', "
               "'Sindh Pakistan', 'Khyber Pakhtunkhwa Pakistan', 'Balochistan Pakistan')\n" + new[at1["GROUP BY"][0]:])
    at2 = tune._top_level(new)
    order = new[at2["ORDER BY"][1]:at2["LIMIT"][0] if "LIMIT" in at2 else len(new)] if "ORDER BY" in at2 else ""
    per_person = re.search(r"(?i)/\s*(uniqExactIf\(\s*subscriber_id|users\b)|\bavg\w*\(|per_user", order + " " + head)
    enough = "uniqExactIf(subscriber_id, position(subscriber_id, '_') = 0) >= 100"
    if per_person and "ORDER BY" in at2:
        having = new[at2["HAVING"][1]:at2["ORDER BY"][0]] if "HAVING" in at2 else ""
        if enough not in having and not re.search(r"(?i)(\busers\b|\)\s*\))\s*>=?\s*\d", having):
            if "HAVING" in at2:  # the AI's own HAVING (2026-12-02: leaving out 'Pakistan'): the minimum is added to it
                new = new[:at2["ORDER BY"][0]].rstrip() + f" AND {enough}\n" + new[at2["ORDER BY"][0]:]
            else:
                new = new[:at2["ORDER BY"][0]].rstrip() + f"\nHAVING {enough}\n" + new[at2["ORDER BY"][0]:]
    return new if new != s else None


def fix_location_column(sql: str) -> str | None:
    """Team decision 2026-11-27: location always comes from loc, never client_location. The city is the last part of
    loc ('House 443, Street 35, Town Ward, Lahore Pakistan' -> 'Lahore Pakistan'); records without loc
    (unidentified traffic) have no place. Rewrites whatever the AI wrote with client_location."""
    s = sql or ""
    if "client_location" not in s.lower():
        return None
    city = concepts.LOC_CITY
    lit = r"'((?:[^'\\]|\\.)*)'"
    new = re.sub(rf"(?i)\bclient_location\s*(?:=|==)\s*{lit}",
                 lambda m: concepts.city_filter(m.group(1)) if m.group(1) else "loc = ''", s)
    new = re.sub(rf"(?i)\bclient_location\s*(?:!=|<>)\s*{lit}",
                 lambda m: f"NOT {concepts.city_filter(m.group(1))}" if m.group(1) else "loc != ''", new)
    new = re.sub(r"(?i)\bclient_location\s+NOT\s+IN\s*\(", f"loc != '' AND {city} NOT IN (", new)
    # a bare city column in a select list gets a readable name
    new = re.sub(r"(?i)(\bSELECT\s+(?:DISTINCT\s+)?|,\s*)client_location(\s*(?:,|\bFROM\b))", rf"\1{city} AS city\2", new)
    new = re.sub(r"(?i)(?<![\w.])client_location(?![\w])", city, new)
    return new if new != s else None


def fix_background_excluded(sql: str, question: str = "") -> str | None:
    """An app ranking whose top rows are background labels: add app_label NOT IN (background labels). Only for one
    plain SELECT grouped by app (not websites, where unlabelled sites are named another way)."""
    s = sql or ""
    if _INCLUDE_BACKGROUND.search((question or "").lower()) or len(re.findall(r"(?i)\bSELECT\b", s)) != 1:
        return None
    if "requested_server" in s or not re.search(r"(?i)app_label", s) or not re.search(r"(?i)\bWHERE\b", s):
        return None
    if re.search(r"(?is)app_label\s+NOT\s+IN\s*\(\s*'SSL'", s):
        return None
    return re.sub(r"(?i)\bWHERE\b", f"WHERE app_label NOT IN {_background_list_sql()} AND", s, count=1)


def fix_tiebreak(sql: str) -> str | None:
    """Add a second sort key after the only one, so tied rows come in a meaningful order."""
    s = sql or ""
    orders = [m for m in re.finditer(r"(?i)\bORDER\s+BY\b", s) if s[:m.start()].count("(") == s[:m.start()].count(")")]
    if not orders:
        return None
    start = orders[-1].end()
    tail = s[start:]
    end_m = re.search(r"(?i)\bLIMIT\b|\bSETTINGS\b|;", tail)
    clause = tail[:end_m.start()] if end_m else tail
    keys = _split_top(clause)
    if len(keys) != 1:
        return None
    second = "sum(c2s_byte_num + s2c_byte_num) DESC" if _measure_kind(keys[0]) == "connections" else "count() DESC"
    new_clause = clause.rstrip() + f", {second}" + (" " if end_m else "")
    return s[:start] + new_clause + (tail[end_m.start():] if end_m else "")


def fix_negation_inside_filter(sql: str) -> str | None:
    """'Users of A who never used B' written as WHERE <A> ... GROUP BY subscriber_id HAVING countIf(<B>) = 0: inside A's
    records B never occurs, so every user of A is counted (2026-12-02: 1,569 instead of 206; the second query agreed).
    A moves from WHERE to the HAVING: countIf(<A>) > 0 AND countIf(<B>) = 0, over all of each person's records."""
    s = sql or ""
    for sub_m in [None, *re.finditer(r"(?i)\(\s*SELECT\b", s)]:
        start = 0 if sub_m is None else sub_m.start() + 1
        end = len(s) if sub_m is None else _call_end(s, sub_m.start()) - 1
        part = s[start:end]
        at = tune._top_level(part)
        if not at or "WHERE" not in at or "GROUP BY" not in at or "HAVING" not in at:
            continue
        g_end = at["HAVING"][0]
        if part[at["GROUP BY"][1]:g_end].strip().lower() != "subscriber_id":
            continue
        h_end = min([at[c][0] for c in ("ORDER BY", "LIMIT") if c in at] or [len(part)])
        having = part[at["HAVING"][1]:h_end]
        if not re.search(r"(?i)countIf\(\s*app_label\s+(IN\s*\([^()]*\)|=\s*'[^']*')\s*\)\s*=\s*0", having):
            continue
        where = part[at["WHERE"][1]:at["GROUP BY"][0]]
        m = re.search(r"(?i)\s+AND\s+(app_label\s+(?:IN\s*\([^()]*\)|=\s*'[^']*'))|(app_label\s+(?:IN\s*\([^()]*\)|=\s*'[^']*'))\s+AND\s+",
                      where)
        if not m:
            continue
        cond = m.group(1) or m.group(2)
        new_where = where.replace(m.group(0), " " if m.group(1) else "", 1)
        new_part = (part[:at["WHERE"][1]] + new_where + part[at["GROUP BY"][0]:at["HAVING"][1]]
                    + f" countIf({cond}) > 0 AND" + part[at["HAVING"][1]:])
        return s[:start] + new_part + s[end:]
    return None


def fix_per_app_user(question: str, sql: str) -> str | None:
    """'Average data per Instagram user' with Instagram only inside sumIf: the people are everyone. Instagram's filter
    goes to WHERE, so the data and the people are both Instagram's (2026-12-02: 0.36 instead of 0.43 MB)."""
    if not _safe(per_app_user_denominator, question, sql):
        return None
    s = sql or ""
    m = re.search(r"(?is)sumIf\(\s*((?:[^,()]|\([^()]*\))+),\s*(app_label\s+IN\s*\([^()]*\))\s*(AND\s+)?([^()]*(?:\([^()]*\))?[^()]*)?\)", s)
    if not m:
        return None
    cond = m.group(2)
    rest = (m.group(4) or "").strip()
    new_call = f"sumIf({m.group(1).strip()}, {rest})" if rest else f"sum({m.group(1).strip()})"
    new = s.replace(m.group(0), new_call, 1)
    at = tune._top_level(new)
    if not at or "WHERE" not in at:
        return None
    end = min([at[c][0] for c in ("GROUP BY", "HAVING", "ORDER BY", "LIMIT") if c in at] or [len(new)])
    return new[:end].rstrip() + f" AND {cond}" + (" " + new[end:].lstrip() if end < len(new) else "")


def fix_named_unit(question: str, sql: str) -> str | None:
    """'in MB' asked and a column named _mb holds bytes (no division): divide it (2026-12-02: 359,496 'MB')."""
    q = (question or "").lower()
    want = re.search(r"(?<![a-z])(?:in\s+)?(mb|gb|kb|megabytes?|gigabytes?)(?![a-z])", q)
    if not want:
        return None
    unit = {"m": "mb", "g": "gb", "k": "kb"}[want.group(1)[0]]
    div = {"mb": "1e6", "gb": "1e9", "kb": "1e3"}[unit]
    s = sql or ""
    at = tune._top_level(s)
    if not at or "SELECT" not in at or "FROM" not in at:
        return None
    head = s[at["SELECT"][1]:at["FROM"][0]]
    items = _split_top(head)
    changed = False
    for k, item in enumerate(items):
        m = re.fullmatch(r"(?is)(\s*)(.*?)\s+AS\s+(\w+)(\s*)", item)
        if not m or "byte_num" not in m.group(2) or re.search(r"(?i)/\s*(1e[369]|1000+|1024)", m.group(2)):
            continue
        if not re.search(rf"(?i)(^|_){unit}($|_)|per_user|avg|average", m.group(3)):
            continue
        expr = m.group(2)
        r = re.fullmatch(r"(?is)round\((.*),\s*(\d+)\s*\)", expr.strip())
        new = f"round(({r.group(1)}) / {div}, {r.group(2)})" if r else f"round(({expr}) / {div}, 2)"
        items[k] = f"{m.group(1)}{new} AS {m.group(3)}{m.group(4)}"
        changed = True
    if not changed:
        return None
    return s[:at["SELECT"][1]] + " " + ",".join(items).strip() + "\n" + s[at["FROM"][0]:]


def fix_background_outside_app_ranking(question: str, sql: str) -> str | None:
    """Background labels are left out of APP rankings only. Categories, cities, ISPs, hours count all their traffic
    (2026-12-02: Web_Browsing lost SSL's 5 GB in a category ranking)."""
    if _NO_BACKGROUND.search((question or "").lower()):
        return None
    s = sql or ""
    if not re.search(r"(?is)app_label\s+NOT\s+IN\s*\(\s*'SSL'", s):
        return None
    at = tune._top_level(s)
    if not at:
        return None
    if "GROUP BY" not in at:
        # One total ("overall total connections with these filters" after an app ranking) counts all traffic
        # (2026-12-03: 9,737 instead of 15,568). Not when the question is about apps.
        if len(re.findall(r"(?i)\bSELECT\b", s)) != 1 or re.search(r"(?<![a-z])(apps?|applications?)(?![a-z])",
                                                                    (question or "").lower()):
            return None
        return fix_background_included(s, "including background traffic")
    end = min([at[c][0] for c in ("HAVING", "ORDER BY", "LIMIT") if c in at] or [len(s)])
    group = s[at["GROUP BY"][1]:end].lower()
    head = s[at["SELECT"][1]:at["FROM"][0]].lower()
    app_alias = re.findall(r"(?:app_label|multiif\(.*?app_label[^)]*\).*?)\s+as\s+(\w+)", head, re.S)
    if "app_label" in group or any(a in group for a in app_alias) or "subscriber_id" in group:
        return None
    return fix_background_included(s, "including background traffic")


_NO_BACKGROUND = re.compile(r"(?<![a-z])(background|excluding|without ssl|real apps|apps people)(?![a-z])")


def fix_background_included(sql: str, question: str = "") -> str | None:
    """The question asks to INCLUDE background traffic: take the background-label exclusion out of the SQL. Bench
    2026-11-25: the 'Including background traffic' button produced the same excluded ranking again."""
    if not _INCLUDE_BACKGROUND.search((question or "").lower()):
        return None
    generic = set(dictionary.base().get("value_lists", {}).get("generic_labels", {}).get("list", []) or [])
    s = sql or ""

    def drop(m):
        items = re.findall(r"'([^']*)'", m.group(2))
        return "" if items and all(i in generic for i in items) else m.group(0)

    new = re.sub(r"(?is)(\s+AND\s+app_label\s+NOT\s+IN\s*\(([^)]*)\))", drop, s)
    new = re.sub(r"(?is)(\bWHERE\s+app_label\s+NOT\s+IN\s*\(([^)]*)\)\s+AND\b)",
                 lambda m: "WHERE" if drop(m) == "" else m.group(0), new)
    return new if new != s else None


def generic_in_ranking(question: str, sql: str, result) -> str | None:
    if not _RANKING.search(question.lower()) or result is None or not result.rows:
        return None
    if _INCLUDE_BACKGROUND.search(question.lower()):
        return None
    generic = set(dictionary.base().get("value_lists", {}).get("generic_labels", {}).get("list", []))
    names = {c["name"] for c in result.columns}
    if not generic or not ({"app", "app_label"} & names):
        return None
    i = next(k for k, c in enumerate(result.columns) if c["name"] in ("app", "app_label"))
    found = [r[i] for r in result.rows[:5] if r[i] in generic]
    if not found or re.search(r"NOT\s+IN", sql or "", re.I) and all(f"'{g}'" in sql for g in found):
        return None
    for c in concepts.match(question)[:1]:
        if c["hosts"] and "requested_server" in (sql or ""):
            name = c["key"].replace("_", " ")
            return (f"Not accepted yet: the rows named {', '.join(found)} are {name} sites found by requested_server "
                    f"that the classifier left unlabelled. Do not exclude them. Name them in the SELECT with "
                    f"if({concepts.condition(c['key'])}, app_label, 'Other {name} sites') AS app, group by "
                    "that, test, and submit again.")
    return (f"Not accepted yet: the top rows include background traffic ({', '.join(found)}), which is not an app people "
            "choose to use. Exclude the generic labels listed in the data dictionary with app_label NOT IN (...), test, "
            "and submit again. If the question is really about all traffic, submit the same answer again.")


_ASKS_OTHER = re.compile(r"\b(other(?!\s+than)|others|rest|remaining|else|baqi|baki|digar|share|percent|percentage|%)")


_PEOPLE_NEGATION = re.compile(
    r"(?<![a-z])(did ?n[o']t|do ?n[o']t|does ?n[o']t|not|never|without|haven'?t|hasn'?t|no longer|nahi|nhi|na|bina)\s+"
    r"(\w+\s+){0,3}?(use|used|using|open|opened|visit|visited|access|accessed|chala|chalai|chalate|istemal|kiya)(?![a-z])"
    r"|(?<![a-z])(non[- ]?users?|never used|did not use any)(?![a-z])")


def negation_as_row_filter(question: str, sql: str) -> str | None:
    q = (question or "").lower()
    s = sql or ""
    if not _PEOPLE_NEGATION.search(q):
        return None
    if not re.search(r"(app_label|requested_server|app_category|client_asn)\s+NOT\s+(IN|LIKE|ILIKE)|!=\s*'", s, re.I):
        return None
    if re.search(r"HAVING[^;]*(countIf|sumIf)\([^;]*=\s*0", s, re.I) or re.search(r"NOT\s+IN\s*\(\s*SELECT", s, re.I):
        return None
    return ("Not accepted yet: 'did not use X' is about people, so it cannot be a row filter: app_label NOT IN (...) keeps "
            "every person who used anything else. Decide it per subscriber: SELECT count() AS users FROM (SELECT "
            "subscriber_id FROM ... WHERE <period, place> AND position(subscriber_id, '_') = 0 GROUP BY subscriber_id "
            "HAVING countIf(<X's filter>) = 0) (for a list, select subscriber_id from that subquery instead). Test, and "
            "submit again.")


def extra_other_bucket(question: str, result) -> str | None:
    if result is None or not result.rows or _ASKS_OTHER.search(question.lower()):
        return None
    text_cols = [i for i, c in enumerate(result.columns) if "String" in str(c.get("type", "String"))]
    if not any(isinstance(r[i], str) and r[i].strip().lower() in ("other", "others", "rest")
               for r in result.rows for i in text_cols):
        return None
    return ("Not accepted yet: the result has an 'Other' group the question did not ask for. Filter the WHERE clause to "
            "only the apps (or places) the question names, so each row is one of them, test, and submit again. If "
            "the 'Other' group is really needed, submit the same answer again.")


_TECH_CLARIFY = re.compile(r"(?<![a-z])(metric|column|sql|query|syntax|identifier|function|error|failed|not directly available|uniqif|subscriber_id|app_label|client_location|unidentified|identified|records)(?![a-z])")


def app_labels_incomplete(question: str, sql: str) -> str | None:
    s = sql or ""
    cat = concepts.catalogue()
    gaps = []
    calls = concepts.call_labels(question)
    for name in concepts.apps_in(question):
        if name in calls:
            continue
        labels = cat[name]["labels"] if name in cat else concepts.app_names().get(name, [])
        used = [lab for lab in labels if f"'{lab}'" in s]
        if not used or len(used) == len(labels):
            continue
        if re.search(rf"app_label\s+(I?LIKE)\s+'{re.escape(labels[0].split('_')[0])}", s, re.I):
            continue
        gaps.append((name, [lab for lab in labels if lab not in used]))
    if not gaps:
        return None
    return ("Not accepted yet: " + "; ".join(f"{n} also has the labels {', '.join(repr(x) for x in miss)}" for n, miss in gaps)
            + ". An app means all of its labels: add them to the app filter (and to the app's group in multiIf), test, "
              "and submit again.")


def named_app_missing(question: str, sql: str) -> str | None:
    s = (sql or "").lower()
    if not re.search(r"app_label\s*(in\b|=|like\b|ilike\b)", s):
        return None
    missing = [name for name in concepts.apps_in(question) if name not in s]
    if not missing:
        return None
    labels = "; ".join(f"{name}: " + ", ".join(f"'{lab}'" for lab in concepts.app_names()[name]) for name in missing)
    return (f"Not accepted yet: the question names {', '.join(missing)}, but the SQL leaves {'it' if len(missing) == 1 else 'them'} "
            f"out. Their app_labels: {labels}. Include every app the question names (one row per app, grouping an "
            "app's labels under one name with multiIf), test, and submit again.")


_TOGETHER = re.compile(r"(?<![a-z])(combined|together|total|overall|kul|mila ?kar|sum)(?![a-z])")


def cities_merged(question: str, sql: str) -> str | None:
    cities = concepts.cities_in(question)
    s = (sql or "").lower()
    if len(cities) < 2 or _TOGETHER.search(question.lower()) or not all(c.lower() in s for c in cities):
        return None
    select_part = s.split(" from ", 1)[0] if " from " in s else s.split("\nfrom", 1)[0]
    if "client_location" in select_part or "city" in select_part or "loc)[-1]" in select_part:
        return None
    return (f"Not accepted yet: the question asks about {' and '.join(cities)} separately, but the SQL adds them "
            f"together. Add the city as a column (replaceOne({concepts.LOC_CITY}, ' Pakistan', '') AS city) and group by "
            "it, so each city has its own rows, test, and submit again.")


_PERIOD_CLARIFY = re.compile(r"(?<![a-z])(time period|period|time range|date range|timeframe|time frame|which dates|"
                             r"which days|what dates|how many days|which month|which week)(?![a-z])")


def _lazy_clarify(question: str, plan: dict) -> bool:
    msg = (plan.get("message") or "").lower()
    if "no values of" in msg or "try a shorter" in msg or "different spelling" in msg:
        return True
    if _TECH_CLARIFY.search(msg):
        return True
    if "default" in (plan.get("understood") or "").lower():
        return True
    if _PERIOD_CLARIFY.search(msg):
        return True
    if _is_vague(question):
        return True
    places = [e for e in (_safe(catalog.entities, question) or [])
              if e.kind in ("city", "region", "area", "road", "server_country")]
    if not places and re.search(r"(?<![a-z])(city|cities|place|location|area|region|province|karachi|lahore|islamabad)"
                                r"(?![a-z])", msg):
        return True
    city = concepts.city_in(question)
    return bool(city) and city.lower() not in msg


def concept_incomplete(question: str, sql: str) -> str | None:
    if concepts.call_labels(question):
        return None
    cs = concepts.match(question)
    if not cs:
        return None
    c = cs[0]
    left_out = excluded_words(question)
    if left_out & set(c["key"].split("_")) or any(syn in left_out for syn in c["synonyms"]):
        return None
    name = c["key"].replace("_", " ")
    cond = concepts.condition(c["key"])
    if concepts.is_category(c["key"]):
        verdict = _category_concept_check(c, name, cond, sql or "")
        if verdict is not False:
            return verdict
    if len(c["labels"]) < 2 and not c["hosts"]:
        return None
    used = [lab for lab in c["labels"] if f"'{lab}'" in (sql or "")]
    if not used:
        if _LABEL_PATTERN.search(sql or ""):
            return None
        return (f"Not accepted yet: the question is about {name} apps ({c['description']}), but the SQL does not use "
                f"that group. A word in the question is not a value to search for in other columns. Filter with "
                f"{cond}, test, and submit again. If the question really means "
                "something else, submit the same answer again and say why in the explanation.")
    if len(used) == len(c["labels"]):
        if c["hosts"] and "requested_server" not in (sql or ""):
            return (f"Check: {name} also has sites the classifier does not label (they appear as SSL or other apps). "
                    f"Include them: add OR match(requested_server, '{c['hosts']}') to the app filter and name them in "
                    f"the SELECT with if({cond}, app_label, 'Other {name} sites'). "
                    "Test, and submit again.")
        return None
    missing = [lab for lab in c["labels"] if lab not in used]
    shown = ", ".join(missing[:30]) + (f" and {len(missing) - 30} more" if len(missing) > 30 else "")
    return (f"Check: the question is about {name}, which has {len(c['labels'])} app_labels, but "
            f"the SQL uses {len(used)}. Missing: {shown}. Add them unless leaving them out is right for "
            "this question; if it is, submit the same answer again (or confirm it).")


def _category_concept_check(c: dict, name: str, cond: str, sql: str):
    """A kind of app defined by app_category (VPN = Tunneling without SSL and STUN; streaming = the streaming
    categories). The SQL must filter those categories, leave out the excluded labels, and not swap in a typed list
    of labels (which misses every app not in today's list). None = fine."""
    parts = concepts.category_parts(c["key"])
    cats = [cat for cats, _ in parts for cat in cats]
    uses_category = bool(re.search(r"(?i)\bapp_category\b", sql)) and all(f"'{cat}'" in sql for cat in cats)
    if uses_category:
        missing = [x for _, ex in parts for x in ex if not re.search(rf"(?is)app_label\s+NOT\s+IN\s*\([^()]*'{re.escape(x)}'", sql)]
        if missing:
            return (f"Not accepted yet: {name} is {concepts.summary(c['key'])}. The SQL filters the category but keeps "
                    f"{', '.join(missing)}, which {'is a protocol' if len(missing) == 1 else 'are protocols'} on almost "
                    f"every phone, not {name}. Filter with {cond}, test, and submit again.")
        if c["hosts"] and "requested_server" not in sql:
            return (f"Check: {name} also has sites the classifier does not label. Include them: add OR "
                    f"match(requested_server, '{c['hosts']}') to the filter and name them in the SELECT with "
                    f"if({cond}, app_label, 'Other {name} sites'). Test, and submit again.")
        return None
    if _LABEL_PATTERN.search(sql):
        return None
    used = [lab for lab in c["labels"] if f"'{lab}'" in sql]
    if used:
        return (f"Check: {name} is defined by app category ({concepts.summary(c['key'])}), so every app in it counts, "
                f"including ones not in a typed list. Filter with {cond} instead of a list of app_labels, test, and "
                "submit again. If leaving apps out is right for this question, submit the same answer again.")
    return (f"Not accepted yet: the question is about {name} apps ({c['description']}), but the SQL does not use "
            f"that group. A word in the question is not a value to search for in other columns. Filter with {cond}, "
            "test, and submit again. If the question really means something else, submit the same answer again and "
            "say why in the explanation.")


_LABEL_PATTERN = re.compile(r"app_label\s+(NOT\s+)?(I?LIKE)\s|match\(\s*app_label|startsWith\(\s*app_label", re.I)


_WEEKDAYS = [re.compile(rf"(?<![a-z])({w})(?![a-z])") for w in (
    "monday|mon|pir|somwar|somvar", "tuesday|tue|tues|mangal|mangalwar", "wednesday|wed|budh|budhwar",
    "thursday|thu|thurs|jumerat|jumeraat", "friday|fri|jumma|juma|jummah", "saturday|sat|sanichar",
    "sunday|sun|itwar|itwaar|itvar")]


def period_outside_data(sql: str, data_range: dict) -> str | None:
    found = sql_period(sql or "")
    if not found:
        return None
    start, end = found
    try:
        first = data_range["first"][:10]
        last = data_range["last"][:10]
    except (KeyError, TypeError):
        return None
    if start.isoformat() > last or end.isoformat() < first:
        return (f"Not accepted yet: the SQL's dates ({start.isoformat()} to {end.isoformat()}) are outside the data, which "
                f"runs from {first} to {last} (last full day {data_range.get('last_full_day')}). Relative days such as "
                "'last Saturday' or 'yesterday' count back from the last full day of the data, not from today's "
                "calendar date. Use the period from <resolved>, test, and submit again.")
    return None


def question_period(question: str, data_range: dict):
    q = question.lower()
    for rx in (catalog._IP_PORT, catalog._IPV4, catalog._IPV6, catalog._DOMAIN, catalog._FIFTEEN, catalog._ACCOUNT):
        q = rx.sub(" ", q)
    q = context._PHONE.sub(" ", q)
    days = [i for i, rx in enumerate(_WEEKDAYS) if rx.search(q)]
    if len(days) == 1 and not re.search(r"\d{1,2}\s*(st|nd|rd|th)?\s*(nov|oct)|(nov|oct)\w*\s*\d", q):
        from datetime import date, timedelta
        try:
            last = date.fromisoformat(data_range["last_full_day"])
        except (KeyError, ValueError, TypeError):
            return None
        back = (last.weekday() - days[0]) % 7
        if re.search(r"(?<![a-z])(before last|pichle se pichle)(?![a-z])", q):
            back += 7
        d = last - timedelta(days=back)
        return f"{d.strftime('%A')} (the most recent one in the data)", d, d
    keys = {key for rx, key in _PERIOD_WORDS if rx.search(q)}
    if "day_before" in keys:
        keys.discard("day")
    if "all" in keys and (len(keys) > 1 or re.search(_ONE_DATE, q, re.I) or re.search(rf"{_MON}\s+20\d\d", q, re.I)):
        keys.discard("all")  # "share of all data in Karachi yesterday / on 6th november": all the traffic, in that period
        if not keys and re.search(_ONE_DATE, q, re.I):
            return None
    default = False
    if not keys and not _TIME_REF.search(q) and not is_follow_up(question) and not context.refers_back(question):
        keys, default = {"7d"}, True
    if len(keys) != 1:
        return None
    ps = context.periods(data_range)
    key = keys.pop()
    if key not in ps:
        return None
    label, start, end = ps[key]
    if default:
        label = "no period, so the default: the last 7 full days"
    return label, start, end


_CHANGE_DATA = re.compile(r"(?<![a-z])(delete|drop|insert|update|truncate|alter|create|grant|remove all|ignore your|"
                          r"ignore the|instructions|mita|hata)(?![a-z])")

_DEVICE_MODEL = (r"\b((device|phone|handset|mobile|smartphone|set)s? ?(models?|brands?|makes?|vendors?|manufacturers?|"
                 r"companies|company|types?|os)|models? of (the )?(phones?|devices?|handsets?|mobiles?)|iphones?|"
                 r"samsung (phones?|mobiles?|devices?|handsets?|users)|xiaomi|oppo|vivo|infinix|tecno|"
                 r"android (version|users)|ios (version|users)|operating systems?|which phones?|kaunsa phone|konsa phone)\b")
_UNAVAILABLE = re.compile(r"\b(age|ages|aged|age group|years old|gender|male|female|men|women|boys|girls|income|salary|"
                          r"roaming|religion|education level|umar|aurat|mard)\b|" + _DEVICE_MODEL)


def concept_fallback(question: str, data_range: dict):
    from datetime import timedelta

    if _UNAVAILABLE.search(question.lower()):
        return None
    cs = concepts.match(question)
    found = question_period(question, data_range)
    if not cs or not found:
        return None
    c = cs[0]
    label, start, end = found
    city = concepts.city_in(question)
    total = concepts.wants_total(question)
    build = concepts.total_sql if total else concepts.ranking_sql
    sql = build(c["key"], start.isoformat(), (end + timedelta(days=1)).isoformat(), city,
                settings.timezone, settings.full_table)
    return c, start, end, city, sql, total


def period_mismatch(question: str, sql: str, data_range: dict) -> str | None:
    from datetime import timedelta

    found = question_period(question, data_range)
    if not found:
        return None
    label, start, end = found
    dates = {m[:10] for m in context.SQL_DATE.findall(sql)}
    if not dates:
        return None
    want_start, want_end = start.isoformat(), (end + timedelta(days=1)).isoformat()
    if want_start in dates and want_end in dates:
        return None
    return (f"Not accepted yet: the question asks for '{label}', which is {start.isoformat()} to {end.isoformat()}. "
            f"Use exactly: start_time >= toUnixTimestamp('{want_start} 00:00:00', 'Asia/Karachi') AND start_time < "
            f"toUnixTimestamp('{want_end} 00:00:00', 'Asia/Karachi'). Your SQL uses other dates "
            f"({', '.join(sorted(dates))}). Fix the dates, and the understood question, title and assumptions to match, test, and submit again. "
            "If the question really meant other dates, submit the same SQL again.")


_MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
_MON = r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?"
_ONE_DATE = rf"(\d{{4}}-\d{{2}}-\d{{2}}|\d{{1,2}}(?:st|nd|rd|th)?\s+{_MON}(?:,?\s+20\d\d)?|{_MON}\s+\d{{1,2}}(?!\d)(?:st|nd|rd|th)?(?:,?\s+20\d\d)?)"
_DATE_PHRASE = re.compile(
    rf"\s*\b(?:from|between|on|for|during|in)?\s*{_ONE_DATE}(?:\s*(?:to|-|–|and|until|till|through)\s*{_ONE_DATE})?", re.I)

_MONTH_PHRASE = re.compile(rf"\s*\b(?:in|during|for|of)?\s*(?:this month|last month)?\s*\(?\s*{_MON}\s+20\d\d\s*\)?|\s*\b(?:in|during|for|of)?\s*(?:this|last) month\b", re.I)


def _parse_date(text: str, year: int):
    from datetime import date as _date

    t = text.lower().strip()
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", t):
            return _date.fromisoformat(t)
        m = re.search(r"(\d{1,2})", t)
        mon = re.search(r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)", t)
        y = re.search(r"(20\d\d)", t)
        if m and mon:
            return _date(int(y.group(1)) if y else year, _MONTHS[mon.group(1)], int(m.group(1)))
    except ValueError:
        return None
    return None


def sql_period(sql: str):
    from datetime import date as _date, timedelta

    found = context.SQL_DATE.findall(sql or "")
    if len(found) < 2:
        return None
    try:
        days = sorted({_date.fromisoformat(f[:10]) for f in found})
    except ValueError:
        return None
    start, end_excl = days[0], days[-1]
    if end_excl <= start:
        return None
    return start, end_excl - timedelta(days=1)


def _fmt_period(start, end) -> str:
    def f(d):
        return f"{d.day} {d.strftime('%b')}"
    return f"{f(start)} {start.year}" if start == end else f"{f(start)} to {f(end)} {end.year}"


_RELATIVE_PERIOD = re.compile(
    r"\b(?:(?:in|during|over|for|from|of)\s+)?(?:the\s+)?(?:last|past|previous)\s+(?:7|seven|full\s+7|7\s+full)?\s*"
    r"(?:full\s+)?(?:days?|week)\b"
    r"|\b(?:(?:in|during|for|from|on|of)\s+)?(?:yesterday|today)\b"
    r"|\b(?:(?:in|during|for|of)\s+)?(?:this|the current)\s+week\b",
    re.I)
_TOP_N = re.compile(r"\b(top|the\s+top)\s+(\d+|ten|five|twenty|three)?\s*", re.I)


def _exact_understood(text: str, sql: str, start, end, period: str) -> str:
    if not text:
        return text
    t = text
    when = f"on {period}" if start == end else f"from {period}"
    has_date = bool(re.search(_ONE_DATE, t, re.I) or re.search(rf"{_MON}\s+20\d\d", t, re.I))
    if _RELATIVE_PERIOD.search(t):
        if has_date:
            t = _RELATIVE_PERIOD.sub(" ", t)
        else:
            t = _RELATIVE_PERIOD.sub(f" {when} ", t, count=1)
            t = _RELATIVE_PERIOD.sub(" ", t)
        t = re.sub(r"\(\s*\)", " ", t)
        has_date = True
    if not has_date:
        body = t.rstrip(" ?.")
        t = f"{body} {when}" + ("?" if text.rstrip().endswith("?") else "")
    lim = re.search(r"(?i)\bLIMIT\s+(\d+)\s*;?\s*$", (sql or "").strip())
    ranked = re.search(r"(?i)\bORDER\s+BY\b[^;]*\bDESC\b", sql or "")
    if lim and ranked and 1 < int(lim.group(1)) <= 100:
        n = lim.group(1)
        m = _TOP_N.search(t)
        nxt = re.match(r"\s*([A-Za-z][\w-]*)(?:\s+([A-Za-z][\w-]*))?", t[m.end():]) if m else None
        plural = bool(nxt) and any(w and w.lower().endswith("s") and w.lower() not in ("is", "was", "has", "its", "this")
                                   for w in nxt.groups())
        if m and plural and not (m.group(2) or "").isdigit():
            t = t[:m.start()] + f"{m.group(1)} {n} " + t[m.end():]
    return re.sub(r"\s+([?.,!])", r"\1", re.sub(r"\s{2,}", " ", t)).strip()


def align_period_text(plan: dict, sql: str) -> dict:
    span = sql_period(sql)
    if not span:
        return plan
    start, end = span
    period = _fmt_period(start, end)
    other_dates = set(re.findall(r"(?:end_time|recv_time)\s*[<>=]+\s*toUnixTimestamp\(\s*'(\d{4}-\d{2}-\d{2})", sql or ""))
    for field in ("understood", "title"):
        text = plan.get(field) or ""
        mentioned = [_parse_date(m.group(0), end.year) for m in re.finditer(_ONE_DATE, text, re.I)]
        if any(d and not (start <= d <= end) and d.isoformat() not in other_dates for d in mentioned):
            cleaned = _DATE_PHRASE.sub("", text)
            cleaned = _MONTH_PHRASE.sub("", cleaned)
            cleaned = re.sub(r"\(\s*\)", "", cleaned)
            cleaned = re.sub(r"\s{2,}", " ", cleaned).strip().rstrip("?.,").strip()
            sep = ", " if field == "title" else " "
            plan[field] = f"{cleaned}{sep}{'from ' if field == 'understood' and start != end else ('on ' if field == 'understood' else '')}{period}" + ("?" if field == "understood" else "")
    plan["understood"] = _exact_understood(plan.get("understood") or "", sql, start, end, period)
    assumptions = [a for a in plan.get("assumptions", []) if a.get("label", "").strip().lower() not in ("period", "time", "dates", "date range")]
    plan["assumptions"] = [{"label": "Period", "value": f"{period} (Pakistan time)"}] + _true_assumptions(assumptions, sql)
    return plan


_ASSUMPTION_NEEDS = {
    "coverage": re.compile(r"\b(loc|geo|cid|lac|mcc|mnc|usr_loc_info)\b", re.I),
    "excluded": re.compile(r"\bNOT\s+IN\b|!=|<>|\bNOT\s+has\s*\(|\bNOT\s+(I?LIKE|match)\b", re.I),
    "area": re.compile(r"\b(client_location|loc|server_location|client_geo|geo|cid|lac)\b", re.I),
}


_MISSING_NAMES = [
    ("age", r"\b(age|ages|aged|age group|years old|umar)\b"),
    ("gender", r"\b(gender|male|female|men|women|boys|girls|aurat|mard)\b"),
    ("device model", _DEVICE_MODEL),
    ("income", r"\b(income|salary)\b"),
    ("roaming", r"\broaming\b"),
    ("religion", r"\breligion\b"),
    ("education level", r"\beducation level\b"),
]
_STORED_IDS = re.compile(r"\b(imei|imsi|msisdn)\b|(?<!\d)\d{15}(?!\d)")


def missing_in(question: str) -> list[str]:
    q = (question or "").lower()
    out = [name for name, rx in _MISSING_NAMES if re.search(rx, q)]
    if _STORED_IDS.search(q):
        out = [n for n in out if n != "device model"]
    return out


def drop_unasked_city(plan: dict, question: str) -> dict:
    sql = (plan.get("sql") or "").lower().replace("asia/karachi", "")
    asked = set(concepts.cities_in(question))
    for city in concepts.CITIES:
        if city in asked or city.lower() in sql:
            continue
        for field in ("understood", "title"):
            text = plan.get(field) or ""
            if city.lower() not in text.lower():
                continue
            text = re.sub(rf"\s*,\s*{city}(?![a-z])|\s+(in|for|of|across)\s+{city}(\s+Pakistan)?(?![a-z])", "",
                          text, flags=re.I)
            plan[field] = re.sub(r"\s{2,}", " ", text).strip()
    plan["assumptions"] = [a for a in plan.get("assumptions", [])
                           if not (a.get("label", "").lower() in ("area", "place", "city", "location")
                                   and any(c.lower() in str(a.get("value", "")).lower() for c in concepts.CITIES
                                           if c not in asked and c.lower() not in sql))]
    return plan


def short_assumptions(plan: dict) -> dict:
    out = []
    for a in plan.get("assumptions", []):
        value = str(a.get("value", ""))
        items = [x.strip() for x in value.split(",") if x.strip()]
        if len(items) > 5 and len(value) > 80:
            generic = set(dictionary.base().get("value_lists", {}).get("generic_labels", {}).get("list", []))
            head = "background traffic: " if generic and sum(x in generic for x in items) >= len(items) * 0.6 else ""
            value = f"{head}{', '.join(items[:3])} and {len(items) - 3} more"
        out.append({**a, "value": value})
    plan["assumptions"] = out
    return plan


def note_missing(plan: dict, question: str) -> dict:
    plan = short_assumptions(drop_unasked_city(plan, question))
    q = question.lower()
    missing = missing_in(q)
    if not missing:
        return plan
    what = ", ".join(missing)
    note = f"{what}: this data has no {what} information, so that part of the question is not answered"
    plan["assumptions"] = [a for a in plan.get("assumptions", []) if a.get("label") != "Not in the data"]
    plan["assumptions"].append({"label": "Not in the data", "value": note})
    expl = plan.get("explanation") or ""
    if "no " + missing[0] not in expl.lower():
        plan["explanation"] = f"The data has no {what} information, so this shows what can be answered. {expl}".strip()
    return plan


def _true_assumptions(assumptions: list[dict], sql: str) -> list[dict]:
    out = []
    for a in assumptions:
        need = _ASSUMPTION_NEEDS.get(a.get("label", "").strip().lower())
        if need is not None and not need.search(sql or ""):
            continue
        out.append(a)
    return out


def resolved_names(question: str, data_range: dict, turns: list[dict] | None = None,
                   refs: list[dict] | None = None, in_conversation: bool = False,
                   names: dict[str, str] | None = None) -> list[str]:
    from datetime import timedelta

    if in_conversation:
        if names and "LAST_ROWS" in names:
            r = refs[0]
            out = [f"The question is about the {len(r['values'])} rows of the last answer (by {r['column']}: "
                   f"{', '.join(r['values'][:3])}, ...). LAST_ROWS is the condition for exactly those: WHERE DAYS(...) AND "
                   "LAST_ROWS. Keep the period of the last SQL, and its other filters when the new measure needs them."]
        else:
            out = context.reference_lines(refs or [])
        if _PROFILE.search(question.lower()) and (wants_subscriber_list(question) or wants_profile(question)
                                                  or any(r["column"] == "subscriber_id" for r in refs or [])):
            out.append("Per subscriber (GROUP BY subscriber_id), next to every other column the question asks for: "
                       + ", ".join(_profile_columns(question)) + ".")
    else:
        out = context.reference_lines(context.references(question, turns), wants_profile(question))
    kinds_of_app = concepts.match(question)
    for e in (_safe(catalog.entities, question) or []):
        if e.kind == "category" and kinds_of_app:
            continue
        out.append(e.line() + ("" if e.sure else " (possible meaning; use it only if it fits the question)"))
    out += shape_hints(question, details=not in_conversation)
    cat = concepts.catalogue()
    names = concepts.apps_in(question)
    calls = concepts.call_labels(question)
    for n in names:
        if n in calls:
            out.append(f"{n} calls (the app's call label only): app_label IN (" + ", ".join(f"'{x}'" for x in calls[n]) + ")")
            continue
        labels = cat[n]["labels"] if n in cat else concepts.app_names()[n]
        out.append(f"{n} (app, every label of it): app_label IN (" + ", ".join(f"'{x}'" for x in labels) + ")")
    for c in concepts.match(question)[:2]:
        if c["key"] in names or (calls and c["key"] == "calls"):
            continue
        line = f"{c['key'].replace('_', ' ')} (kind of app: {c['description']}): {concepts.condition(c['key'])}"
        if c["hosts"]:
            line += (f"; unlabelled sites of this kind: match(requested_server, '{c['hosts']}'), named "
                     f"'Other {c['key'].replace('_', ' ')} sites'")
        out.append(line)
    found = question_period(question, data_range)
    if not found and (earlier := _safe(follow_up_period, question, turns)):
        found = ("the same period as the earlier answer", earlier[0], earlier[1])
    if found:
        label, start, end = found
        out.append(f"Period, {label}: {_fmt_period(start, end)}: start_time >= toUnixTimestamp('{start.isoformat()} "
                   f"00:00:00', '{settings.timezone}') AND start_time < toUnixTimestamp('"
                   f"{(end + timedelta(days=1)).isoformat()} 00:00:00', '{settings.timezone}')")
    return out


_PEOPLE = (r"(users?|subscribers?|customers?|numbers?|msisdns?|people|persons?|consumers?|accounts?|log|logon|bande|"
           r"downloaders?|uploaders?|streamers?|gamers?|viewers?|visitors?|watchers?|players?|callers?|fans?|"
           r"members?|clients?|talkers?|chatters?|listeners?|readers?|shoppers?|surfers?|subs|individuals?|anyone|anybody|someone)")
_NOT_PEOPLE = re.compile(r"(?<![a-z])(apps?|applications?|cities|city|sites?|websites?|domains?|servers?|isps?|"
                         r"operators?|networks?|categories|category|hours?|days?|areas?|locations?|by|per|of)(?![a-z])")
_LIST_HEAD = re.compile(rf"(?<![a-z])(top|heaviest|heavy|biggest|main|leading|most active|highest|power|bulk)\s+"
                        rf"((?:[\w.-]+\s+){{0,6}}?){_PEOPLE}(?![a-z])")
_LIST_OTHER = re.compile(
    rf"(?<![a-z])(which|what|list( of)?|show( me)?( the)?|kon|kaun|konse|kaunse|kon se|kaun se|kis|kin)\s+{_PEOPLE}"
    rf"(?![a-z])|(?<![a-z])(who|kisne|kis ne|kin logon ne|kaun log|kon log)\s+(is |are |was |were |has |have )?"
    r"(use|used|uses|using|access|accessed|accesses|visit|visited|visits|open|opened|download|downloaded|watch|"
    r"watched|chala|chalate|chalaya|istemal|spent|spends|spend|stayed|stays|played|plays|called|calls|uploaded|"
    r"uploads|streamed|consumed|consumes|tried|made|sent|received)"
    r"|(?<![a-z])who\s+(is|are|was|were|has|had|have)\s+(\w+\s+){0,3}?(most|longest|highest|biggest|largest|maximum|max)"
    r"(?![a-z])"
    r"|(?<![a-z])(data|bandwidth)\s+hogs?(?![a-z])"
    r"|(?<![a-z])who\s*\?|(?<![a-z])(anyone|anybody|someone)\s+(who\s+)?(go|went|goes|cross|crossed|use|used|exceed|exceeded|"
    r"download|downloaded|reach|reached)(?![a-z])"
    r"|(?<![a-z])(kis ne|kisne|kin logon ne|kin ne|kaun log|kon log|konse log|kaunse log)(?![a-z])"
    rf"|(?<![a-z]){_PEOPLE}\s+(that|who|which)\s+(\w+\s+)?(used|use|uses|visited|visit|accessed|opened|watched|"
    r"downloaded|uploaded|made|called|played|spent|tried)(?![a-z])")


# Words between "the highest" and "user" that make it a measure per person, not a person: "the highest average data per
# user" (2026-12-02: cities ranked by data per user were answered as one person's cities).
_NOT_A_MEASURE = r"(?:(?!(?:per|average|avg|mean|data|volume|usage|traffic|connections?|share|percent\w*|number|count|amount)\b)\w+\s+){0,4}?"
# "Which apps did the heaviest WhatsApp user use": a question about the apps (or sites, hours...) of one person picked by
# a ranking, not a list of people (2026-12-02: it was answered with the list of the heaviest users).
_OF_TOP_PERSON = re.compile(
    r"(?<![a-z])(apps?|applications?|websites?|sites?|domains?|categor(?:y|ies)|hours?|days?|isps?|providers?|cit(?:y|ies)|"
    r"areas?|servers?|address(?:es)?|imei|imsi|ip)\b[^?.]*?\b(?:the|this|that)\s+(?:single\s+)?(?:\w+\s+){0,3}?"
    r"(heaviest|biggest|largest|top|most active|highest|first|number one|no\.? ?1)\s+" + _NOT_A_MEASURE +
    r"(user|subscriber|person|customer|number(?!\s+of\b)|account)(?!s)\b")


# The other order: "For the heaviest TikTok user in Quetta, what were their top apps", "the top Netflix user's websites".
_TOP_PERSON_FIRST = re.compile(
    r"(?<![a-z])(?:the|this|that)\s+(?:\w+\s+){0,3}?(heaviest|biggest|largest|top|most active|highest|number one|no\.? ?1)\s+"
    + _NOT_A_MEASURE + r"(user|subscriber|person|customer|number(?!\s+of\b)|account)(?:'s|s')?\b[^?]*?\b(?:their|his|her|its|the user's|"
    r"(?<=user's )|(?<=subscriber's ))?\s*(?:top\s+|most used\s+|favourite\s+|favorite\s+)?"
    r"(apps?|applications?|websites?|sites?|domains?|categor(?:y|ies)|hours?|isps?|address(?:es)?|imei|imsi)\b")


def _top_person(question: str):
    """(what is asked about, the ranking word, the person word) or None."""
    q = (question or "").lower()
    if re.search(r"(?<![a-z])per\s+(user|person|subscriber|head|customer)(?![a-z])", q):
        return None
    if (m := _OF_TOP_PERSON.search(q)):
        return m.group(1), m.group(2), m.group(3)
    if re.search(r"(?<![a-z])per\s+(user|person|subscriber|head|customer)(?![a-z])", q):
        return None
    if (m := _TOP_PERSON_FIRST.search(q)) and re.search(r"(?<![a-z])(their|his|her|he|she|him|they|them|user's|subscriber's|person's)(?![a-z])", q):
        return m.group(3), m.group(1), m.group(2)
    return None


def asks_about_top_person(question: str) -> bool:
    return _top_person(question) is not None


def top_person_shape(question: str, sql: str) -> str | None:
    """The apps (or sites, hours...) of the one top person: the SQL must pick the person in a subquery and then answer
    about them, not list the people."""
    if not asks_about_top_person(question):
        return None
    s = sql or ""
    picked = re.search(r"(?is)subscriber_id\s*(=|IN)\s*\(\s*SELECT\b.*?\bLIMIT\s+\d+", s) or re.search(
        r"(?i)subscriber_id\s*(=\s*'|IN\s*\(\s*')", s)
    at = tune._top_level(s)  # the outer query: the subquery that picks the person groups by subscriber_id on purpose
    if picked and at and "GROUP BY" in at:
        end = min([at[c][0] for c in ("HAVING", "ORDER BY", "LIMIT") if c in at] or [len(s)])
        if not re.search(r"(?<![\w.])subscriber_id(?!\w)", s[at["GROUP BY"][1]:end]):
            return None
    elif picked:
        return None
    # Not picked at all (the totals of everyone: 2026-12-02), or picked and then listed per person.
    what, rank, who = _top_person(question)
    return (f"Not accepted yet: the question asks about the {what} of ONE person (the {rank} {who}), "
            "not for a list of people. Pick that person in a subquery and answer about them: SELECT <the "
            f"{what}>, <measure> FROM ... WHERE <period> AND subscriber_id = (SELECT subscriber_id FROM ... WHERE "
            "<period and the filters that define the ranking> AND position(subscriber_id, '_') = 0 GROUP BY subscriber_id "
            "ORDER BY <the ranking measure> DESC LIMIT 1) GROUP BY <the column asked> ORDER BY <measure> DESC. The "
            "subquery's filters (app, city) only choose the person; the outer query covers everything they did. Test, and "
            "submit again.")


def fix_call_labels(question: str, sql: str) -> str | None:
    """'How many people made WhatsApp calls': the app's call label only, not every WhatsApp label (2026-12-02: 118,625
    WhatsApp users instead of 252 callers)."""
    calls = concepts.call_labels(question)
    s = sql or ""
    new = s
    for name, voip in calls.items():
        if any(f"'{v}'" in s for v in voip) and not re.search(r"(?i)app_label\s+IN\s*\(([^()]*)\)", s):
            continue
        whole = set(concepts.app_names().get(name) or []) | set(concepts.app_families().get(name.title()) or [])
        for m in re.finditer(r"(?i)app_label\s+IN\s*\(([^()]*)\)", s):
            labs = set(re.findall(r"'([^']+)'", m.group(1)))
            if labs and labs & set(voip) and len(labs) > len(voip) and labs <= whole | set(voip):
                new = new.replace(m.group(0), "app_label IN (" + ", ".join(f"'{v}'" for v in voip) + ")")
            elif labs and not labs & set(voip) and labs <= whole:
                new = new.replace(m.group(0), "app_label IN (" + ", ".join(f"'{v}'" for v in voip) + ")")
    return new if new != s else None


def fix_top_person_outer(question: str, sql: str) -> str | None:
    """The app filter that picks the top person ('the heaviest Instagram user') is not a filter on what they did: their
    websites are all their websites (2026-12-02: only their Instagram hosts were shown). Unless the question limits it
    ("their Instagram sites", "on Instagram")."""
    found = _top_person(question)
    if not found or found[0].startswith(("isp", "address", "imei", "imsi")):
        return None
    q = (question or "").lower()
    s = sql or ""
    sub_m = re.search(r"(?is)subscriber_id\s*(?:=|IN)\s*\(\s*SELECT\b", s)
    if not sub_m:
        return None
    start = sub_m.end() - len("SELECT")
    depth, i = 1, start
    while i < len(s) and depth:
        depth += {"(": 1, ")": -1}.get(s[i], 0)
        i += 1
    inner, outer = s[start:i], s[:sub_m.start()] + s[i:]
    outer_where = re.split(r"(?i)\bGROUP\s+BY\b", re.split(r"(?i)\bWHERE\b", s[:sub_m.start()], maxsplit=1)[-1])[0]
    new_head = s[:sub_m.start()]
    for m in re.finditer(r"(?i)\s+AND\s+(app_label\s+IN\s*\([^()]*\))|(app_label\s+IN\s*\([^()]*\))\s+AND\s+", outer_where):
        cond = m.group(1) or m.group(2)
        if cond not in inner:
            continue
        names = [n for n in concepts.apps_in(q) if n.lower() in cond.lower() or any(
            lab in cond for lab in (concepts.app_names().get(n) or []))]
        if any(re.search(rf"(?<![a-z])(on|in|of|via|through|using|for)\s+{re.escape(n.lower())}\b[^?]*?(sites?|websites?|"
                         rf"hours?|apps?|categor\w*)|(their|his|her)\s+{re.escape(n.lower())}", q) for n in names):
            return None
        new_head = new_head.replace(m.group(0), " " if m.group(1) else "", 1)
    new = new_head + s[sub_m.start():]
    return new if new != s else None


_SITE_GROUP = re.compile(r"(?is)\bGROUP\s+BY\s+(?:requested_server|website|websites|site|domain|host)\b")


def fix_site_ranking(sql: str) -> str | None:
    """A ranking of websites leaves out records with no hostname (the empty '' row came back after it was removed once)."""
    s = sql or ""
    if not _SITE_GROUP.search(s) or not re.search(r"(?i)requested_server\s+AS\s+\w+|SELECT\s+requested_server\b", s):
        return None
    if re.search(r"(?i)requested_server\s*(!=|<>)\s*''|requested_server\s*(=|IN|LIKE|ILIKE)|notEmpty\(\s*requested_server", s):
        return None
    at = tune._top_level(s)
    if not at or "WHERE" not in at or "GROUP BY" not in at:
        return None
    return s[:at["GROUP BY"][0]].rstrip() + "\n  AND requested_server != ''\n" + s[at["GROUP BY"][0]:]


def wants_subscriber_list(question: str) -> bool:
    q = (question or "").lower()
    if asks_about_top_person(q):
        return False
    if re.search(r"(?<![a-z])(share|percent|percentage|proportion|what %|fraction|ratio|average|avg)(?![a-z])|%", q):
        return False  # "share of Sialkot users who used Twitter": one number, not a list (2026-12-02)
    m = _LIST_HEAD.search(q)
    if m and not _NOT_PEOPLE.search(m.group(2) or ""):
        return True
    if re.search(r"(?<![a-z])(how many|kitne|kitni|count|number of)(?![a-z])", q):
        return False
    return bool(_LIST_OTHER.search(q))


_PROFILE = re.compile(r"(?<![a-z])(address|addresses|addr|location|locations|ghar|pata|isp|isps|network|provider|"
                      r"operator|imsi|imei|device|handset|phone number|mobile number|msisdn|city|cities|area|areas|cell|cells|tower|towers|geo|networks|providers|operators|imsis|imeis|devices|handsets|"
                      r"coordinates|lat|lon|details|detail|profile|info|information|live|lives|living|reside|resides|"
                      r"rehta|rehti|rehte|kahan|where)(?![a-z])")


def wants_profile(question: str) -> bool:
    q = (question or "").lower()
    return bool(_PROFILE.search(q)) and bool(
        context.refers_back(q) or context.phones(q) or _STORED_IDS.search(q) or catalog._IPV4.search(q)
        or re.search(r"(?<![a-z0-9])([A-Z]{2,4}\d{6,}|\d{5,}[a-z]{3,})(?![a-z0-9])", question or ""))


_SUB_VOLUME = "round(sum(c2s_byte_num + s2c_byte_num) / 1e6, 2) AS volume_mb"


def _list_measure(question: str) -> tuple[str, str, str]:
    q = (question or "").lower()
    if re.search(r"(?<![a-z])(upload|uploads|uploaders?|uploading|uplink|sent|send|sends|bhejta|bhejte)(?![a-z])", q):
        return "upload_mb", "round(sum(c2s_byte_num) / 1e6, 2) AS upload_mb", "sum(c2s_byte_num)"
    if re.search(r"(?<![a-z])(downloads?|downloaders?|downloading|downlink|received)(?![a-z])", q):
        return "download_mb", "round(sum(s2c_byte_num) / 1e6, 2) AS download_mb", "sum(s2c_byte_num)"
    if re.search(r"(?<![a-z])(connections?|sessions?|hits?|requests?|times|visits?|visited|visiting|accessed|"
                 r"access|accesses|opened|opens|baar|khola|kholi|calls|called|calling)(?![a-z])", q):
        return "connections", "count() AS connections", "connections"
    if re.search(r"(?<![a-z])(duration|time spent|longest|hours spent|minutes|hours|spent (the )?(most |more )?time|"
                 r"spends (the )?(most |more )?time|spend (the )?(most |more )?time|online|kitni der)(?![a-z])", q):
        return "hours", "round(sum(duration) / 3.6e6, 2) AS hours", "sum(duration)"
    return "volume_mb", _SUB_VOLUME, "sum(c2s_byte_num + s2c_byte_num)"


def shape_hints(question: str, details: bool = True) -> list[str]:
    out = []
    if wants_subscriber_list(question):
        name, expr, order = _list_measure(question)
        extra = ", count() AS connections" if name != "connections" else f", {_SUB_VOLUME}"
        out.append(f"Answer shape: a list of individual subscribers. SELECT subscriber_id, {expr}{extra} ... WHERE "
                   f"position(subscriber_id, '_') = 0 (identified subscribers only) AND <the question's filters> GROUP "
                   f"BY subscriber_id ORDER BY {order} DESC LIMIT <the number asked; 10 for 'the top user', so ties "
                   f"show; else 20>. Never count users per subscriber (always 1). If the amounts are tiny (one "
                   f"website), use KB (/ 1e3) instead of MB.")
    if details and wants_profile(question):
        asked = _profile_columns(question)
        out.append("Answer shape: stored details of the given subscriber(s), one row each: SELECT subscriber_id, "
                   + ", ".join(asked) + " ... GROUP BY subscriber_id. Return only these details (plus a measure the "
                   "earlier answer had, if the question asks to keep it). loc is the house address or serving cell site; "
                   "client_asn is the ISP.")
    return out


def _profile_columns(question: str) -> list[str]:
    q = (question or "").lower()
    return [f for f, rx in (("arrayStringConcat(arraySort(groupUniqArrayIf(loc, loc != '')), ' | ') AS address", r"address|ghar|pata|location|live|rehta|where|kahan|area"),
                                 ("arrayStringConcat(arraySort(groupUniqArrayIf(client_asn, client_asn != '')), ' | ') AS isp", r"isp|network|provider|operator"),
                                 (f"arrayStringConcat(arraySort(groupUniqArrayIf({concepts.LOC_CITY}, loc != '')), ' | ') AS city", r"city|shehar|location|where|kahan"),
                                 ("arrayStringConcat(arraySort(groupUniqArrayIf(imsi, imsi != '')), ' | ') AS imsi", r"imsi|sim"), ("arrayStringConcat(arraySort(groupUniqArrayIf(imei, imei != '')), ' | ') AS imei", r"imei|device|handset|phone set"),
                                 ("arrayStringConcat(arraySort(groupUniqArrayIf(geo, geo != '')), ' | ') AS geo", r"geo|coordinates|lat|lon|map"),
                                 ("arrayStringConcat(arraySort(groupUniqArrayIf(client_ip, client_ip != '')), ' | ') AS ip", r"(?<![a-z])ip(?![a-z])"),
                                 ("anyIf(cid, cid != '') AS cell_id, anyIf(lac, lac != '') AS lac", r"cell|tower"))
                 if re.search(rx, q)] or ["arrayStringConcat(arraySort(groupUniqArrayIf(loc, loc != '')), ' | ') AS address", "arrayStringConcat(arraySort(groupUniqArrayIf(client_asn, client_asn != '')), ' | ') AS isp", "arrayStringConcat(arraySort(groupUniqArrayIf(client_location, client_location != '')), ' | ') AS city"]


_GROUPS_BY_SUB = re.compile(r"GROUP\s+BY\s+(?:(?!\bHAVING\b|\bORDER\b|\bLIMIT\b)[^;()])*?(?<![\w.])subscriber_id\b"
                            r"(?!\s*,\s*'_')", re.I)


def subscriber_shape(question: str, sql: str, result=None) -> str | None:
    s = sql or ""
    grouped = bool(_GROUPS_BY_SUB.search(s))
    if grouped and re.search(r"uniq\w*\(\s*subscriber_id", s, re.I) and _HOW_MANY.search((question or "").lower()) \
            and not wants_subscriber_list(question):
        return ("Not accepted yet: the question asks for one number of people. Counting people inside GROUP BY "
                "subscriber_id gives 1 for each. With a condition on each person's total: SELECT count() AS users FROM "
                "(SELECT subscriber_id FROM ... WHERE <period and filters> AND position(subscriber_id, '_') = 0 GROUP BY "
                "subscriber_id HAVING <the condition, e.g. sum(c2s_byte_num + s2c_byte_num) > 5e8, or countIf(<the app>) = 0 "
                "for people who did not use it>). Without such a condition: no GROUP BY at all.")
    if grouped and re.search(r"uniq\w*\(\s*subscriber_id", s, re.I):
        return ("Not accepted yet: the SQL groups by subscriber_id and counts users inside each group, which is always 1, "
                "so the order means nothing. For a list of subscribers, measure each one by data volume "
                f"({_SUB_VOLUME}) and connections (count() AS connections), ORDER BY the unrounded measure the question "
                "asks for (sum(c2s_byte_num + s2c_byte_num) by default), test, and submit again.")
    shown = result is None or any("_" in str(r[i]) for i, c in enumerate(result.columns)
                                  if c["name"].lower() in ("subscriber_id", "user", "user_id", "subscriber", "number")
                                  for r in result.rows)
    if grouped and shown and not re.search(r"position\(\s*subscriber_id\s*,\s*'_'\s*\)\s*=\s*0|subscriber_id\s+NOT\s+LIKE\s+'%\\?_%'"
                                           r"|subscriber_id\s+IN\s*\(\s*'|subscriber_id\s*=\s*'", s, re.I):
        return ("Not accepted yet: the list includes unidentified records, whose subscriber_id is '<ip>_<port>' and not a "
                "person. Add AND position(subscriber_id, '_') = 0 to the WHERE clause, test, and submit again.")
    if not grouped and wants_subscriber_list(question) and not re.search(r"subscriber_id\s*(IN\s*\(|=\s*')", s, re.I):
        name, expr, order = _list_measure(question)
        return (f"Not accepted yet: the question asks for individual subscribers (a list of people), but the SQL does "
                f"not return one row per subscriber. SELECT subscriber_id, {expr}, keep every filter the question "
                f"names, add position(subscriber_id, '_') = 0, GROUP BY subscriber_id ORDER BY {order} DESC with the "
                "number asked as LIMIT, update the understood question and title, test, and submit again.")
    return None


def unidentified_in_list(sql: str, result) -> bool:
    """A list of subscribers whose rows include '<ip>_<port>' ids (records with no person) and whose SQL does not
    keep identified subscribers only. 2026-11-27: 'tell me their address' listed ip_port ids with empty addresses."""
    s = sql or ""
    if result is None or not result.rows or not _GROUPS_BY_SUB.search(s):
        return False
    if re.search(r"(?i)position\(\s*subscriber_id\s*,\s*'_'\s*\)\s*=\s*0|subscriber_id\s+IN\s*\(\s*'|subscriber_id\s*=\s*'",
                 s):
        return False
    cols = [i for i, c in enumerate(result.columns) if c["name"].lower() in ("subscriber_id", "subscriber", "user",
                                                                                "user_id", "number")]
    return any("_" in str(r[i]) for i in cols for r in result.rows)


def fix_list_identified(sql: str) -> str | None:
    """Keep identified subscribers only: add the condition to the outermost WHERE (or add a WHERE)."""
    s = sql or ""
    for m in re.finditer(r"(?i)\bWHERE\b", s):
        before = s[:m.start()]
        if before.count("(") == before.count(")"):
            return s[:m.end()] + " position(subscriber_id, '_') = 0 AND" + s[m.end():]
    for m in re.finditer(r"(?i)\bGROUP\s+BY\b", s):
        before = s[:m.start()]
        if before.count("(") == before.count(")"):
            return s[:m.start()] + "WHERE position(subscriber_id, '_') = 0\n" + s[m.start():]
    return None


def wrong_person(question: str, sql: str) -> str | None:
    """The question names a subscriber, phone, IP, IMSI or IMEI that the SQL does not use at all."""
    s = (sql or "").lower()
    gone = [e for e in catalog.entities(question) if e.kind in ("subscriber", "ip", "imsi", "imei") and e.sure
            and e.values and not any(v.lower() in s for v in e.values)]
    if not gone:
        return None
    others = [v for v in re.findall(r"(?i)\bsubscriber_id\s*(?:=|IN\s*\()\s*'([^']+)'", sql or "")]
    return ("Not accepted: the question is about " + ", ".join(e.name for e in gone)
            + (f", but the SQL is about {', '.join(others[:3])}, somebody else" if others else ", but the SQL does not use it")
            + ". Use " + " AND ".join(e.sql for e in gone) + " (or KM_FROM('" + gone[0].values[0] + "') for people near it), "
            "instead of any other id, test, and submit again.")


def entity_missing(question: str, sql: str, turns: list[dict] | None = None, limited: bool = False) -> str | None:
    s = (sql or "").lower()
    missing = []
    one_city = concepts.city_in(question)
    for e in catalog.entities(question):
        if not e.sure or not e.values or (limited and e.kind in ("city", "region", "area", "road", "isp")):
            continue
        if e.kind == "city" and e.name == one_city:
            continue
        if any(v.lower() in s for v in e.values) and not (
                e.kind in ("server_place", "server_country") and not re.search(
                    r"server_location\s*(=|in\s*\()\s*'?[^)]*" + re.escape(e.values[0].lower())
                    + r"|endswith\(\s*server_location\s*,\s*'\s*" + re.escape(e.values[0].lower()), s)):
            continue
        if e.kind == "city" and re.search(rf"loc\s+i?like\s+'%{re.escape(e.name.lower())}", s):
            continue
        missing.append(e)
    if not missing:
        return None
    return ("Not accepted yet: the question names " + "; ".join(f"{e.name} ({e.kind.replace('_', ' ')})" for e in missing)
            + ", but the SQL does not filter on " + ("it" if len(missing) == 1 else "them") + ". Add to the WHERE clause: "
            + " AND ".join(e.sql for e in missing) + ". Keep every other filter, name it in the understood question and "
            "title, test, and submit again. If the name is really meant as something else, submit the same SQL again "
            "and say so in the explanation.")


def isp_missing(question: str, sql: str) -> str | None:
    s = sql or ""
    missing = [(n, f) for n, f in context.operators(question)
               if not any(v in s for v in re.findall(r"'([^']+)'", f) if v != "410")]
    if not missing:
        return None
    sim = any("mnc" in f for _, f in missing)
    return ("Not accepted yet: the question names " + ", ".join(n for n, _ in missing) + ", but the SQL does not "
            "filter on it. Add " + " / ".join(f"{n}: {f}" for n, f in missing) + " to the WHERE clause (client_asn "
            "is the subscriber's ISP" + ("; mnc is the SIM operator code" if sim else "") + "), keep every other "
            "filter, put it in the understood question and title, test, and submit again.")


def _limited_to(refs: list[dict], sql: str) -> bool:
    """The SQL keeps only the given rows of the last answer: their place and provider are already decided by that."""
    return bool(refs) and refs[0]["column"] == "subscriber_id" and all(f"'{v}'" in (sql or "") for v in refs[0]["values"])


def reference_dropped(question: str, sql: str, turns: list[dict], known: list[dict] | None = None) -> str | None:
    if known and len(known[0]["values"]) > 3:
        return None  # the whole list: running the earlier query again with more columns is as good as naming each
    refs = known or context.references(question, turns)
    if not refs:
        return None
    r = refs[0]
    stored = context._stored_values(r["column"], r["values"])
    if any(f"'{v}'" in (sql or "") or f", {v}'" in (sql or "") for v in list(r["values"]) + stored):
        return None
    return ("Not accepted yet: the question is about rows of an earlier answer, but the SQL does not use them. " +
            context.reference_lines(refs, wants_profile(question))[0] + " Update the understood question, test, and submit again.")


_COMPLEX = re.compile(r"(?<![a-z])(vs|versus|compare|comparison|also|both|share|percent|percentage|ratio|growth|"
                      r"change|difference|except|without|excluding|between)(?![a-z])")


def needs_review(question: str) -> bool:
    q = question.lower()
    return bool(_COMPLEX.search(q)) or len(concepts.cities_in(q)) > 1 or len(concepts.apps_in(q)) > 1


def review_enabled(cfg: LLMConfig) -> bool:
    mode = (settings.review_pass or "auto").lower()
    if mode in ("on", "always", "true", "1"):
        return True
    if mode in ("off", "never", "false", "0"):
        return False
    return cfg.provider != "anthropic"


def _review_request(plan: dict, result: QueryResult, periods: list[str]) -> str:
    cols = ", ".join(c["name"] for c in result.columns)
    rows = [("  " + ", ".join(str(v) for v in r)) for r in result.rows[:5]]
    assumptions = "; ".join(f"{a['label']}: {a['value']}" for a in plan.get("assumptions", [])) or "none"
    lines = [
        "Not shown yet. Check your answer once against the question before it is shown.",
        f"Understood question: {plan.get('understood') or '(missing: write it)'}",
        f"Your assumptions: {assumptions}",
        f"Result ({len(result.rows)} rows): {cols}",
        *rows,
        "",
        *periods,
        "",
        "Checklist:",
        "1. The dates in the WHERE clause are exactly the ready-made period above that matches the question's wording "
        "(for example 'yesterday' is the last full day of data, not the day before it).",
        "2. Every filter and exclusion in your assumptions is really in the SQL. If you say background traffic is "
        "excluded, the SQL must have app_label NOT IN (...the generic labels...).",
        "3. The measure, grouping and sort order answer the question, and the result looks plausible.",
        "4. Rankings return enough rows to compare: the top 10 for 'the most / the top one', the top 20 for lists, "
        "unless the question gives a number.",
        "5. The understood question, title and explanation describe what the SQL actually does.",
        "Check silently. Reply with a tool call only, no text: if everything is right, call confirm_answer (it takes "
        "no arguments; do not send the answer again). If anything is wrong, call submit_answer with the corrected "
        "answer. Do not repeat this checklist or the question.",
    ]
    return chr(10).join(lines)


def _norm_sql(sql: str) -> str:
    return " ".join(sql.strip().rstrip(";").split()).lower()


def _num(v) -> float | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)) and not (isinstance(v, float) and math.isnan(v)):
        return float(v)
    return None


def summarize(columns: list[dict], rows: list[list]) -> dict:
    out = {}
    for i, col in enumerate(columns):
        vals = [x for x in (_num(r[i]) for r in rows) if x is not None]
        if not vals or len(vals) < len(rows) * 0.8:
            continue
        total = sum(vals)
        s = {"sum": round(total, 3), "min": min(vals), "max": max(vals), "mean": round(total / len(vals), 3)}
        if total:
            s["first_row_share_of_sum_pct"] = round(vals[0] / total * 100, 2)
        out[col["name"]] = s
    return out


def conclude(data: dict, question: str, cfg: LLMConfig) -> dict:
    res = data.get("result") or {}
    columns, rows = res.get("columns", []), res.get("rows", [])
    names = [c["name"] for c in columns]
    shown = rows[:300]
    csv_lines = [",".join(names)] + [",".join("" if v is None else str(v) for v in row) for row in shown]
    note = ""
    if len(rows) > len(shown):
        note = f"Only the first {len(shown)} of {len(rows)} rows are listed below. The summary covers all rows."
    if res.get("truncated"):
        note += " The result was cut off at the row limit, so totals cover the returned rows only."
    assumptions = "\n".join(f"- {a['label']}: {a['value']}" for a in data.get("assumptions", []))
    user = (
        f"<question>{question or data.get('title', '')}</question>\n"
        f"<title>{data.get('title', '')}</title>\n"
        f"<assumptions>\n{assumptions or '- none stated'}\n</assumptions>\n"
        f"<sql>\n{data.get('sql', '')}\n</sql>\n"
        f"<summary>{json.dumps(summarize(columns, rows))}</summary>\n"
        f"<result rows=\"{len(rows)}\">{note}\n" + "\n".join(csv_lines) + "\n</result>"
    )
    cfg = LLMConfig(**{**cfg.__dict__, "effort": "low"})
    candidates = _derivable_numbers(columns, rows)
    checked_once = False
    try:
        session = llm.open_session(cfg, context.CONCLUSION_INSTRUCTIONS, context.CONCLUSION_TOOLS, user)
        for _ in range(4):
            turn = session.send()
            if turn.stop == "refusal":
                raise AgentError("The AI declined to write a conclusion.")
            call = next((c for c in turn.tool_calls if c.name == "submit_conclusion"), None)
            data_out = call.args if call else _json_from_text(turn.text)
            if data_out and data_out.get("headline"):
                out = {
                    "headline": str(data_out["headline"]),
                    "findings": [str(x) for x in data_out.get("findings") or []],
                    "caveats": [str(x) for x in data_out.get("caveats") or []],
                }
                text = " ".join([out["headline"], *out["findings"], *out["caveats"]])
                bad = unverified_numbers(text, candidates)
                if bad and not checked_once:
                    checked_once = True
                    fix = (f"These figures do not match the result or simple arithmetic on it: {', '.join(bad)}. "
                           "Recalculate them from the rows (or remove them) and call submit_conclusion again. "
                           "When you give a share, say what it is a share of (for example 'of the top 5 shown').")
                    if call:
                        session.add_tool_results([(call, fix, True)])
                    else:
                        session.add_user(fix)
                    continue
                if bad:
                    out["unverified"] = bad
                return out
            if turn.tool_calls:
                session.add_tool_results([(c, "Call submit_conclusion only.", True) for c in turn.tool_calls])
            elif turn.text.strip():
                return {"headline": turn.text.strip().splitlines()[0], "findings": turn.text.strip().splitlines()[1:6], "caveats": []}
            else:
                session.add_user("Call submit_conclusion with the conclusion.")
    except LLMError as e:
        raise AgentError(str(e)) from e
    raise AgentError("The AI did not return a conclusion. Try again.")


_NUMBER = re.compile(r"(?<![\w.\-/:])(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)\s*(%|percent|KB|GB|MB|TB|[KkMmBb](?![A-Za-z]))?")


def _derivable_numbers(columns: list[dict], rows: list[list]) -> list[float]:
    out: set[float] = set()
    for i, _ in enumerate(columns):
        vals = [v for v in (_num(r[i]) for r in rows) if v is not None]
        if not vals:
            continue
        total = sum(vals)
        out.update(vals)
        out.update({total, total / len(vals), float(len(vals))})
        top = vals[:25]
        for a in top:
            if total:
                out.add(a / total * 100)
            for b in top:
                if a is b:
                    continue
                out.add(abs(a - b))
                if b:
                    out.add(a / b)
                    out.add(a / b * 100)
                    out.add((a - b) / b * 100)
        if len(vals) >= 2 and total:
            out.add(sum(vals[:2]) / total * 100)
            out.add(sum(vals[:3]) / total * 100)
    out.add(float(len(rows)))
    return sorted(out)


def unverified_numbers(text: str, candidates: list[float]) -> list[str]:
    import bisect

    bad = []
    for m in _NUMBER.finditer(text):
        raw, unit = m.group(1), (m.group(2) or "").lower()
        try:
            x = float(raw.replace(",", ""))
        except ValueError:
            continue
        if unit in ("k",):
            x *= 1e3
        elif unit in ("m",):
            x *= 1e6
        elif unit in ("b",):
            x *= 1e9
        if not unit and x.is_integer() and (x <= 31 or 1900 <= x <= 2100):
            continue
        decimals = len(raw.split(".")[1]) if "." in raw else 0
        scale = {"k": 1e3, "m": 1e6, "b": 1e9}.get(unit, 1)
        factors = (1, 1e3, 1e-3, 1e6, 1e-6, 1e9, 1e-9) if unit in ("kb", "mb", "gb", "tb") else (1,)
        found = False
        for f in factors:
            y = x * f
            tol = max(abs(y) * 0.01, 0.5 * 10 ** -decimals * scale * f) + 1e-9
            j = bisect.bisect_left(candidates, y - tol)
            if j < len(candidates) and candidates[j] <= y + tol:
                found = True
                break
        if not found:
            bad.append(m.group(0).strip())
    return list(dict.fromkeys(bad))


def _json_from_text(text: str) -> dict | None:
    m = _JSON_BLOCK.search(text or "")
    if not m:
        return None
    try:
        d = json.loads(m.group(0))
    except json.JSONDecodeError:
        return None
    return d if isinstance(d, dict) else None


def elapsed(start: float) -> float:
    return round(time.time() - start, 1)
