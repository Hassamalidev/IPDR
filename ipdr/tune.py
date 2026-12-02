"""The same query, run in a cheaper order.

"Top 10 people with their address and ISP" collects the list of addresses and providers of every one of 118,000 people
before ten of them are kept. Over a month those lists do not fit in memory and spill to disk: 2026-12-01, more than
150 s against 10 s for the ranking alone. `late_details` ranks first on the cheap columns and collects the lists only
for the rows that are shown. The result is the same; the query shown to people stays the one the AI wrote.
"""
from __future__ import annotations

import re

_COSTLY = re.compile(r"(?i)\bgroup(?:Uniq)?Array(?:If)?\s*\(")
_CLAUSES = ("SELECT", "FROM", "WHERE", "GROUP BY", "HAVING", "ORDER BY", "LIMIT")


def _top_level(sql: str) -> dict[str, tuple[int, int]] | None:
    """Where each clause of a single SELECT starts and its text begins, outside brackets and quotes."""
    found: dict[str, tuple[int, int]] = {}
    depth, i = 0, 0
    while i < len(sql):
        ch = sql[i]
        if ch in "'\"`":
            j = i + 1
            while j < len(sql) and sql[j] != ch:
                j += 2 if sql[j] == "\\" else 1
            i = j + 1
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif depth == 0 and (i == 0 or not (sql[i - 1].isalnum() or sql[i - 1] == "_")):
            m = re.match(r"(?i)(SELECT|FROM|WHERE|GROUP\s+BY|HAVING|ORDER\s+BY|LIMIT|UNION|WITH|OVER|JOIN|SETTINGS|OFFSET)\b", sql[i:])
            if m:
                word = " ".join(m.group(1).upper().split())
                if word not in _CLAUSES or word in found:
                    return None
                found[word] = (i, i + m.end())
                i += m.end()
                continue
        i += 1
    return found


def _split(text: str) -> list[str]:
    out, depth, quote, start, i = [], 0, "", 0, 0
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
        elif ch == "," and depth == 0:
            out.append(text[start:i].strip())
            start = i + 1
        i += 1
    out.append(text[start:].strip())
    return [x for x in out if x]


def late_details(sql: str) -> str:
    """The query with its lists collected only for the rows it keeps; any other query unchanged."""
    s = (sql or "").strip().rstrip(";").strip()
    if not _COSTLY.search(s):
        return sql
    at = _top_level(s)
    if not at or any(c not in at for c in ("SELECT", "FROM", "WHERE", "GROUP BY", "ORDER BY", "LIMIT")) or "HAVING" in at:
        return sql
    order = sorted(at, key=lambda c: at[c][0])
    if order != [c for c in _CLAUSES if c in at]:
        return sql
    part = {c: s[at[c][1]: at[order[k + 1]][0] if k + 1 < len(order) else len(s)].strip() for k, c in enumerate(order)}
    if part["GROUP BY"].lower() != "subscriber_id" or not re.fullmatch(r"\d+", part["LIMIT"]):
        return sql
    if re.search(r"(?i)\bsubscriber_id\s*(=\s*'|IN\s*\(\s*')", part["WHERE"]):
        return sql  # already only a few people
    if re.search(r"(?i)\b(requested_server|client_asn|server_\w+|loc|imei|imsi|client_ip)\b", part["WHERE"]):
        return sql  # a filter already leaves few enough people: one pass is quicker (an app filter does not)
    items = _split(part["SELECT"])
    cheap = [x for x in items if not _COSTLY.search(x)]
    costly = [x for x in items if _COSTLY.search(x)]
    aliases = [m.group(1).lower() for x in costly if (m := re.search(r"(?i)\bAS\s+(\w+)\s*$", x))]
    if not costly or len(aliases) != len(costly) or not any(re.fullmatch(r"(?i)subscriber_id(\s+AS\s+\w+)?", x) for x in cheap):
        return sql
    if any(re.search(rf"(?i)(?<![\w.]){re.escape(a)}(?!\w)", part["ORDER BY"] + " " + " ".join(cheap)) for a in aliases):
        return sql  # sorted by a list: it has to be collected first
    if _COSTLY.search(part["ORDER BY"]) or any(re.search(r"(?i)\bsubscriber_id\s+AS\b", x) for x in cheap):
        return sql
    ranking = (f"SELECT {', '.join(cheap)} FROM {part['FROM']} WHERE {part['WHERE']} GROUP BY subscriber_id "
               f"ORDER BY {part['ORDER BY']} LIMIT {part['LIMIT']}")
    return (f"SELECT {part['SELECT']}\nFROM {part['FROM']}\nWHERE ({part['WHERE']})\n"
            f"  AND subscriber_id IN (SELECT subscriber_id FROM ({ranking}))\nGROUP BY subscriber_id\n"
            f"ORDER BY {part['ORDER BY']}\nLIMIT {part['LIMIT']}")
