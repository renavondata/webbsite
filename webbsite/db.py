"""
Database connection helpers
Direct port from Classic ASP ADODB connection patterns
Using SQLAlchemy for robust connection pooling and management
"""

from sqlalchemy import create_engine, text
from sqlalchemy.exc import StatementError
from flask import current_app, g, has_request_context, request
import logging
import re
import threading
import time

import psycopg2
import psycopg2.errors

logger = logging.getLogger(__name__)

# Global SQLAlchemy engine (initialized in init_app)
_engine = None


class DatabaseError(Exception):
    """Any failure inside execute_query/execute_scalar. Always raised `from` the
    DBAPI exception, so the original class and message survive in __cause__."""


class QueryTimeoutError(DatabaseError):
    """Raised when a database query exceeds the statement_timeout limit."""
    pass


def _mark_failed(e):
    """Record on the request that a database call failed, and which exception.

    Routes catch broadly and render an empty page as a 200: _set_cache_headers
    reads g.db_failed so such a page is served no-store instead of cached at
    the edge (for up to a year). g.db_reported lets Sentry's before_send drop
    the route's own re-log of a failure this module already reported, which
    filed every timeout twice (WEBBSITE-1Y beside 1Z). Returns e, to raise it.
    """
    g.db_failed = True
    g.db_reported = [*g.get("db_reported", []), e]
    return e


# Server errors that mean the database went away, not that the query failed:
# class 08 (connection exception) and 57P01-57P03 (admin or crash shutdown,
# "the database system is shutting down").
_SERVER_GONE = (
    psycopg2.errors.ConnectionException,
    psycopg2.errors.AdminShutdown,
    psycopg2.errors.CrashShutdown,
    psycopg2.errors.CannotConnectNow,
)


def _connection_lost(e):
    """Whether a failed query failed because the database went away.

    A restart mid-request fails the query in flight ("SSL connection has been
    closed unexpectedly") and then the lazy reconnect ("Connection refused"):
    both are the outage, not the route (WEBBSITE-2X, 2Y beside 2W). psycopg2
    raises the bare OperationalError only client-side, for a dead socket; a
    server error has a SQLSTATE subclass, and a timeout (QueryCanceled) is one.
    """
    orig = getattr(e, "orig", None)
    return getattr(e, "connection_invalidated", False) or (
        type(orig) is psycopg2.OperationalError or isinstance(orig, _SERVER_GONE)
    )


def _mark_outage(e):
    """Record a failure that is the database's, not the route's: Sentry's
    before_send files every event caused by it under one outage issue."""
    g.db_connect_failed = [*g.get("db_connect_failed", []), e]


# SQLSTATE classes (or whole codes) whose messages name files, relations, locks and
# settings, but no value from the statement: out of resources, object not ready, operator
# intervention (a timeout is one), system error, damaged data and index. Checked against
# the messages in the PostgreSQL 17 source. Not XX000, the catch-all for "cannot happen":
# some of its messages quote the query or the value.
_QUOTES_NOTHING = ("53", "55", "57", "58", "XX001", "XX002")


def _leave_out_form_values(e):
    """On a form post, take the visitor's words out of a failed query's error.

    A page asked for by its URL keeps the whole error: its values are in the
    URL, which the access log holds anyway. A search box posts its words in the
    request body, which no access log holds, and the error has them in two places:
    SQLAlchemy's [parameters: ...], and the driver's message, which quotes the
    statement with the values filled in (LINE 3: ... token = 'chan' ...) or the
    value itself (syntax error in tsquery: "chan"). So on a post the message
    goes too, except the first line of a lost connection or of a _QUOTES_NOTHING
    code. What stays finds the fault: the error class, the SQLSTATE, the line
    of the statement, and the statement with its placeholders.

    The error is changed in place, not replaced: the same object is logged again
    on its way out (the route, Flask, Sentry), and callers go by its class.
    """
    if not (isinstance(e, StatementError) and has_request_context()
            and request.method == "POST"):
        return
    e.hide_parameters = True
    orig = e.orig
    if not isinstance(orig, psycopg2.Error):
        return
    message = str(orig)
    if _connection_lost(e) or (orig.pgcode or "").startswith(_QUOTES_NOTHING):
        kept = message.partition("\n")[0]
    else:
        line = re.search(r"^LINE \d+", message, re.M)
        where = [f"SQLSTATE {orig.pgcode}", *([line[0]] if line else [])]
        kept = f"{', '.join(where)} (message left out: it can quote what the visitor typed)"
    orig.args = (kept,)
    e.args = (f"({type(orig).__module__}.{type(orig).__name__}) {kept}",)


