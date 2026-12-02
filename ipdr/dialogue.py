"""Reading a message as part of its conversation.

A follow-up ("also their ISP", "and Lahore?", "you left out the volume") only means something together with what came
before. Word lists cannot decide that: on 2026-12-01 "show the corresponding numbers of users ... of the top 5 apps"
lost its date, and "also show their address" lost its columns, because no listed phrase matched. Here the AI reads the
conversation and writes the message out as one complete question, and says which rows of the last answer it is about.
Everything after that (names, dates, checks, saved answers, examples) works on the complete question. The previous SQL
is still handed to the query step, so it can edit a query that is known to work instead of starting over.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

from . import context, lean, llm, shorthand
from .llm import LLMConfig, LLMError

log = logging.getLogger(__name__)

DETAILED = 3   # the last answers are shown with their columns, rows and SQL; earlier ones with their question only
OLDER = 12     # how many earlier exchanges are still named


@dataclass
class Talk:
    """What the conversation gives a question: the complete question, and the rows and SQL it builds on."""
    question: str                                    # complete, standalone
    asked: str                                       # what the person typed
    turns: list[dict] = field(default_factory=list)  # the conversation, for the query step
    timing: dict = field(default_factory=dict)       # seconds the AI took to read the conversation
    refs: list[dict] = field(default_factory=list)   # rows of the last answer the message is about
    related: bool = False                            # it builds on the conversation
    resolved: bool = True                            # False: the AI could not be asked, the question is as typed

    @property
    def names(self) -> dict[str, str]:
        """Short names for this question: LAST_ROWS stands for the rows of the last answer, EARLIER_ROWS for a list of
        values inside the last SQL. The AI would otherwise copy every id (10 subscribers: 10 s of writing)."""
        out = {}
        for r in self.refs[:1]:
            if len(r["values"]) > 3 and r["column"] not in ("__hour", "__day"):
                stored = context._stored_values(r["column"], r["values"])
                from . import concepts
                column = concepts.LOC_CITY if r["column"] == "client_location" else r["column"]
                out["LAST_ROWS"] = f"{column} IN (" + ", ".join("'" + v.replace("'", "\\'") + "'" for v in stored) + ")"
        last = next((m for m in reversed(self.turns) if m.get("role") == "assistant" and m.get("kind") == "result"), None)
        for m in re.finditer(r"\b(subscriber_id|requested_server|client_ip|server_ip|imei|imsi)\s+IN\s*\(('[^()]*')\)",
                             ((last or {}).get("data") or {}).get("sql") or ""):
            if m.group(2).count("',") >= 3 and m.group(0) not in out.values():
                out["EARLIER_ROWS" if "EARLIER_ROWS" not in out else f"EARLIER_ROWS_{len(out)}"] = m.group(0)
        return out


RULES = """\
When a message ends with TASK: RESTATE, do not write SQL. Write the NEW MESSAGE as one complete question that could be \
asked on its own.

- A message that changes the LAST QUESTION is the LAST QUESTION with only that change. Everything it does not change \
stays: the measure, every column shown, the app or site, the place, the ISP, the real dates, the number of rows.
- A new value replaces the old one of its kind: a city replaces the city, an app the app, a period the period, a \
measure the sorting. Two values stand side by side only when the message says compare, both, or versus.
- "and <place>?", "and <app>?", "what about <place>?" mean that one INSTEAD of the old one.
- "also", "add", "include", "with" add columns to the ones already shown.
- A complaint or correction is the LAST QUESTION again, put right, with everything it had.
- Earlier questions are history. Use one only when the message points at it ("back to the Multan one").
- Period words in the NEW MESSAGE (yesterday, last week, this month, last 10 days) are copied as they are, never turned \
into dates.
- A message without a period keeps the dates of the question it builds on. "Corresponding", "same time" mean those dates.
- A new subject that is complete by itself is copied as it is, without the old app, place or ISP; only missing dates \
are taken over.
- Keep every number, name, id and date the person wrote. Invent none.
- Name values from the last answer only when there are three or fewer; otherwise write "the 10 users of the last answer".

ROWS says whether the question is limited to rows of the last answer:
- new: a new subject
- none: it builds on the conversation but is not limited to certain rows (another place, period, filter, measure, limit)
- all: it is about exactly the people or things listed in the last answer
- 1 or 2,3: those rows

