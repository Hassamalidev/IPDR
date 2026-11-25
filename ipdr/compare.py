"""Do two query results say the same thing?

Used by the second-opinion check: two independently written queries for one question should give the same
answer even when their column names, units (GB / MB / bytes, hours / ms, percent / fraction), rounding or extra
columns differ. Anything that cannot be matched counts as a disagreement, so a disagreement only costs a closer look.
"""
from __future__ import annotations

import math
import re

_SCALES = [1, 1e3, 1e6, 1e9, 1e12, 1e-3, 1e-6, 1e-9, 1e-12, 60, 1 / 60, 3600, 1 / 3600, 6e4, 1 / 6e4, 3.6e6, 1 / 3.6e6,
           100, 0.01]


def _is_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and not (isinstance(v, float) and math.isnan(v))


def _shown_tol(v) -> float:
    if not isinstance(v, float):
        return 0.5
    text = repr(v)
    decimals = len(text.split(".")[1]) if "." in text and "e" not in text else 0
    return 0.5 * 10 ** (-decimals)


def same_number(a, b) -> bool:
    """True when a and b are the same quantity in some unit, allowing for the rounding either one shows."""
    if not (_is_num(a) and _is_num(b)):
        return False
    if a == b:
        return True
    for s in _SCALES:
        x = a * s
        tol = max(0.005 * max(abs(x), abs(b)), _shown_tol(a) * s * 1.001, _shown_tol(b) * 1.001, 1e-12)
        if abs(x - b) <= tol:
            return True
    return False


def _key(v) -> str:
    if _is_num(v):
        return repr(float(v))
    s = str(v).strip().lower()
    m = re.fullmatch(r"(\d{4}-\d{2}-\d{2})(?:[ t]00:00:00)?", s)
    if m:
        return m.group(1)
    return s[:-9] if s.endswith(" pakistan") and len(s) > 9 else s


def _text_columns(res) -> list[int]:
    out = []
    for i in range(len(res.columns)):
        vals = [r[i] for r in res.rows[:20]]
        if vals and all(isinstance(v, str) for v in vals):
            out.append(i)
    return out


def _fmt(nums: list) -> str:
    return " / ".join(f"{v:,.2f}".rstrip("0").rstrip(".") if isinstance(v, float) else f"{v:,}" for v in nums[:3])


def _numbers(row) -> list:
    return [v for v in row if _is_num(v)]


def agree(a, b, k: int = 10) -> tuple[bool, str]:
    """(True, '') when results a and b give the same answer; otherwise (False, a short reason)."""
    ra, rb = a.rows or [], b.rows or []
    if not ra and not rb:
        return True, ""
    if not ra or not rb:
        return False, "one query returned no rows"
    if (len(ra) == 1) != (len(rb) == 1):
        return False, f"one returned {len(ra)} row(s), the other {len(rb)}"
    if len(ra) == 1:
        na, nb = _numbers(ra[0]), _numbers(rb[0])
        if not na or not nb:
            ta = {_key(v) for v in ra[0]}
            tb = {_key(v) for v in rb[0]}
            return (bool(ta & tb), "" if ta & tb else "different values")
        small, other = (na, nb) if len(na) <= len(nb) else (nb, na)
        for x in small:
            if not any(same_number(x, y) for y in other):
                return False, f"one gave {_fmt(na)}, the other {_fmt(nb)}"
        return True, ""
    # several rows: match the row names, then the numbers for the same names
    best = None
    for ia in _text_columns(a) or range(len(a.columns)):
        keys_a = [_key(r[ia]) for r in ra[:k]]
        for ib in _text_columns(b) or range(len(b.columns)):
            keys_b = [_key(r[ib]) for r in rb[:k]]
            overlap = len(set(keys_a) & set(keys_b))
            if best is None or overlap > best[0]:
                best = (overlap, ia, ib, keys_a, keys_b)
    if best is None:
        return False, "no comparable columns"
    overlap, ia, ib, keys_a, keys_b = best
    n = min(len(keys_a), len(keys_b))
    if overlap < n:
        return False, f"different rows ({keys_a[:3]} vs {keys_b[:3]})"
    map_b = {_key(r[ib]): r for r in rb}
    common = [r for r in ra[:k] if _key(r[ia]) in map_b]
    num_cols_a = [i for i in range(len(a.columns)) if i != ia and any(_is_num(r[i]) for r in common)]
    num_cols_b = [i for i in range(len(b.columns)) if i != ib and any(_is_num(map_b[_key(r[ia])][i]) for r in common)]
    if not num_cols_a or not num_cols_b:
        return True, ""
    for i in num_cols_a:
        for j in num_cols_b:
            if all(same_number(r[i], map_b[_key(r[ia])][j]) for r in common):
                return True, ""
    return False, "same rows, different numbers"
