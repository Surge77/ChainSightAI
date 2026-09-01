"""The limit on failed sign-ins, as a window and as a pair of forms.

The unit tests drive `LoginThrottle` with a clock they control, because a sliding window
tested with `time.sleep` is a test suite that takes fifteen minutes to say yes.

The integration tests post real forms and pay for real bcrypt, because the property worth
protecting is not "the counter increments" — it is that the sixth wrong password is refused
without the password being checked, and that the two doors cannot be used as ten guesses.
"""

from __future__ import annotations

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from chainsight_web.security import COOKIE_NAME
from chainsight_web.throttle import MAX_FAILURES, UNKNOWN_HOST, LoginThrottle
from conftest import ADMIN, OPERATOR, make_user

EMAIL = "ada@example.com"
HOST = "203.0.113.7"

#: A smaller limit than the application ships, so a unit test says what it means rather
#: than looping five times to reach a boundary it is not about.
LIMIT = 3
WINDOW = 900


class FakeClock:
    """A clock a test moves by hand."""

    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def a_throttle(clock: FakeClock, *, window: int = WINDOW) -> LoginThrottle:
    return LoginThrottle(max_failures=LIMIT, window_seconds=window, clock=clock)


def fail(throttle: LoginThrottle, email: str, host: str, times: int) -> None:
    for _ in range(times):
        throttle.record_failure(email, host)


class TestTheWindow:
    def test_a_pair_with_no_history_may_try(self) -> None:
        assert a_throttle(FakeClock()).retry_after(EMAIL, HOST) == 0

    def test_attempts_below_the_limit_are_still_allowed(self) -> None:
        throttle = a_throttle(FakeClock())
        fail(throttle, EMAIL, HOST, LIMIT - 1)
        assert throttle.retry_after(EMAIL, HOST) == 0

    def test_reaching_the_limit_refuses_the_next_attempt(self) -> None:
        throttle = a_throttle(FakeClock())
        fail(throttle, EMAIL, HOST, LIMIT)
        assert throttle.retry_after(EMAIL, HOST) > 0

    def test_the_wait_is_what_is_left_of_the_window(self) -> None:
        clock = FakeClock()
        throttle = a_throttle(clock)
        fail(throttle, EMAIL, HOST, LIMIT)
        clock.advance(300)
        assert throttle.retry_after(EMAIL, HOST) == WINDOW - 300

    def test_the_window_slides_rather_than_latching(self) -> None:
        clock = FakeClock()
        throttle = a_throttle(clock)
        fail(throttle, EMAIL, HOST, LIMIT)
        clock.advance(WINDOW + 1)
        assert throttle.retry_after(EMAIL, HOST) == 0

    def test_only_the_expired_half_of_a_window_is_forgotten(self) -> None:
        clock = FakeClock()
        throttle = a_throttle(clock)
        fail(throttle, EMAIL, HOST, 1)
        clock.advance(WINDOW + 1)
        fail(throttle, EMAIL, HOST, LIMIT - 1)
        assert throttle.retry_after(EMAIL, HOST) == 0

    def test_a_success_empties_the_window(self) -> None:
        throttle = a_throttle(FakeClock())
        fail(throttle, EMAIL, HOST, LIMIT)
        throttle.clear(EMAIL, HOST)
        assert throttle.retry_after(EMAIL, HOST) == 0


class TestWhatCountsAsTheSamePair:
    def test_the_address_is_matched_case_insensitively(self) -> None:
        throttle = a_throttle(FakeClock())
        fail(throttle, "Ada@Example.com ", HOST, LIMIT)
        assert throttle.retry_after(EMAIL, HOST) > 0

    def test_a_different_address_from_the_same_host_has_its_own_window(self) -> None:
        throttle = a_throttle(FakeClock())
        fail(throttle, EMAIL, HOST, LIMIT)
        assert throttle.retry_after("grace@example.com", HOST) == 0

    def test_a_different_host_for_the_same_address_has_its_own_window(self) -> None:
        throttle = a_throttle(FakeClock())
        fail(throttle, EMAIL, HOST, LIMIT)
        assert throttle.retry_after(EMAIL, "198.51.100.4") == 0

    def test_an_unnamed_host_falls_back_to_one_shared_window(self) -> None:
        throttle = a_throttle(FakeClock())
        fail(throttle, EMAIL, "", LIMIT)
        assert throttle.retry_after(EMAIL, UNKNOWN_HOST) > 0