def _log_failure(e, label, sql):
    """Mark a failed query and log it once: as the outage when the connection
    was lost (extra db_outage, one Sentry issue for all routes), else as a SQL
    error (grouped per route)."""
    _mark_failed(e)
    _leave_out_form_values(e)
    if _connection_lost(e):
        _mark_outage(e)
        logger.error("Lost the database connection%s: %s\nSQL Query: %s", label, e, sql,
                     exc_info=True, extra={"db_outage": True})
    else:
        logger.error("SQL Error%s: %s\nSQL Query: %s", label, e, sql, exc_info=True)


# A connect that failed because Postgres is restarting: refused while it is
# down, or turned away while it shuts down or starts up. psycopg2 raises every
# connect-time failure as a bare OperationalError with no SQLSTATE, so this
# reads the message; an auth, DNS or timeout failure is not a restart and is
# raised at once.
_RESTARTING = (
    "Connection refused",
    "the database system is shutting down",
    "the database system is starting up",
)

# Set when a request has spent its whole retry budget on a database that stayed
# away, cleared by the next connect that succeeds. While it is set, requests
# fail at once instead of each holding a worker thread for the budget: a long
# outage must not starve the routes that need no database (/health, cache hits).
_down_since = None


def _restarting(e):
    """Whether a failed connect is Postgres restarting (worth one more try).

    libpq tries each address localhost resolves to (::1, then 127.0.0.1) and
    joins their errors into one message, one "failed: <reason>" per address:
    every one of them must be a restart, or "::1 refused, 127.0.0.1 wrong
    password" would be retried as if it were the restart.
    """
    orig = getattr(e, "orig", None)
    if isinstance(orig, _SERVER_GONE):
        return True
    if type(orig) is not psycopg2.OperationalError:
        return False
    reasons = re.findall(r"failed: (.*)", str(orig)) or [str(orig)]
    return all(any(marker in r for marker in _RESTARTING) for r in reasons)


def _retry_pauses():
    """0.25 s, doubling to a 2 s cap, without end: the deadline stops them."""
    delay = 0.25
    while True:
        yield delay
        delay = min(delay * 2, 2.0)


def _connect(engine):
    """engine.connect(), with a failure marked, logged once as a connection
    failure (Sentry groups those as one outage, not per route) and re-raised.

    A connect turned away because Postgres is restarting is retried first,
    until DB_CONNECT_RETRY_SECONDS have passed since the first attempt: the
    box's weekly restart of long-lived units bounces Postgres for ~4 s, and
    every request in that window 500ed (WEBBSITE-2W, Saturdays 17:45 UTC).
    Only the connect is retried, never a query that has started; any other
    failure is raised at once, and so is everything while _down_since is set.
    A request can still take the budget plus one connect attempt (bounded by
    DB_CONNECT_TIMEOUT), since an attempt in flight is not interrupted.
    """
    global _down_since
    budget = (0 if _down_since is not None
              else current_app.config.get("DB_CONNECT_RETRY_SECONDS", 0))
    deadline = time.monotonic() + budget
    pauses = _retry_pauses()
    retries = 0
    while True:
        try:
            conn = engine.connect()
        except Exception as e:
            pause = next(pauses)
            if _restarting(e) and time.monotonic() + pause <= deadline:
                retries += 1
                time.sleep(pause)
                continue
            if _restarting(e) and budget and _down_since is None:
                _down_since = time.monotonic()
            _mark_failed(e)
            _mark_outage(e)
            logger.error(f"Failed to get connection from pool: {e}", exc_info=True,
                         extra={"db_outage": True})
            raise
        if _down_since is not None:
            logger.info("Connected to the database again after %.0f s of failing fast",
                        time.monotonic() - _down_since)
        elif retries:
            logger.info("Connected to the database after %d retries", retries)
        _down_since = None
        return conn


def _engine_missing():
    """The engine is not there: a bug (init_app never ran), not an outage, so
    it is logged under its own message and keeps per-route grouping."""
    err = RuntimeError("Database engine not initialized. Call init_app() first.")
    _mark_failed(err)
    logger.error("Database engine not initialized (init_app never ran for this process)")
    return err


