"""The delivery code is six digits a buyer can read out, and wrong guesses
at it are capped -- see app/deliveries/pod_code.py."""

from unittest.mock import patch

import pytest

from app.deliveries import pod_code
from app.libs.errors import ValidationError


class FakeRedis:
    def __init__(self):
        self.store = {}

    def get(self, key):
        return self.store.get(key)

    def incr(self, key):
        self.store[key] = int(self.store.get(key, 0)) + 1
        return self.store[key]

    def expire(self, key, seconds):
        pass

    def delete(self, key):
        self.store.pop(key, None)


@pytest.fixture
def redis():
    fake = FakeRedis()
    with patch.object(pod_code, "redis_client", fake):
        yield fake


def test_new_code_is_six_digits_and_keeps_leading_zeros():
    with patch.object(pod_code.secrets, "randbelow", return_value=42):
        assert pod_code.new_delivery_code() == "000042"
    for _ in range(50):
        code = pod_code.new_delivery_code()
        assert len(code) == 6 and code.isdigit()


def test_matches_ignoring_spaces_and_hyphens(redis):
    pod_code.check_delivery_code("ORD_1", "482913", "482 913")
    pod_code.check_delivery_code("ORD_1", "482913", "482-913")


def test_codes_issued_as_uuids_still_match(redis):
    legacy = "eb0f61aa-9663-4bc1-bada-575752ca750e"
    pod_code.check_delivery_code("ORD_1", legacy, legacy.upper())


def test_wrong_code_is_rejected_and_counted(redis):
    with pytest.raises(ValidationError):
        pod_code.check_delivery_code("ORD_1", "482913", "000000")
    assert redis.store["pod_code_attempts:ORD_1"] == 1


def test_locks_after_five_wrong_codes_even_for_the_right_one(redis):
    for _ in range(pod_code.MAX_WRONG_ATTEMPTS):
        with pytest.raises(ValidationError):
            pod_code.check_delivery_code("ORD_1", "482913", "111111")
    with pytest.raises(ValidationError) as locked:
        pod_code.check_delivery_code("ORD_1", "482913", "482913")
    assert locked.value.status_code == 429


def test_right_code_clears_the_count(redis):
    with pytest.raises(ValidationError):
        pod_code.check_delivery_code("ORD_1", "482913", "111111")
    pod_code.check_delivery_code("ORD_1", "482913", "482913")
    assert "pod_code_attempts:ORD_1" not in redis.store


def test_fails_open_when_redis_is_down():
    class Down:
        def __getattr__(self, name):
            raise ConnectionError("redis down")

    with patch.object(pod_code, "redis_client", Down()):
        pod_code.check_delivery_code("ORD_1", "482913", "482913")
        with pytest.raises(ValidationError):
            pod_code.check_delivery_code("ORD_1", "482913", "000000")
