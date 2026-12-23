"""What a visitor types into a form stays out of the error log and of Sentry.

The search boxes post their words in the request body, so no access log has them.
When the query failed, the log did: SQLAlchemy's text ends in [parameters: ...], and
the driver's message quotes the statement with the values filled in. Sentry got them
twice more, as the request body and as the variables of each stack frame.

A page asked for by its URL keeps the whole error: its values are in the URL, which
the access log holds anyway, and they are what finds the fault.

The database is a stand-in that fails as psycopg2 fails under SQLAlchemy. The same
thing against a real Postgres is in tests/test_people_search_pg.py.
"""
import os
import sys

import psycopg2
import psycopg2.errors
import pytest
import sentry_sdk
from sentry_sdk.transport import Transport
from sqlalchemy.exc import DBAPIError

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import hermetic  # noqa: E402

hermetic.isolate()

from scripts import sentry_triage  # noqa: E402
from webbsite import _sentry_options, create_app  # noqa: E402
from webbsite import db as db_module  # noqa: E402

# Nobody's name, and in no page, statement or module of the site.
NAME = "Zyxwvander"

# (exception class, SQLSTATE, message as Postgres words it, status the visitor gets)
FAILURES = {
    "missing table": (
        psycopg2.errors.UndefinedTable, "42P01",
        'relation "enigma.gone" does not exist\n'
        "LINE 3: ... FROM enigma.gone WHERE token = '{value}' AND to_ts...\n"
        "                  ^\n", 500),
    "value refused": (
        psycopg2.errors.SyntaxError, "42601", 'syntax error in tsquery: "{value}"\n', 500),
    "timeout": (
        psycopg2.errors.QueryCanceled, "57014", "canceling statement due to statement timeout\n", 504),
    "connection lost": (
        psycopg2.OperationalError, None,
        "server closed the connection unexpectedly\n\tThis probably means the server terminated\n", 500),
}

# What the server could not do: a first line that names files, relations and settings,
# never a value. Postgres can add more lines, and those can quote the statement.
QUOTES_NOTHING = {
    "53100": 'could not extend file "base/1/2": No space left on device',
    "55P03": "canceling statement due to lock timeout",
    "57014": "canceling statement due to user request",
    "58030": 'could not read blocks 8..8 in file "base/1/2": Input/output error',
    "XX001": "invalid page in block 8 of relation base/1/2",
    "XX002": 'index "people_dn1" contains unexpected zero page at block 8',
}
# The classes next to those, whose first line can quote the value or the query.
CAN_QUOTE = {
    "54000": 'word is too long in tsquery: "{value}"',
    "XX000": 'SPI_prepare_extended failed for "SELECT \'{value}\'": SPI_ERROR_ARGUMENT',
}

# The three pages that read a form and then the database.
FORMS = {
    "people": ("/dbpub/searchpeople.asp", {"n1": NAME, "n2": f"{NAME} Two"}),
    "people, exact": ("/dbpub/searchpeople.asp", {"n1": NAME, "n2": NAME, "e": "1"}),
    "organisations": ("/dbpub/searchorgs.asp", {"n": NAME}),
    "accounts": ("/dbpub/govacsearch.asp", {"n": NAME, "st": "a"}),
}


class _Row:
    def __init__(self, **values):
        self._mapping = values


class _Working:
    """A connection whose every query succeeds: nothing found, and the people
    search's token table is there (so its route takes the longer way)."""

    returns_rows = True

    def __init__(self):
        self.rows = []

    def execute(self, stmt, params=None, **kw):
        self.rows = [_Row(ok=True)] if "to_regclass" in str(stmt) else []
        return self

    def __iter__(self):
        return iter(self.rows)

    def fetchone(self):
        return None

    def rollback(self):
        pass


class _Failing(_Working):
    """The same, but a query that is given the typed name fails, with the name in
    the error where SQLAlchemy and Postgres put it. The driver's error is raised and
    the DBAPIError raised from it, as SQLAlchemy does: a log prints both."""

    def __init__(self, cls, sqlstate, message):
        super().__init__()
        self.cls, self.sqlstate, self.message = cls, sqlstate, message

    def execute(self, stmt, params=None, **kw):
        typed = [v for v in (params or {}).values() if NAME.lower() in str(v).lower()]
        if not typed:
            return super().execute(stmt, params, **kw)
        orig = self.cls(self.message.format(value=typed[0]))
        orig.__setstate__({"pgcode": self.sqlstate})     # the only way to set it from Python
        try:
            raise orig
        except psycopg2.Error as e:
            raise DBAPIError.instance(str(stmt), params, e, psycopg2.Error) from e


@pytest.fixture
def client():
    return create_app().test_client()


@pytest.fixture
def sent(client):
    """Every envelope the Sentry client would send, in bytes, under production's
    options but with each request traced (5% are, in production)."""
    envelopes = []

    class _Capture(Transport):
        def capture_envelope(self, envelope):
            envelopes.append(envelope)

    sentry_sdk.init(**{**_sentry_options(client.application), "dsn": "https://k@example.invalid/1",
                       "transport": _Capture, "traces_sample_rate": 1.0})
    yield envelopes
    sentry_sdk.get_client().close()
    sentry_sdk.init()


def _has_name(envelopes):
    return [e for e in envelopes if NAME.lower().encode() in e.serialize().lower()]