def get_db():
    """Get database connection from pool and store in Flask g context"""
    if "db" not in g:
        if _engine is None:
            raise _engine_missing()
        # Get connection from pool. search_path and the 8s statement_timeout
        # are session defaults set at connect time (init_engine's
        # connect_args["options"]), so a pooled connection already carries
        # them; issuing them here again cost three round-trips per request.
        # pool_pre_ping=True validates the connection before handing it over.
        g.db = _connect(_engine)
        if current_app.config.get("DEBUG"):
            logger.debug("Database connection acquired from pool")
    return g.db


def close_db(e=None):
    """Return database connection to pool"""
    db = g.pop("db", None)
    if db is not None:
        # SQLAlchemy connection.close() returns connection to pool automatically
        db.close()
        if current_app.config.get("DEBUG"):
            logger.debug("Database connection returned to pool")


def execute_query(sql, params=None, timeout_s=None):
    """
    Execute SQL query and return results as list of dicts
    Similar to ASP: rs.Open sql, con

    timeout_s: optional per-query statement_timeout override (seconds). Used by a
        few deterministic, edge-cached analytical reports whose cold run can
        exceed the 8s default (e.g. leagueDirsHK). Reset to 8s afterwards so the
        pooled connection never leaks a long timeout to the next request.

    Raises:
        Exception: Any database error (logged with full details)
    """
    db = get_db()

    # Log SQL in debug mode (params intentionally excluded to avoid logging sensitive data)
    if current_app.config.get("SQL_ECHO", False):
        logger.debug(f"SQL: {sql}")

    try:
        if timeout_s is not None:
            db.execute(text(f"SET statement_timeout = '{int(timeout_s)}s'"))
        # Convert psycopg2-style positional params to SQLAlchemy named params
        if params is None:
            params = {}
        elif isinstance(params, (list, tuple)):
            # Convert %s placeholders to :param1, :param2, etc.
            # and convert tuple params to dict
            param_dict = {}
            param_index = 1
            new_sql = sql
            while "%s" in new_sql:
                param_name = f"param{param_index}"
                new_sql = new_sql.replace("%s", f":{param_name}", 1)
                if param_index <= len(params):
                    param_dict[param_name] = params[param_index - 1]
                param_index += 1
            sql = new_sql
            params = param_dict

        result = db.execute(text(sql), params)

        # Check if this is a SELECT query (has results)
        if result.returns_rows:
            # Convert rows to list of dicts (like RealDictCursor)
            rows = [dict(row._mapping) for row in result]
            if current_app.config.get("SQL_ECHO", False):
                logger.debug(f"Returned {len(rows)} rows")
            return rows
        else:
            # INSERT/UPDATE/DELETE - commit the transaction
            db.commit()
            if current_app.config.get("SQL_ECHO", False):
                logger.debug("Query executed successfully (no results)")
            return []
    except Exception as e:
        # str(e) from SQLAlchemy carries the bound parameters ([parameters: ...]).
        # They come from the page's public URL, or from a form (the search boxes),
        # and _log_failure takes a form's values out of e before anything logs it.
        # One record per failure: the logging integration turns each ERROR line
        # into its own Sentry issue, so three lines made three issues.
        _log_failure(e, "", sql)

        # Rollback on error
        try:
            db.rollback()
        except:
            pass

        # Detect statement_timeout cancellation
        if "canceling statement due to statement timeout" in str(e):
            raise _mark_failed(QueryTimeoutError("Query exceeded 8s time limit")) from e

        # In debug mode, re-raise to show in browser
        if current_app.config.get("DEBUG"):
            raise
        # Chain, never erase: routes catch broadly and render an empty page, so
        # the ERROR log lines above (and Sentry, which ingests them) are the only
        # place the real failure survives. `from e` keeps the DBAPI class in the
        # traceback; DatabaseError lets a caller distinguish "the database
        # failed" from any other exception.
        raise _mark_failed(DatabaseError(f"Database query failed: {e}")) from e
    finally:
        # Restore the default timeout on this pooled connection.
        if timeout_s is not None:
            try:
                db.execute(text("SET statement_timeout = '8s'"))
            except Exception:
                pass