class TestTheTableDoesNotGrowForever:
    """An internet-facing counter keyed on whatever was typed is a memory leak unless the
    expired keys go away. There is no public surface for how much is being remembered, so
    this is the one place a test reads the dictionary directly.
    """

    def test_expired_keys_are_dropped_when_they_are_read(self) -> None:
        clock = FakeClock()
        throttle = a_throttle(clock)
        fail(throttle, EMAIL, HOST, 1)
        clock.advance(WINDOW + 1)
        throttle.retry_after(EMAIL, HOST)
        assert throttle._failures == {}

    def test_a_flood_of_addresses_is_pruned_rather_than_accumulated(self) -> None:
        clock = FakeClock()
        throttle = a_throttle(clock)
        for index in range(11_000):
            throttle.record_failure(f"nobody-{index}@example.com", HOST)
        clock.advance(WINDOW + 1)
        throttle.record_failure("one-more@example.com", HOST)
        assert len(throttle._failures) == 1


class TestTheSignInForms:
    """Five wrong passwords, then the sixth attempt, through the real forms."""

    @staticmethod
    def _wrong(client: TestClient, path: str, email: str, times: int) -> None:
        for _ in range(times):
            client.post(path, data={"email": email, "password": "not the password"})

    def test_the_attempt_after_the_limit_is_refused(
        self, client: TestClient, sessions: sessionmaker[Session]
    ) -> None:
        make_user(sessions, *OPERATOR)
        self._wrong(client, "/login", OPERATOR[0], MAX_FAILURES)

        refused = client.post("/login", data={"email": OPERATOR[0], "password": "wrong again"})
        assert refused.status_code == 429
        assert refused.headers["Retry-After"].isdigit()

    def test_a_throttled_attempt_is_refused_even_with_the_right_password(
        self, client: TestClient, sessions: sessionmaker[Session]
    ) -> None:
        """The password is never checked on that path, which is what makes the limit worth
        having: the expensive half of a sign-in is the half an attacker wants to buy.
        """
        make_user(sessions, *OPERATOR)
        self._wrong(client, "/login", OPERATOR[0], MAX_FAILURES)

        response = client.post("/login", data={"email": OPERATOR[0], "password": OPERATOR[1]})
        assert response.status_code == 429
        assert COOKIE_NAME not in response.cookies

    def test_an_unknown_address_is_throttled_the_same_way(self, client: TestClient) -> None:
        """Otherwise the limit answers the question the login form refuses to: reach it and
        the address has an account, never reach it and it does not.
        """
        self._wrong(client, "/login", "nobody@example.com", MAX_FAILURES)

        refused = client.post("/login", data={"email": "nobody@example.com", "password": "x"})
        assert refused.status_code == 429

    def test_signing_in_clears_the_window(
        self, client: TestClient, sessions: sessionmaker[Session]
    ) -> None:
        make_user(sessions, *OPERATOR)
        self._wrong(client, "/login", OPERATOR[0], MAX_FAILURES - 1)

        welcomed = client.post("/login", data={"email": OPERATOR[0], "password": OPERATOR[1]})
        assert welcomed.status_code == 303

        wrong = client.post("/login", data={"email": OPERATOR[0], "password": "wrong"})
        assert wrong.status_code == 400

    def test_the_two_doors_share_one_window(
        self, client: TestClient, sessions: sessionmaker[Session]
    ) -> None:
        """Two forms against one account is one account of guesses, not two."""
        make_user(sessions, *ADMIN, admin=True)
        self._wrong(client, "/login", ADMIN[0], MAX_FAILURES)

        refused = client.post("/admin/login", data={"email": ADMIN[0], "password": ADMIN[1]})
        assert refused.status_code == 429

    def test_an_operator_refused_at_the_admin_door_counts_as_a_failure(
        self, client: TestClient, sessions: sessionmaker[Session]
    ) -> None:
        """The refusal has to cost what a wrong password costs. If it did not, the limit
        would become the oracle the admin form is written to avoid: credentials that are
        never throttled are credentials that were right and a role that was missing.
        """
        make_user(sessions, *OPERATOR)
        for _ in range(MAX_FAILURES):
            client.post("/admin/login", data={"email": OPERATOR[0], "password": OPERATOR[1]})

        refused = client.post("/admin/login", data={"email": OPERATOR[0], "password": OPERATOR[1]})
        assert refused.status_code == 429
