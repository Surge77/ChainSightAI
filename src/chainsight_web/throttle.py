"""How many times a password may be got wrong, and what the wrong answer costs.

bcrypt makes one guess expensive. It does nothing about a million of them, and until this
module existed the sign-in forms would check as many passwords as anybody cared to post.
That was defensible while the application bound to localhost; it stops being defensible the
moment it has a public URL, which is what `Dockerfile` gives it.

**Failures are counted, successes are not.** A window that filled up on correct logins
would lock out the one person using the application properly. Only an attempt that failed
to sign somebody in is recorded, and a sign-in that succeeds empties the window.

**The count is keyed on the address that was typed, not only on where it came from.** An
address is in the request body, so it cannot be spoofed by a header the way a client IP can
once there is a reverse proxy in front. Behind Hugging Face's proxy every request may
arrive with the same client host, at which point the pair collapses to the address alone
and the limit gets *stricter* rather than looser. A throttle whose degraded mode is "too
strict" is one that can be deployed without knowing the proxy's topology.

**Nothing here is shared between processes.** One container, one dictionary, no Redis. The
window is lost on restart, which an attacker cannot cause and which costs a legitimate user
nothing.

`time.monotonic` rather than the wall clock, so a clock correction cannot retire a window
early or strand one. The clock is a parameter so a test can move time without sleeping.
"""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field

#: Failed attempts allowed inside one window before the next one is refused unchecked.
#: Five is more than a person mistypes and far fewer than a guess against bcrypt needs.
MAX_FAILURES = 5

#: How long a failure is remembered. Long enough to make guessing pointless, short enough
#: that somebody who genuinely forgot their password can try again within a coffee break.
WINDOW_SECONDS = 15 * 60

#: When the table is larger than this, expired keys everywhere are dropped rather than only
#: the one being read. Without it, an attacker posting a fresh address per request would
#: grow the table for as long as they cared to keep posting.
PRUNE_ABOVE = 10_000

#: What `request.client` is when there is no peer to name — under a test client, or behind
#: a transport that does not report one. A constant, so those requests share one window
#: rather than each getting a private one.
UNKNOWN_HOST = "unknown"


@dataclass
class LoginThrottle:
    """A sliding window of failed sign-ins, per address and origin.

    One instance lives on `app.state` for the life of the process and is read from several
    threads at once, because FastAPI runs synchronous handlers in a threadpool. The lock is
    held only for dictionary work — never across a password check — so it is not a queue
    that requests wait in.
    """

    max_failures: int = MAX_FAILURES
    window_seconds: int = WINDOW_SECONDS
    clock: Callable[[], float] = time.monotonic

    _failures: dict[tuple[str, str], list[float]] = field(default_factory=dict, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def retry_after(self, email: str, host: str) -> int:
        """Seconds until this pair may try again. Zero means it may try now.

        Returning the wait rather than a boolean is what lets the form say how long, and a
        page that says "try again in 12 minutes" is a page nobody reloads for ten of them.
        """
        key = _key(email, host)
        now = self.clock()
        with self._lock:
            recent = self._recent(key, now)
            if len(recent) < self.max_failures:
                return 0
            return max(1, math.ceil(self.window_seconds - (now - recent[0])))

    def record_failure(self, email: str, host: str) -> None:
        """Remember one attempt that did not sign anybody in."""
        key = _key(email, host)
        now = self.clock()
        with self._lock:
            if len(self._failures) > PRUNE_ABOVE:
                self._prune(now)
            self._failures[key] = [*self._recent(key, now), now]

    def clear(self, email: str, host: str) -> None:
        """Forget this pair's failures, because one of its attempts has just succeeded."""
        with self._lock:
            self._failures.pop(_key(email, host), None)

    def _recent(self, key: tuple[str, str], now: float) -> list[float]:
        """This key's failures still inside the window, dropping the key when none are.

        Callers hold the lock. The list is rewritten rather than appended to blindly, which
        is what makes the window slide instead of filling up permanently.
        """
        kept = [at for at in self._failures.get(key, ()) if now - at < self.window_seconds]
        if kept:
            self._failures[key] = kept
        else:
            self._failures.pop(key, None)
        return kept

    def _prune(self, now: float) -> None:
        """Drop every key whose failures have all expired. Callers hold the lock."""
        for key in list(self._failures):
            self._recent(key, now)


def _key(email: str, host: str) -> tuple[str, str]:
    """Normalise an address the same way `_authenticate` does, so both see one account.

    Without the fold, `Ada@example.com` and `ada@example.com` would be two windows against
    one row, and five guesses would become ten by changing the shift key.
    """
    return email.strip().lower(), host or UNKNOWN_HOST