def execute_scalar(sql, params=None):
    """
    Execute SQL query and return single value
    Similar to ASP: con.Execute(sql).Fields(0)

    Raises:
        Exception: Any database error (logged with full details)
    """
    db = get_db()

    # Log SQL in debug mode (params intentionally excluded to avoid logging sensitive data)
    if current_app.config.get("SQL_ECHO", False):
        logger.debug(f"SQL (scalar): {sql}")

    try:
        # Convert psycopg2-style positional params to SQLAlchemy named params
        if params is None:
            params = {}
        elif isinstance(params, (list, tuple)):
            # Convert %s placeholders to :param1, :param2, etc.
            # and convert tuple params to dict
            param_dict = {}
            param_index = 1
            new_sql = sql
            while "%s" in new_sql:
                param_name = f"param{param_index}"
                new_sql = new_sql.replace("%s", f":{param_name}", 1)
                if param_index <= len(params):
                    param_dict[param_name] = params[param_index - 1]
                param_index += 1
            sql = new_sql
            params = param_dict

        result = db.execute(text(sql), params)
        row = result.fetchone()
        return row[0] if row else None
    except Exception as e:
        # str(e) includes the bound parameters, but not a form's; see execute_query.
        _log_failure(e, " (scalar)", sql)

        # Rollback on error
        try:
            db.rollback()
        except:
            pass

        # Detect statement_timeout cancellation
        if "canceling statement due to statement timeout" in str(e):
            raise _mark_failed(QueryTimeoutError("Query exceeded 8s time limit")) from e

        # In debug mode, re-raise to show in browser
        if current_app.config.get("DEBUG"):
            raise
        # Chain, never erase: routes catch broadly and render an empty page, so
        # the ERROR log lines above (and Sentry, which ingests them) are the only
        # place the real failure survives. `from e` keeps the DBAPI class in the
        # traceback; DatabaseError lets a caller distinguish "the database
        # failed" from any other exception.
        raise _mark_failed(DatabaseError(f"Database query failed: {e}")) from e


def fetch_generations(root, sql, of_key, next_key, max_levels=None):
    """{node: [its rows]} for a tree walked from root, one query per generation.

    For pages that walk a tree (relatives, holdings) and used to run one query
    per node. `sql` takes one parameter, an array of nodes, and returns each
    node's rows with that node in `of_key`, ordered by `of_key` first; a row's
    `next_key` is a child node. Each node is fetched once, at the first
    generation that reaches it, so a walk that expands a node only below
    max_levels (None: no limit) finds every node it expands here.
    """
    edges, frontier, level = {}, [root], 0
    while frontier and (max_levels is None or level < max_levels):
        rows = execute_query(sql, (frontier,))
        by_node = {}
        for r in rows:
            by_node.setdefault(r[of_key], []).append(r)
        edges.update({n: by_node.get(n, []) for n in frontier})
        frontier = list(dict.fromkeys(r[next_key] for r in rows if r[next_key] not in edges))
        level += 1
    return edges


def _failure(db, e, sql):
    """db.py's handling of a failed query, as execute_query does it: marked,
    logged once, rolled back. Returns the exception to raise from e."""
    _log_failure(e, " (stream)", sql)
    try:
        db.rollback()
    except Exception:
        pass
    if "canceling statement due to statement timeout" in str(e):
        return _mark_failed(QueryTimeoutError("Query exceeded the statement time limit"))
    return _mark_failed(DatabaseError(f"Database query failed: {e}"))


def stream_query(sql, timeout_s=None, batch=5000):
    """Run a parameterless SELECT through a server-side cursor.

    Returns (column names, rows): iterate rows for tuples, holding only
    `batch` in memory, and call rows.close() in a finally. For whole-table
    exports the ASP streamed (GetCSV ran with Response.Buffer=False). The
    cursor gets its own pooled connection, returned by rows.close(): g's is closed at teardown, which Flask runs before
    a streamed body is sent, and that killed the cursor after the first rows.
    The timeout is SET LOCAL, so closing (a rollback) restores the default.

    A failure to start is handled as execute_query handles one (marked,
    logged once, the uncached error page). One mid-stream is raised, which
    cuts the chunked response short -- neither a browser nor the edge keeps
    that as complete -- and is not logged here: the headers are gone, and
    the WSGI error report of the raise is its one Sentry event.
    """
    if _engine is None:
        raise _engine_missing()
    conn = _connect(_engine)
    try:
        if timeout_s is not None:
            conn.execute(text(f"SET LOCAL statement_timeout = '{int(timeout_s)}s'"))
        # Options on this execute only: Connection.execution_options() would
        # set them on the connection for every later statement.
        result = conn.execute(
            text(sql),
            execution_options={"stream_results": True, "max_row_buffer": batch},
        )
        columns = list(result.keys())
    except Exception as e:
        err = _failure(conn, e, sql)
        conn.close()
        raise err from e

    return columns, _StreamRows(conn, result)


