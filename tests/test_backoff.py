from backend.config import settings
from backend.services.jobs import backoff_delay


def test_backoff_grows_exponentially():
    # base=30, factor=4 -> 30s, 120s, 480s (before jitter)
    assert 24 <= backoff_delay(1) <= 36
    assert 96 <= backoff_delay(2) <= 144
    assert 384 <= backoff_delay(3) <= 576


def test_backoff_is_jittered():
    # Identical delays would make a batch of co-failing jobs retry in lockstep.
    delays = {backoff_delay(1) for _ in range(50)}
    assert len(delays) > 1


def test_backoff_respects_configured_base():
    expected = settings.retry_base_delay
    assert 0.8 * expected <= backoff_delay(1) <= 1.2 * expected
