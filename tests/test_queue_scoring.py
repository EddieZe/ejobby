"""Queue score ordering — the part that decides which job runs next."""

from backend.models import MAX_PRIORITY, MIN_PRIORITY
from backend.queue import decode_member, encode_member, ready_score


def test_higher_priority_sorts_first():
    # Workers take the lowest score, so higher priority must produce a lower score.
    high = ready_score(10, at_ms=1_700_000_000_000)
    low = ready_score(0, at_ms=1_700_000_000_000)
    assert high < low


def test_same_priority_is_fifo():
    earlier = ready_score(5, at_ms=1_700_000_000_000)
    later = ready_score(5, at_ms=1_700_000_001_000)
    assert earlier < later


def test_priority_dominates_age():
    # A brand new high-priority job still beats a very old low-priority one.
    old_low = ready_score(0, at_ms=1_000_000_000_000)
    new_high = ready_score(1, at_ms=1_700_000_000_000)
    assert new_high < old_low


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