class _StreamRows:
    """stream_query's rows. close() returns the connection, and the caller must
    call it (a finally around the loop): a download dropped before the first
    row closes a generator that never started, whose own finally never runs,
    and each such connection sat idle in transaction until the pool ran dry.
    """

    def __init__(self, conn, result):
        self._conn, self._result = conn, result

    def __iter__(self):
        try:
            for row in self._result:
                yield tuple(row)
        except Exception as e:
            if "canceling statement due to statement timeout" in str(e):
                raise QueryTimeoutError("Query exceeded the statement time limit") from e
            raise DatabaseError(f"Database query failed: {e}") from e
        finally:
            self.close()

    def close(self):
        if self._conn is None:
            return
        conn, self._conn = self._conn, None
        try:
            self._result.close()
        except Exception:
            pass
        conn.close()


def init_engine(app):
    """Initialize SQLAlchemy database engine with connection pooling"""
    global _engine

    if _engine is not None:
        logger.warning("Database engine already initialized")
        return

    try:
        db_url = app.config["DATABASE_URL"]

        # Create SQLAlchemy engine with optimized pooling settings
        _engine = create_engine(
            db_url,
            # Automatically test connections before using them
            # This prevents SSL errors from stale connections
            pool_pre_ping=True,
            # Pool size configuration
            pool_size=app.config.get("DB_POOL_MIN_CONN", 2),
            max_overflow=app.config.get("DB_POOL_MAX_CONN", 8)
            - app.config.get("DB_POOL_MIN_CONN", 2),
            # Fail fast when pool is exhausted instead of hanging
            pool_timeout=10,
            # Connection timeout
            connect_args={
                "connect_timeout": app.config.get("DB_CONNECT_TIMEOUT", 30),
                # Session defaults applied by the server at connect time, once
                # per pooled connection rather than once per request:
                #   search_path -- unqualified table names resolve like the
                #     original MySQL `USE` did;
                #   statement_timeout -- the 8s ceiling every page query gets
                #     (execute_query's timeout_s overrides it per query and
                #     restores it in its finally).
                "options": "-c search_path=enigma,ccass,public -c statement_timeout=8s",
                # TCP keepalives to detect dead connections
                "keepalives": 1,
                "keepalives_idle": 30,
                "keepalives_interval": 10,
                "keepalives_count": 5,
            },
            # Recycle connections after 1 hour to prevent long-lived connection issues
            pool_recycle=3600,
            # Echo SQL if configured
            echo=app.config.get("SQL_ECHO", False),
        )
        # Per-request SQL time for the Server-Timing header (webbsite/timing.py).
        from webbsite import timing

        timing.attach_engine(_engine)
        logger.info(
            f"SQLAlchemy database engine initialized with pool_pre_ping "
            f"(pool_size={app.config.get('DB_POOL_MIN_CONN', 2)}, "
            f"max_overflow={app.config.get('DB_POOL_MAX_CONN', 8) - app.config.get('DB_POOL_MIN_CONN', 2)})"
        )
    except Exception as e:
        logger.error(f"Failed to initialize database engine: {e}", exc_info=True)
        raise


def dispose_engine():
    """Close every pooled connection (atexit). The engine itself is kept.

    It used to be set to None, and a request still running when this ran then
    failed with "Database engine not initialized" (WEBBSITE-2F, 2026-09-23).
    A disposed engine opens a fresh pool on demand, so a late request just
    reconnects. What let a request outlive the worker is not known: every
    graceful exit tried locally joined the request threads before atexit. So
    any other threads still alive are logged, to name the trigger if it recurs.
    """
    if _engine is not None:
        _engine.dispose()
        # Non-daemon only: daemon threads (Sentry's BackgroundWorker, its
        # monitor) are always alive and never hold a request.
        others = [t.name for t in threading.enumerate()
                  if t is not threading.current_thread() and not t.daemon]
        if others:
            logger.warning("Database engine disposed while threads still run: %s", others)
        else:
            logger.info("Database engine disposed and all connections closed")


def init_app(app):
    """Register database functions with Flask app"""
    # Initialize SQLAlchemy engine
    init_engine(app)

    # Register cleanup functions
    app.teardown_appcontext(close_db)

    # Dispose engine on app shutdown
    import atexit

    atexit.register(dispose_engine)