Examples (LAST QUESTION / NEW MESSAGE -> reply)
Top 10 websites in Multan on 4 Nov 2026 by connections / and quetta? ->
ROWS: none
QUESTION: Top 10 websites in Quetta on 4 Nov 2026 by connections
Top 10 websites in Quetta on 4 Nov 2026 by connections / the day before ->
ROWS: none
QUESTION: Top 10 websites in Quetta on 3 Nov 2026 by connections
Top 10 websites in Quetta on 3 Nov 2026 by connections / now by data ->
ROWS: none
QUESTION: Top 10 websites in Quetta on 3 Nov 2026 by data volume, with connections
Top 10 websites in Quetta on 3 Nov 2026 by data volume, with connections / how about a comparison with sialkot ->
ROWS: none
QUESTION: Top 10 websites in Quetta and in Sialkot on 3 Nov 2026 by data volume, with connections, each city separately
Top 5 Netflix users in Peshawar from 1 to 7 Nov 2026 by data / also their imsi ->
ROWS: all
QUESTION: Top 5 Netflix users in Peshawar from 1 to 7 Nov 2026 by data, with data volume and IMSI
Top 5 Netflix users in Peshawar from 1 to 7 Nov 2026 by data, with data volume and IMSI / what else does the second one use ->
ROWS: 2
QUESTION: Which apps does the second user of the last answer use most by data from 1 to 7 Nov 2026?
Users of each ISP in Sargodha on 5 Nov 2026 / number of blocked connections in the whole country that day ->
ROWS: new
QUESTION: Number of blocked connections in the whole country on 5 Nov 2026
Top 5 ISPs in Sahiwal on 2 Nov 2026 by users / how many people used zoom in swat yesterday ->
ROWS: new
QUESTION: How many people used Zoom in Swat yesterday?
Top 20 Netflix users in Swat from 5 to 8 Nov 2026 by data / address of this user "acct99887766" ->
ROWS: none
QUESTION: What is the address of the user "acct99887766" from 5 to 8 Nov 2026?
Address of the user "acct99887766" from 5 to 8 Nov 2026 / list 5 more users near him ->
ROWS: none
QUESTION: List the 5 users nearest to the user "acct99887766", with their address, from 5 to 8 Nov 2026
Average data per user in Gujrat on 6 Nov 2026 / you forgot the connections ->
ROWS: none
QUESTION: Average data and average connections per user in Gujrat on 6 Nov 2026

Reply to TASK: RESTATE with exactly the two lines ROWS and QUESTION, in English.\
"""


def _short(text: str, n: int) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= n else text[: n - 1] + "…"


def _exchanges(turns: list[dict]) -> list[tuple[dict | None, dict | None]]:
    out, pending = [], None
    for m in turns:
        if m.get("role") == "user":
            if pending:
                out.append((pending, None))
            pending = m
        else:
            out.append((pending, m))
            pending = None
    if pending:
        out.append((pending, None))
    return out


def conversation(turns: list[dict], sql: bool = False) -> list[str]:
    """The conversation for the AI: every exchange named, the latest ones in detail."""
    pairs = _exchanges(turns)[-(OLDER + DETAILED):]
    lines = []
    detailed_from = len(pairs) - DETAILED
    last = max((i for i, (_, ai) in enumerate(pairs) if (ai or {}).get("kind") == "result"), default=-1)
    for i, (user, ai) in enumerate(pairs):
        asked = _short((user or {}).get("content", ""), 300)
        d = (ai or {}).get("data") or {}
        kind = (ai or {}).get("kind")
        n = f"[{i + 1}]"
        if kind == "result":
            lines.append(f"{n}{' LAST' if i == last else ''} Person: {asked}")
            understood = d.get("understood") or d.get("title", "")
            lines.append(f"    Answered: {_short(understood, 300)}")
            if i >= detailed_from:
                res = d.get("result") or {}
                cols = [c["name"] for c in res.get("columns", [])]
                rows = res.get("rows") or []
                period = next((a.get("value") for a in d.get("assumptions") or []
                               if a.get("label", "").lower() == "period"), "")
                if period:
                    lines.append(f"    Period: {period}")
                if cols:
                    show = 5 if i == last else 2
                    lines.append(f"    Result: {res.get('row_count', len(rows))} rows with columns {', '.join(cols)}")
                    lines += [f"      row {k + 1}: " + ", ".join(_short(v, 60) for v in r)
                              for k, r in enumerate(rows[:show])]
                if sql and i == last:
                    lines.append("    SQL:\n" + (d.get("sql") or ""))
        elif kind in ("clarify", "cannot_answer", "reply"):
            lines.append(f"{n} Person: {asked}")
            lines.append(f"    Assistant replied: {_short(ai.get('content', ''), 200)}")
        elif user:
            lines.append(f"{n} Person: {asked}  (no answer was given)")
    return lines


_QUESTION = re.compile(r"^\W*QUESTION\W*:\s*(.+)$", re.I | re.M)
_ROWS = re.compile(r"^\W*ROWS\W*:\s*(.+)$", re.I | re.M)


def parse(text: str) -> tuple[str, str, bool] | None:
    """(complete question, rows, related) from the AI's three lines; None when it did not give a question."""
    q = _QUESTION.search(text or "")
    if not q:
        return None
    question = q.group(1).strip().strip("*`\"").strip()
    if len(question) < 3 or re.search(r"(?i)\bselect\b.+\bfrom\b", question):
        return None
    rows = (m.group(1).strip().lower().strip("*`.<> ") if (m := _ROWS.search(text)) else "none")
    return question, rows, not rows.startswith("new")


