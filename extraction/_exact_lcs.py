"""Exact longest common subsequence lengths with optional pair exclusion."""

from contextvars import ContextVar
from functools import lru_cache, wraps

_remaining = ContextVar("lcs_work", default=None)


class LcsBudgetError(Exception):
    pass


def bounded_replay(func):
    """Share one allowance for line scans and 4096-bit operations across nested checks."""
    @wraps(func)
    def run(*args, **kwargs):
        if _remaining.get() is not None:
            return func(*args, **kwargs)
        token = _remaining.set(4_500_000)
        try:
            return func(*args, **kwargs)
        except LcsBudgetError:
            return False
        finally:
            _remaining.reset(token)
    return run


def charge(work):
    if (available := _remaining.get()) is not None:
        if work > available:
            raise LcsBudgetError
        _remaining.set(available - work)


def line_positions(lines):
    positions = {}
    for i, line in enumerate(lines):
        positions.setdefault(line, []).append(i)
    return positions


def _lcs_prefix(left, right, forbid=None, *, checkpoints=()):
    """Each set bit marks an increase in LCS length along the final row."""
    blocks = (len(left) + 4095) // 4096
    charge(len(left) + blocks * len(right))
    positions = line_positions(left)

    @lru_cache(maxsize=256)
    def mask(line):
        indices = positions.get(line, ())
        charge(blocks * len(indices))
        return sum(1 << i for i in indices)

    row, saved = 0, {}
    for j, line in enumerate(right):
        if j in checkpoints:
            saved[j] = row
        matches = mask(line)
        if forbid and j == forbid[1]:
            matches &= ~(1 << forbid[0])
        union = row | matches
        row = union & ~(union - ((row << 1) | 1))

    def length(end, stop=None):
        charge(blocks)
        return ((row if stop is None else saved[stop]) & ((1 << end) - 1)).bit_count()

    return length


def _bitparallel_lcs_len(left, right, forbid=None):
    return _lcs_prefix(left, right, forbid)(len(left))


def _trim_lcs_edges(left, right, forbid):
    n, m = len(left), len(right)
    prefix_limit = min(forbid or (n, m))
    pref = 0
    while pref < prefix_limit and left[pref] == right[pref]:
        pref += 1
    suffix_limit = min(n, m) - pref if forbid is None else min(n - forbid[0], m - forbid[1]) - 1
    suff = common_suffix(left, right, suffix_limit)
    return left[pref:n - suff], right[pref:m - suff], pref + suff, forbid and (forbid[0] - pref, forbid[1] - pref)


def common_suffix(left, right, limit):
    suff = 0
    while suff < limit and left[-1 - suff] == right[-1 - suff]:
        suff += 1
    return suff


def _exact_lcs_len(left, right, forbid: tuple[int, int] | None = None) -> int:
    charge(len(left) + len(right))
    if forbid is not None and left[forbid[0]] != right[forbid[1]]:
        forbid = None
    left, right, matched, forbid = _trim_lcs_edges(left, right, forbid)
    if not left or not right:
        return matched
    common = set(left) & set(right)
    if forbid is not None:
        i, j = forbid
        forbid = sum(h in common for h in left[:i]), sum(h in common for h in right[:j])
    left, right = ([h for h in seq if h in common] for seq in (left, right))
    left, right, extra, forbid = _trim_lcs_edges(left, right, forbid)
    return matched + extra + (_bitparallel_lcs_len(left, right, forbid) if left and right else 0)


def _lcs_through(base, current, b, t):
    return 1 + _exact_lcs_len(base[:b], current[:t]) + _exact_lcs_len(base[b + 1:], current[t + 1:])
