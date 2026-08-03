"""Queue score ordering — the part that decides which job runs next."""

from backend.models import MAX_PRIORITY, MIN_PRIORITY
from backend.queue import decode_member, encode_member, ready_score


# The three orderings this file used to assert on scores directly — higher
# priority first, FIFO within a priority, priority beating age — are covered
# observably in test_priority.py, which asserts the order jobs are actually
# delivered and executed in. Asserting the arithmetic as well was the same claim
# twice, and the weaker of the two.
#
# What remains here is the part no ordering test can reach: the numeric bound the
# scheme depends on.


def test_scores_stay_exactly_representable():
    # Beyond 2^53 float64 loses integer precision and FIFO ordering breaks.
    for priority in (MIN_PRIORITY, 0, MAX_PRIORITY):
        score = ready_score(priority, at_ms=1_700_000_000_000)
        assert abs(score) < 2**53


def test_member_roundtrip():
    for priority in (MIN_PRIORITY, -1, 0, 7, MAX_PRIORITY):
        member = encode_member("b3f1c2e4-0000-0000-0000-000000000000", priority)
        job_id, decoded = decode_member(member)
        assert job_id == "b3f1c2e4-0000-0000-0000-000000000000"
        assert decoded == priority