# "which of them", "among these users": the rows of the last answer, whatever the AI made of it.
_THEM = re.compile(r"(?i)\b(of|among|amongst|from|out of|between)\s+(them|these|those|the above)\b(?!\s+(dates?|days?|columns?|periods?))"
                   r"|\b(inme|in me|un me|unme|in mein)\s*se\b")


def picked_rows(spec: str, n: int) -> list[int] | None:
    """'all' -> every row, '2,3' -> [1, 2], 'none' -> None. Row numbers outside the result are dropped."""
    s = (spec or "").lower()
    if not s or s.startswith(("none", "new")) or s in ("-", "n/a", "no"):
        return None
    if "all" in s:
        return list(range(n))
    nums = []
    for a, b in re.findall(r"(\d+)(?:\s*(?:-|to|–)\s*(\d+))?", s):
        nums += range(int(a), int(b or a) + 1)
    return [i - 1 for i in dict.fromkeys(nums) if 1 <= i <= n] or None


def last_question(turns: list[dict]) -> str:
    """How things stand: the last answered question, complete."""
    for m in reversed(turns):
        d = m.get("data") or {}
        if m.get("role") == "assistant" and m.get("kind") == "result":
            return _short(d.get("understood") or d.get("title") or "", 300)
        if m.get("role") == "assistant" and m.get("kind") == "clarify" and d.get("base_question"):
            return _short(d["base_question"], 300) + f" (the assistant asked: {_short(m.get('content', ''), 120)})"
    return "none"


def is_offered(question: str, turns: list[dict]) -> bool:
    """A clicked choice: the app wrote it as a complete question already."""
    q = " ".join((question or "").lower().split()).rstrip("?. ")
    for m in turns[-6:]:
        d = m.get("data") or {}
        offered = [c.get("question") for c in d.get("choices") or []] + [d.get("default_question")]
        offered += [o.get("question") for g in d.get("questions") or [] for o in g.get("options") or []]
        if any(o and " ".join(str(o).lower().split()).rstrip("?. ") == q for o in offered):
            return True
    return False


def own_period(typed: str, complete: str, data_range: dict) -> str:
    """'yesterday', 'last week' in the person's own words are worked out by the app, never by the AI: it counted
    "yesterday" from the last answer's end date (2026-12-01: 8 Nov instead of 9 Nov)."""
    from . import agent

    found = agent.question_period(typed, data_range)
    if not found or found[0].startswith("no period"):
        return complete
    _, start, end = found
    if agent.question_period(complete, data_range) == found:
        return complete
    when = f"{'on' if start == end else 'from'} {agent._fmt_period(start, end)}"
    text = agent._RELATIVE_PERIOD.sub(" ", agent._MONTH_PHRASE.sub(" ", agent._DATE_PHRASE.sub(" ", complete)))
    end_mark = "?" if complete.rstrip().endswith("?") else ""
    return f"{' '.join(text.split()).rstrip(' ?.,')} {when}{end_mark}"


def named_people(text: str) -> set[str]:
    """Every identifier (subscriber, phone, IP, IMSI, IMEI) written in a text, in its stored forms."""
    from . import catalog

    return {v for e in catalog.entities(text) if e.kind in ("subscriber", "ip", "imsi", "imei") for v in [e.name, *e.values]}


def same_people(refs: list[dict], typed: str, complete: str) -> list[dict]:
    """Rows of the last answer, unless the message itself names somebody else. 2026-12-01: 'address of this user
    "TXF23365423"' was answered for row 1 of the last answer, another person."""
    named = named_people(typed) or named_people(complete)
    if not refs or not named or refs[0]["column"] not in ("subscriber_id", "client_ip", "imsi", "imei"):
        return refs
    keep = [v for v in refs[0]["values"] if v in named]
    return [{**refs[0], "values": keep, "single": len(keep) == 1}] if keep else []


_INSTEAD = re.compile(r"(?i)^\s*(and|aur|what about|how about|same for|same in|now for|now in|for|in)\b")
_TOGETHER = re.compile(r"(?i)\b(compare|comparison|vs|versus|both|also|too|together|with|plus|as well|along|add|include)\b")