def _errors(envelopes):
    return [ev for ev in (e.get_event() for e in envelopes) if ev is not None]


def _kinds(envelopes):
    """What the triage feeder makes of each error, from the title Sentry gives it:
    the exception's type and the first line of its text."""
    last = [ev["exception"]["values"][-1] for ev in _errors(envelopes)]
    return {sentry_triage.kind_of({"title": f"{x['type']}: {x['value']}".partition("\n")[0]}) for x in last}


def _use(monkeypatch, session):
    monkeypatch.setattr(db_module, "get_db", lambda: session)


@pytest.mark.parametrize("failure", FAILURES)
@pytest.mark.parametrize("form", FORMS)
def test_a_failed_search_leaves_the_typed_name_out(client, sent, monkeypatch, capsys, form, failure):
    path, data = FORMS[form]
    cls, sqlstate, message, status = FAILURES[failure]
    _use(monkeypatch, _Failing(cls, sqlstate, message))

    response = client.post(path, data=data)
    log = capsys.readouterr().err

    assert response.status_code == status      # as it was: the visitor sees no difference
    assert NAME.lower() not in log.lower()
    assert _errors(sent), "the failure must still be reported"
    assert not _has_name(sent)
    # What is left finds the fault: the kind of error and the statement.
    assert f"{cls.__module__}.{cls.__name__}" in log
    assert "SQL Query: " in log and ":param1" in log
    if failure in ("timeout", "connection lost"):   # words that quote nothing are kept
        assert message.partition("\n")[0] in log
        assert any(message.partition("\n")[0] in str(ev["exception"]) for ev in _errors(sent))
    if failure == "missing table":
        assert "SQLSTATE 42P01, LINE 3" in log


@pytest.mark.parametrize("sqlstate", [*QUOTES_NOTHING, *CAN_QUOTE])
def test_a_message_is_kept_only_where_it_quotes_nothing(client, sent, monkeypatch, capsys, sqlstate):
    """A full disk or a damaged index is found by its message, so its first line stays."""
    kept = QUOTES_NOTHING.get(sqlstate)
    message = f"{kept or CAN_QUOTE[sqlstate]}\nCONTEXT:  ... token = '{{value}}'\n"
    _use(monkeypatch, _Failing(psycopg2.errors.lookup(sqlstate), sqlstate, message))

    assert client.post("/dbpub/searchorgs.asp", data={"n": NAME}).status_code == 500
    log = capsys.readouterr().err

    assert NAME.lower() not in log.lower()
    assert _errors(sent) and not _has_name(sent)
    assert (kept or f"SQLSTATE {sqlstate} (message left out") in log


@pytest.mark.parametrize("form", FORMS)
def test_the_same_search_by_url_gets_the_same_answer(client, monkeypatch, form):
    """The log differs between a form and a URL; the page must not."""
    path, data = FORMS[form]
    for *error, status in FAILURES.values():
        _use(monkeypatch, _Failing(*error))
        assert client.post(path, data=data).status_code == status
        assert client.get(path, query_string=data).status_code == status


@pytest.mark.parametrize("failure", FAILURES)
def test_the_triage_feeder_sorts_both_alike(client, sent, monkeypatch, failure):
    """scripts/sentry_triage.py tells a timeout from a bug by the title."""
    _use(monkeypatch, _Failing(*FAILURES[failure][:3]))
    client.get("/dbpub/searchorgs.asp", query_string={"n": NAME})
    by_url = _kinds(sent)
    sent.clear()
    client.post("/dbpub/searchorgs.asp", data={"n": NAME})
    assert _kinds(sent) == by_url == {"timeout" if failure == "timeout" else "bug"}


def test_a_failed_page_asked_for_by_url_keeps_the_whole_error(client, sent, monkeypatch, capsys):
    _use(monkeypatch, _Failing(*FAILURES["missing table"][:3]))
    client.get("/dbpub/searchorgs.asp?n=" + NAME)
    log = capsys.readouterr().err

    assert f"[parameters: {{'param1': '{NAME}%'}}]" in log
    assert 'relation "enigma.gone" does not exist' in log
    assert f"token = '{NAME}%'" in log
    frames = [f for ev in _errors(sent) for exc in ev["exception"]["values"]
              for f in exc["stacktrace"]["frames"]]
    assert any(NAME in str(f.get("vars")) for f in frames)


def test_a_search_that_works_sends_no_typed_name_either(client, sent, monkeypatch):
    """A traced request carries the request body too, failure or not."""
    _use(monkeypatch, _Working())
    for path, data in FORMS.values():
        assert client.post(path, data=data).status_code == 200
    client.post("/webbmail/join.asp", data={"e": f"{NAME}@example.invalid"})
    traced = [e for e in sent if e.get_transaction_event() is not None]
    assert len(traced) == len(FORMS) + 1
    assert not _has_name(sent)


def test_an_error_that_is_not_the_databases_sends_no_typed_name(client, sent, monkeypatch, capsys):
    """A crash in the page itself after a form post: Flask reports it, with the
    frame of the route, whose variables are the typed words."""
    from webbsite.routes import search

    def crash(*a, **k):
        raise TypeError("a bug in the page")

    monkeypatch.setattr(search, "execute_query", crash)
    assert client.post("/dbpub/searchorgs.asp", data={"n": NAME}).status_code == 500
    assert "a bug in the page" in capsys.readouterr().err
    assert _errors(sent)
    assert not _has_name(sent)
