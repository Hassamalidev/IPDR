"""The short reply form used with self-hosted models.

A self-hosted model writes about 15 tokens a second, one request at a time, so an answer costs what it writes
(measured 2026-12-01: the data guide is cached and read in under a second, while a reply as a tool call was 300-400
tokens, 20-27 s). In this form the model writes the question it understood, the SQL, a title and one sentence: about
half of that, with no JSON escaping, and the SQL comes first so it can run while the rest is still being written.

    UNDERSTOOD: <the complete question>
    ```sql
    SELECT ...
    ```
    TITLE: <heading>
    NOTE: <one sentence>
"""
from __future__ import annotations

import re

from . import context, shorthand
from .config import settings
from .llm import LLMConfig

SELF_HOSTED = ("ollama", "custom", "lmstudio", "vllm", "llamacpp")


def enabled(cfg: LLMConfig) -> bool:
    mode = (settings.reply_style or "auto").lower()
    if mode in ("tools", "full"):
        return False
    if mode in ("lean", "short"):
        return True
    return cfg.provider in SELF_HOSTED


REPLY_FORM = """\
Reply
Reply in exactly this form, with nothing before, between or after the parts:
UNDERSTOOD: <the question as you understood it: one clear, complete English sentence with real dates and names>
```sql
<the final SELECT>
```
TITLE: <a short heading for the result, e.g. Most used apps, Karachi, 31 Oct to 9 Nov>
NOTE: <one sentence for a reader who does not know SQL: what is counted, how, and any choice you made that the \
question did not state>

Write the SQL once, without comments and without trying versions. The system runs it and sends back any error or \
problem it finds.
Instead of that form, and only when it applies, reply with one line:
- LOOKUP: <column> = <text>   when a name is not under <resolved> and you need its exact stored spelling.
- ASK: <one short question> | <a complete question for the first option> | <a complete question for the second>   only \
when no sensible default exists and a wrong guess would change the answer.
- CANNOT: <what the data does not hold, and what it can answer instead>   only when the data does not hold what is \
needed (device models, roaming, age, gender), or the question is not about this data.\
"""


def instructions() -> str:
    """The query instructions with the tool-calling parts replaced by the short reply form."""
    text = context.SQL_INSTRUCTIONS
    head, _, _ = text.partition("\nStatus\n")
    head = re.sub(r"Look up any other place.*?in parallel when you can\.",
                  "Use the exact stored values (WhatsApp is stored as 'WhatsAPP'). One app often has several labels; "
                  "include all of them.", head, flags=re.S)
    head = re.sub(r"7\. Call submit_answer as soon.*?in plain text\.",
                  "7. Reply as soon as you have worked out the SQL. Think silently: every written word costs the "
                  "person waiting time.", head, flags=re.S)
    head = head.replace("directly, without find_values", "directly")
    head = re.sub(r'Use "cannot_answer" only when no', "Reply CANNOT only when no", head)
    return f"{head.rstrip()}\n\n{REPLY_FORM}"


def system_prompt(dictionary_text: str) -> str:
    from . import dialogue

    return (f"{instructions()}\n\n<data_dictionary>\n{dictionary_text}</data_dictionary>\n\n"
            f"<restating_a_message>\n{dialogue.RULES}\n</restating_a_message>")


_SQL = re.compile(r"```\s*(?:sql|clickhouse)?\s*\n?\s*((?:WITH|SELECT)\b.*?)```", re.I | re.S)
_SQL_OPEN = re.compile(r"```\s*(?:sql|clickhouse)?\s*\n?\s*((?:WITH|SELECT)\b.*)", re.I | re.S)
_SQL_BARE = re.compile(r"^\s*((?:WITH\s+\w+\s+AS|SELECT)\b.*?)(?=^\s*\**(?:TITLE|NOTE)\**\s*:|\Z)", re.I | re.M | re.S)
_LINE = r"^\W{{0,4}}{0}\W{{0,3}}:\s*(.+?)\s*$"
_UNDERSTOOD, _TITLE, _NOTE, _ASK, _CANNOT, _LOOKUP = (
    re.compile(_LINE.format(w), re.I | re.M) for w in ("UNDERSTOOD", "TITLE", "NOTE", "ASK", "CANNOT", "LOOKUP"))


def finished_sql(text: str) -> str:
    """The SQL as soon as its closing fence has arrived (the rest of the reply may still be on its way)."""
    m = _SQL.search(text or "")
    return m.group(1).strip().rstrip(";").strip() if m else ""


def plain_sql(sql: str, names: dict[str, str] | None = None) -> str:
    """The AI's SQL with its short names filled in; a name that does not exist is left for the run to report."""
    try:
        return shorthand.expand(sql, names)
    except shorthand.ShorthandError:
        return sql


def _clean(m) -> str:
    return m.group(1).strip().strip("*`").strip() if m else ""


def lookup(text: str) -> tuple[str, str] | None:
    m = _LOOKUP.search(text or "")
    if not m or finished_sql(text):
        return None
    column, _, value = m.group(1).partition("=")
    return column.strip(" `'\""), value.strip(" `'\"")


def parse(text: str, names: dict[str, str] | None = None) -> dict | None:
    """The reply as the same plan a submit_answer tool call would give; None when it holds no answer."""
    text = text or ""
    sql = finished_sql(text)
    if not sql and (m := _SQL_OPEN.search(text) or _SQL_BARE.search(text)):
        sql = re.split(r"(?im)^\s*\**(?:TITLE|NOTE)\**\s*:", m.group(1))[0].strip().rstrip("`;").strip()
    plan = {"understood": _clean(_UNDERSTOOD.search(text)), "status": "ok", "title": _clean(_TITLE.search(text)),
            "sql": sql, "explanation": _clean(_NOTE.search(text)), "assumptions": [], "chart": {}, "message": "",
            "choices": []}
    if sql:
        if not plan["title"] and plan["understood"]:
            plan["title"] = plan["understood"].rstrip("?. ")[:90]
        try:
            plan["sql"] = shorthand.expand(sql, names)
        except shorthand.ShorthandError as e:
            plan["bad_name"] = str(e)
        return plan
    if (m := _CANNOT.search(text)):
        return {**plan, "status": "cannot_answer", "message": _clean(m)}
    if (m := _ASK.search(text)):
        ask, *options = [p.strip() for p in _clean(m).split("|")]
        return {**plan, "status": "clarify", "message": ask,
                "choices": [{"label": o[:48], "question": o} for o in options if o]}
    return None


def feedback(text: str) -> str:
    """A correction request in this form: the tools do not exist here, and only the changed parts are needed."""
    t = shorthand.compress(text or "")
    t = re.sub(r",?\s*(?:test it(?: with run_sql)?|test|and test it)(?=,| and submit)", "", t)
    t = re.sub(r"(?:,?\s*and|,?\s*then)?\s*\b(?:submit|resubmit)(?: it)?(?: again)?\b(?=[.,;]|$| and say)",
               " and reply again", t)
    return (f"{t}\nReply with UNDERSTOOD, the corrected ```sql block and TITLE in the same form. Change only what is needed.")