def one_place(typed: str, complete: str) -> str:
    """"and in gujranwala?" asks for Gujranwala instead of the last city. The AI now and then keeps both ("in Multan and
    in Gujranwala"); only words such as compare, both, also put two side by side."""
    from . import concepts

    if not _INSTEAD.search(typed) or _TOGETHER.search(typed):
        return complete
    new, all_ = concepts.cities_in(typed), concepts.cities_in(complete)
    old = [c for c in all_ if c not in new]
    if len(new) != 1 or len(old) != 1 or new[0] not in all_:
        return complete
    n, o = re.escape(new[0]), re.escape(old[0])
    joined = re.compile(rf"(?i)\b(in\s+|from\s+|of\s+|for\s+)?(?:{o}\s*(?:,|and|&|,\s*and)\s*(?:in\s+|from\s+|of\s+|for\s+)?{n}"
                        rf"|{n}\s*(?:,|and|&|,\s*and)\s*(?:in\s+|from\s+|of\s+|for\s+)?{o})\b")
    return " ".join(joined.sub(lambda m: (m.group(1) or "") + new[0], complete).split())


def carried_period(complete: str, turns: list[dict], data_range: dict) -> str:
    """A question without a period keeps the dates of the last answer (the AI often leaves them out)."""
    from . import agent

    found = agent.question_period(complete, data_range)
    if found is None or not found[0].startswith("no period"):
        return complete
    last = next((m for m in reversed(turns) if m.get("role") == "assistant" and m.get("kind") == "result"), None)
    span = agent.sql_period(((last or {}).get("data") or {}).get("sql") or "")
    if not span:
        return complete
    mark = "?" if complete.rstrip().endswith("?") else ""
    when = f"{'on' if span[0] == span[1] else 'from'} {agent._fmt_period(*span)}"
    return f"{complete.rstrip(' ?.,')} {when}{mark}"


_SHORT_SYSTEM = ("You read conversations in a telecom data analysis tool and restate a person's newest message as one "
                 "complete question.")


def read(question: str, turns: list[dict], cfg: LLMConfig, data_range: dict, system: str = "") -> Talk:
    """The message read in its conversation. Falls back to the message itself when the AI gives nothing usable."""
    plain = Talk(question=question, asked=question, turns=turns, resolved=False)
    if not any(m.get("role") == "assistant" and m.get("kind") in ("result", "clarify") for m in turns):
        return Talk(question=question, asked=question)
    if is_offered(question, turns):
        return Talk(question=question, asked=question)
    short = lean.enabled(cfg)
    user = "\n".join([*context.context_block(data_range), "<conversation>", *conversation(turns), "</conversation>",
                      *([] if short and system else [RULES]), f"LAST QUESTION: {last_question(turns)}",
                      f"NEW MESSAGE: {question}", "TASK: RESTATE"])
    if short:
        user = shorthand.compress(user)
    try:
        # With a self-hosted model the same system text as the query step: its reading is cached, and a different
        # text would push the data guide out of the cache (29 s to read again).
        session = llm.open_session(cfg, system if short and system else _SHORT_SYSTEM, [], user)
        session.max_tokens = 220
        if short:
            session.temperature = 0.0
        turn = session.send()
    except LLMError as e:
        log.warning("the conversation could not be read: %s", e)
        return plain
    log.info("conversation read: %s %s", getattr(session, "timing", None), turn.usage)
    got = parse(turn.text)
    if not got:
        return plain
    complete, rows, related = got
    complete = carried_period(own_period(question, one_place(question, complete), data_range), turns, data_range)
    refs = []
    last = next((m for m in reversed(turns) if m.get("role") == "assistant" and m.get("kind") == "result"), None)
    if last and related:
        total = len(((last.get("data") or {}).get("result") or {}).get("rows") or [])
        picked = picked_rows(rows, total)
        if picked is None and _THEM.search(question):
            picked = picked_rows("all", total)
        if picked is not None:
            refs = same_people(context.row_references(last, picked, question), question, complete)
            if refs and refs[0]["column"] == "subscriber_id" and len(refs[0]["values"]) <= 3 and not any(
                    v in complete for v in refs[0]["values"]):
                # Named, so the person reading "Understood as" sees who is meant, and the checks hold the query to it.
                mark = "?" if complete.rstrip().endswith("?") else ""
                complete = f"{complete.rstrip(' ?.')} (subscriber {', '.join(refs[0]['values'])}){mark}"
    return Talk(question=complete, asked=question, turns=turns if related else [], refs=refs, related=related,
                timing={**(getattr(session, "timing", None) or {}), **turn.usage})
