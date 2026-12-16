"""A connect refused while Postgres restarts is retried, not a 500 (WEBBSITE-2W).

The box's weekly restart of long-lived units bounces Postgres for ~4 s; every
request in that window failed with "Connection refused". db._connect now retries
a connect that failed because the database is away, for DB_CONNECT_RETRY_SECONDS,
and raises anything else at once.
"""
import os
import sys
import time

import psycopg2
import psycopg2.errors
import pytest
from flask import Flask, g
from sqlalchemy.exc import OperationalError

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import hermetic  # noqa: E402

hermetic.isolate()

from webbsite import db as db_module  # noqa: E402


def _refused():
    return OperationalError(
        None, None, psycopg2.OperationalError(
            'connection to server at "localhost" (::1), port 5432 failed: Connection refused'))


class _Clock:
    """time.monotonic and time.sleep together: a sleep advances the clock."""

    def __init__(self):
        self.now, self.sleeps = 0.0, []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


class _Engine:
    """Fails with each queued exception in turn, then hands out a connection.
    Each attempt takes attempt_s on the clock (a connect timing out)."""

    def __init__(self, *failures, clock=None, attempt_s=0.0):
        self.failures, self.calls = list(failures), 0
        self.clock, self.attempt_s = clock, attempt_s

    def connect(self):
        self.calls += 1
        if self.clock:
            self.clock.now += self.attempt_s
        if self.failures:
            raise self.failures.pop(0)
        return "conn"


def _bare(message):
    return OperationalError(None, None, psycopg2.OperationalError(message))


@pytest.fixture
def clock(monkeypatch):
    c = _Clock()
    monkeypatch.setattr(time, "monotonic", c.monotonic)
    monkeypatch.setattr(time, "sleep", c.sleep)
    monkeypatch.setattr(db_module, "_down_since", None, raising=False)
    return c


@pytest.fixture
def ctx():
    app = Flask(__name__)
    app.config["DB_CONNECT_RETRY_SECONDS"] = 6
    with app.test_request_context("/"):
        yield app


def test_refused_twice_then_accepted_returns_the_connection(ctx, clock):
    engine = _Engine(_refused(), _refused())
    assert db_module._connect(engine) == "conn"
    assert (engine.calls, clock.sleeps) == (3, [0.25, 0.5])
    # Nothing marked: the request is not a failure and is cached as usual.
    assert (g.get("db_failed"), g.get("db_connect_failed")) == (None, None)


@pytest.mark.parametrize("orig", [
    psycopg2.errors.CannotConnectNow(),
    psycopg2.OperationalError("FATAL:  the database system is starting up"),
    psycopg2.OperationalError("FATAL:  the database system is shutting down"),
], ids=["sqlstate", "starting-up", "shutting-down"])
def test_the_database_starting_or_stopping_is_retried_too(ctx, clock, orig):
    assert db_module._connect(_Engine(OperationalError(None, None, orig))) == "conn"
    assert clock.sleeps == [0.25]


def test_a_refusal_outlasting_the_budget_is_the_outage(ctx, clock):
    engine = _Engine(*[_refused() for _ in range(10)])
    with pytest.raises(OperationalError):
        db_module._connect(engine)
    assert (engine.calls, clock.sleeps, clock.now) == (6, [0.25, 0.5, 1.0, 2.0, 2.0], 5.75)
    assert (g.db_failed, len(g.db_connect_failed)) == (True, 1)


def test_slow_attempts_count_against_the_budget(ctx, clock):
    # Each connect times out after 30 s: the deadline, not the pause count,
    # stops the retries, so the request fails after one attempt, not after 186 s.
    engine = _Engine(*[_refused() for _ in range(10)], clock=clock, attempt_s=30.0)
    with pytest.raises(OperationalError):
        db_module._connect(engine)
    assert (engine.calls, clock.sleeps) == (1, [])


@pytest.mark.parametrize("message", [
    'FATAL:  password authentication failed for user "webbsite"',
    'could not translate host name "db" to address: Name or service not known',
    "timeout expired",
    # One address refused, the other turned the login away: not a restart.
    'connection to server at "localhost" (::1), port 5432 failed: Connection refused\n'
    'connection to server at "localhost" (127.0.0.1), port 5432 failed: '
    'FATAL:  password authentication failed for user "webbsite"',
], ids=["auth", "dns", "timeout", "refused-then-auth"])
def test_a_failure_that_is_not_a_restart_is_raised_at_once(ctx, clock, message):
    engine = _Engine(_bare(message))
    with pytest.raises(OperationalError):
        db_module._connect(engine)
    assert (engine.calls, clock.sleeps) == (1, [])


def test_any_other_exception_is_raised_at_once(ctx, clock):
    engine = _Engine(RuntimeError("pool misconfigured"))
    with pytest.raises(RuntimeError):
        db_module._connect(engine)
    assert (engine.calls, clock.sleeps) == (1, [])


def test_once_a_request_has_waited_out_an_outage_the_next_fail_fast(ctx, clock):
    with pytest.raises(OperationalError):
        db_module._connect(_Engine(*[_refused() for _ in range(10)]))
    waited = len(clock.sleeps)
    # The database is still down: the next request does not hold a thread for 6 s.
    engine = _Engine(_refused())
    with pytest.raises(OperationalError):
        db_module._connect(engine)
    assert (engine.calls, len(clock.sleeps)) == (1, waited)
    # It comes back: the first connect that succeeds clears the flag.
    assert db_module._connect(_Engine()) == "conn"
    assert db_module._down_since is None
    # ...and a later bounce is retried again.
    assert db_module._connect(_Engine(_refused())) == "conn"
    assert clock.sleeps[waited:] == [0.25]


def test_a_zero_budget_does_not_retry(ctx, clock):
    ctx.config["DB_CONNECT_RETRY_SECONDS"] = 0
    with pytest.raises(OperationalError):
        db_module._connect(_Engine(_refused()))
    # Nor does it mark the database down: nothing was waited out.
    assert (clock.sleeps, db_module._down_since) == ([], None)


def test_a_failure_that_is_not_a_restart_leaves_the_down_flag_alone(ctx, clock):
    with pytest.raises(OperationalError):
        db_module._connect(_Engine(*[_refused() for _ in range(10)]))
    down = db_module._down_since
    assert down is not None
    with pytest.raises(OperationalError):
        db_module._connect(_Engine(_bare("FATAL:  password authentication failed")))
    assert db_module._down_since == down


def test_recoveries_are_logged(ctx, clock, caplog):
    caplog.set_level("INFO", logger="webbsite.db")
    db_module._connect(_Engine(_refused(), _refused()))
    with pytest.raises(OperationalError):
        db_module._connect(_Engine(*[_refused() for _ in range(10)]))
    clock.now += 60
    db_module._connect(_Engine())
    lines = [r.getMessage() for r in caplog.records if r.levelname == "INFO"]
    assert lines == [
        "Connected to the database after 2 retries",
        "Connected to the database again after 60 s of failing fast",
    ]
