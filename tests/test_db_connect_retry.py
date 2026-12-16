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


class _Engine:
    """Fails with each queued exception in turn, then hands out a connection."""

    def __init__(self, *failures):
        self.failures, self.calls = list(failures), 0

    def connect(self):
        self.calls += 1
        if self.failures:
            raise self.failures.pop(0)
        return "conn"


@pytest.fixture
def sleeps(monkeypatch):
    slept = []
    monkeypatch.setattr(time, "sleep", slept.append)
    return slept


@pytest.fixture
def ctx():
    app = Flask(__name__)
    app.config["DB_CONNECT_RETRY_SECONDS"] = 6
    with app.test_request_context("/"):
        yield app


def test_refused_twice_then_accepted_returns_the_connection(ctx, sleeps):
    engine = _Engine(_refused(), _refused())
    assert db_module._connect(engine) == "conn"
    assert (engine.calls, sleeps) == (3, [0.25, 0.5])
    # Nothing marked: the request is not a failure and is cached as usual.
    assert (g.get("db_failed"), g.get("db_connect_failed")) == (None, None)


def test_the_database_starting_up_is_retried_too(ctx, sleeps):
    starting = OperationalError(None, None, psycopg2.errors.CannotConnectNow())
    assert db_module._connect(_Engine(starting)) == "conn"
    assert sleeps == [0.25]


def test_a_refusal_outlasting_the_budget_is_the_outage(ctx, sleeps):
    engine = _Engine(*[_refused() for _ in range(10)])
    with pytest.raises(OperationalError):
        db_module._connect(engine)
    assert (engine.calls, sleeps, sum(sleeps)) == (6, [0.25, 0.5, 1.0, 2.0, 2.0], 5.75)
    assert (g.db_failed, len(g.db_connect_failed)) == (True, 1)


def test_any_other_failure_is_raised_at_once(ctx, sleeps):
    engine = _Engine(RuntimeError("pool misconfigured"))
    with pytest.raises(RuntimeError):
        db_module._connect(engine)
    assert (engine.calls, sleeps) == (1, [])


def test_a_zero_budget_does_not_retry(ctx, sleeps):
    ctx.config["DB_CONNECT_RETRY_SECONDS"] = 0
    with pytest.raises(OperationalError):
        db_module._connect(_Engine(_refused()))
    assert sleeps == []
