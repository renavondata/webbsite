"""
Webb-site Flask Application Factory
Direct port from Classic ASP to Flask/Jinja
"""

from flask import Flask, render_template, redirect, request, g, Response, has_app_context
from datetime import datetime, date as _date
import re
import time
from urllib.parse import unquote_plus
import logging
import logging.config
import sys
import uuid
from .config import Config
from . import freshness

logger = logging.getLogger(__name__)

# Edge/browser cache TTL ladder for data pages (seconds). The archive is refreshed
# daily now (webbsite/watermarks.py + deploy/README "Daily data refresh"), so a page
# that pins its upper bound to an OLD date is effectively immutable and caches long,
# while a "latest" view (no end-date, or a recent one) caches briefly so a refresh
# shows up within hours WITHOUT the loader ever purging Cloudflare.
#
# (browser, edge, stale-while-revalidate). Once the edge TTL expires, Cloudflare
# keeps answering with the old copy for the SWR window (cf-cache-status: UPDATING)
# while it refetches in the background, so a visitor does not wait for a cold render.
# The price: the first visitor to a page nobody has opened since it expired sees that
# old copy once, so a "latest" page is at most 24 h old (4 h + 20 h), not 4 h.
_TTL_LATEST = (3600, 14400, 72000)         # 1h browser / 4h edge / 20h SWR — latest views / recent dates
_TTL_SETTLED = (86400, 2592000, 604800)    # 1d / 30d / 7d                  — snapshots older than ~2 weeks
_TTL_DEEP = (604800, 31536000, 2592000)    # 7d / 1y / 30d                  — snapshots older than a year
_TTL_STALE = (60, 60, 0)                   # a precomputed page served from the previous data version


def _edge_cc(edge_ttl, swr=0):
    """The CDN-Cache-Control value. SWR goes here: Cloudflare honours it in this
    header (live probe of /_probe/swr/, deploy/README.md). must-revalidate, s-maxage
    and no-cache would turn SWR off, so they must never be added
    (tests/test_cache_headers.py)."""
    return f"max-age={edge_ttl}, stale-while-revalidate={swr}" if swr else f"max-age={edge_ttl}"


def _asof_from_args(args):
    """The as-of date a data page pins its UPPER bound to, or None for a "latest"
    view. ``d2`` (range end) then ``d`` (snapshot) pin the page; ``d1`` alone (open
    range) means "to latest" and stays fresh. Malformed/absent -> None (fresh)."""
    for p in ("d2", "d"):
        v = args.get(p, "")
        if len(v) == 10:
            try:
                return datetime.strptime(v, "%Y-%m-%d").date()
            except ValueError:
                pass
    return None


def _data_page_ttls(args):
    """(browser_ttl, edge_ttl, swr) for a data page, by the age of the date it pins."""
    asof = _asof_from_args(args)
    if asof is None:
        return _TTL_LATEST
    age = (_date.today() - asof).days
    if age > 365:
        return _TTL_DEEP
    if age > 14:
        return _TTL_SETTLED
    return _TTL_LATEST

# Aggressive SEO/AI crawlers blocked at the origin (mirror of Cloudflare WAF rule).
# Defense-in-depth in case direct *.onrender.com URL is hit.
BLOCKED_BOT_UA_SUBSTRINGS = (
    "semrushbot", "ahrefsbot", "mj12bot", "dotbot", "petalbot",
    "yandexbot", "baiduspider", "bytespider", "gptbot", "claudebot",
    "ccbot", "amazonbot", "applebot", "facebookexternalhit",
    "meta-externalagent", "perplexitybot", "diffbot", "blexbot",
)

# Interactive/account features deferred for the read-only archive (see CLAUDE.md).
# Every path under these prefixes returns 410 Gone rather than a 500. /contact is
# here because its handler reads the `iplog` schema, which the archive never had,
# and its form never verified its CAPTCHA or sent mail.
DEFERRED_FEATURE_PREFIXES = (
    "/webbmail", "/vote", "/pollman", "/mailman", "/dbeditor", "/contact",
)

# Paths kept out of search indexes. Single source of truth shared by robots.txt
# and the XML sitemap (the sitemap must never list a Disallowed path). Entries
# ending in "/" are directory prefixes; the rest are exact paths. Per-day CCASS
# deep-link history pages are infinite ?d=&i= combinations with zero crawl value;
# CSV exports are large; the trailing-slash entries are deferred features.
ROBOTS_DISALLOW = (
    "/ccass/chldchg.asp", "/ccass/choldings.asp", "/ccass/chistory.asp",
    "/ccass/chldchght.asp", "/ccass/portchg.asp", "/ccass/cconchist.asp",
    "/ccass/ctothist.asp", "/ccass/nciphist.asp", "/ccass/brokhist.asp",
    "/ccass/ipstakes.asp",
    "/CSV.asp", "/dbpub/CSV.asp", "/dbpub/pricesCSV.asp", "/dbpub/govacCSV.asp",
    "/dbeditor/", "/webbmail/", "/vote/", "/pollman/", "/mailman/", "/contact/",
    "/_probe/",
    "/*page=all", "/*sort=*page=", "/*page=*sort=",  # webbsite/pagination.py
)

# A robots rule is a prefix match on path + query, with "*" for any run of
# characters (RFC 9309). Compiled once; used to refuse Disallowed URLs to
# self-declared crawlers below.
_ROBOTS_DISALLOW_RE = re.compile(
    "|".join("(?:" + ".*".join(map(re.escape, rule.split("*"))) + ")"
             for rule in ROBOTS_DISALLOW)
)

# A self-declared crawler: "...bot/1.0", "bingbot", "Claude-SearchBot",
# "GoogleOther", "...crawler", "...spider". The look-behind spares the CUBOT
# phone brand. Browsers never say any of these.
_CRAWLER_UA_RE = re.compile(r"(?<!cu)bot\b|crawler|spider|slurp|googleother", re.I)
# Link previewers fetch one URL a person just pasted into a chat; they are not
# crawling, so a shared Disallowed link still unfurls.
_LINK_PREVIEW_UA_RE = re.compile(
    r"slackbot|twitterbot|discordbot|linkedinbot|telegrambot|whatsapp|skypeuripreview",
    re.I,
)


def robots_disallowed(path_and_query: str) -> bool:
    """True when robots.txt Disallows this URL (path plus "?query", if any)."""
    return _ROBOTS_DISALLOW_RE.match(path_and_query) is not None


# /_probe/swr/<variant>: which header does Cloudflare honour stale-while-revalidate
# in? Its docs say "in the Cache-Control header" (revalidation page) but also that
# Cache-Control "does not affect caching decisions" once CDN-Cache-Control is
# present (CDN-Cache-Control page) -- which is how every data page here is sent.
# Each variant returns a timestamp body with a 30 s edge TTL and a 10 min SWR
# window in one place; curl it through the edge (deploy/README.md "Edge
# stale-while-revalidate") and see which one answers UPDATING with the old body.
SWR_PROBE_HEADERS = {
    "cc":    {"Cache-Control": "public, max-age=30, stale-while-revalidate=600"},
    "cdn":   {"Cache-Control": "public, max-age=5",
              "CDN-Cache-Control": "max-age=30, stale-while-revalidate=600"},
    "cfcdn": {"Cache-Control": "public, max-age=5",
              "Cloudflare-CDN-Cache-Control": "max-age=30, stale-while-revalidate=600"},
    "mixed": {"Cache-Control": "public, max-age=5, stale-while-revalidate=600",
              "CDN-Cache-Control": "max-age=30"},
}


class _LiveStderrHandler(logging.StreamHandler):
    """A StreamHandler that looks up sys.stderr at emit time, not at config time.

    Test runners (pytest's capture) swap sys.stderr per test and close the old
    one; a handler that captured the object at startup then raises "Logging
    error" from the atexit engine-dispose line. Production never notices the
    difference, and the tests stop printing a spurious traceback.
    """

    def __init__(self):
        super().__init__(stream=None)

    @property
    def stream(self):
        return sys.stderr

    @stream.setter
    def stream(self, value):  # StreamHandler.__init__ assigns it; ignore.
        pass


def _configure_logging(app):
    """One explicit logging config, applied before anything logs.

    Nothing configured logging before this: the root logger sat at WARNING so
    every logger.info in the app was silently dropped, and the `webbsite` logger
    reached the journal only because its name happened to equal Flask's
    app.logger name. Flask skips its own default handler when the logger already
    has one, so there is no double-logging.
    """
    level = "DEBUG" if app.config.get("DEBUG") else "INFO"
    logging.config.dictConfig({
        "version": 1,
        "disable_existing_loggers": False,
        "formatters": {
            "plain": {"format": "%(asctime)s %(levelname)s %(name)s: %(message)s"},
        },
        "handlers": {
            "stderr": {"()": _LiveStderrHandler, "formatter": "plain"},
        },
        "loggers": {
            "webbsite": {"level": level, "handlers": ["stderr"], "propagate": False},
        },
        "root": {"level": "WARNING", "handlers": ["stderr"]},
    })


def _group_db_errors_by_route(event, hint):
    """Sentry before_send: one issue per route for db.py's error log.

    execute_query logs every failed query from the same frame, so their in-app
    stack is identical and Sentry merged unrelated failures into one issue
    (WEBBSITE-1C held both status.asp's missing table and ncipchg.asp's missing
    join). Adding the Flask endpoint to the default fingerprint splits them
    again without losing the per-exception-type grouping.
    """
    if event.get("logger") != "webbsite.db":
        return event
    # Except the database going away (a failure to connect, or a connection
    # lost mid-query): that is not the route, so one outage is one issue (a 1 s
    # refusal on 2026-09-23 filed nine, one per route). db.py flags those lines.
    record = (hint or {}).get("log_record")
    if record is not None and getattr(record, "db_outage", False):
        event["fingerprint"] = ["webbsite.db", "connection-failed"]
    elif event.get("transaction"):
        event["fingerprint"] = ["{{ default }}", event["transaction"]]
    return event


def _reported_by_db(event, hint):
    """Whether this is a route re-logging a failure db.py already reported.

    db.py logs every failed query with its SQL, then raises; the route catches
    it and logs again, as its own issue under another exception type (every
    timeout was WEBBSITE-1Y and 1Z). The route's line is the duplicate when
    its exception is in the chain db.py raised, or, logged without exc_info
    (most routes: f"Error ...: {ex}"), when its message quotes one. An
    unhandled exception (no logger) is always kept.
    """
    if event.get("logger") in (None, "webbsite.db") or not has_app_context():
        return False
    reported = g.get("db_reported") or []
    if not reported:
        return False
    record = (hint or {}).get("log_record")
    exc = ((hint or {}).get("exc_info") or (None, None))[1] or (
        record.exc_info[1] if record is not None and record.exc_info else None
    )
    chain = []
    while exc is not None and exc not in chain:
        chain.append(exc)
        exc = exc.__cause__  # not __context__: an error raised while handling one is its own
    if chain:
        return any(r is c for r in reported for c in chain)
    message = record.getMessage() if record is not None else ""
    return any(str(r) and str(r) in message for r in reported)


def _failed_to_connect(event, hint):
    """An unhandled exception (Flask's own event, no logger) caused by a failure
    to connect or a connection lost mid-query: a route that does not catch it
    500s, and when a request failed to connect more than once Sentry's dedupe
    (last exception only) lets this event through. It belongs to the outage
    issue, not a per-route one."""
    if event.get("logger") is not None or not has_app_context():
        return False
    failed = g.get("db_connect_failed") or []
    exc = ((hint or {}).get("exc_info") or (None, None))[1]
    seen = []
    while exc is not None and exc not in seen:
        seen.append(exc)
        exc = exc.__cause__
    return any(f is c for f in failed for c in seen)


def _leave_out_form_variables(event):
    """Take the variables of every stack frame out of a form post's event: they
    hold what the visitor typed (db.py takes it out of the error text). A page
    asked for by its URL keeps them. Changes event."""
    if (event.get("request") or {}).get("method") != "POST":
        return
    for kind in ("exception", "threads"):
        for value in (event.get(kind) or {}).get("values") or []:
            for frame in (value.get("stacktrace") or {}).get("frames") or []:
                frame.pop("vars", None)


def _before_send(event, hint):
    """Sentry before_send: drop route duplicates of db.py's report, leave out
    what a visitor typed into a form, then group."""
    if _reported_by_db(event, hint):
        return None
    _leave_out_form_variables(event)
    if _failed_to_connect(event, hint):
        event["fingerprint"] = ["webbsite.db", "connection-failed"]
        return event
    return _group_db_errors_by_route(event, hint)


def _sentry_options(app):
    """sentry_sdk.init's arguments (the regression tests reuse them)."""
    from sentry_sdk.integrations.flask import FlaskIntegration
    from sentry_sdk.integrations.logging import LoggingIntegration

    return dict(
        dsn=app.config.get("SENTRY_DSN"),
        environment=app.config.get("SENTRY_ENVIRONMENT"),
        integrations=[
            FlaskIntegration(),
            LoggingIntegration(level=logging.INFO, event_level=logging.ERROR),
        ],
        traces_sample_rate=0.05,
        send_default_pii=False,
        # A request body is a form a visitor filled in. send_default_pii does not
        # cover it: by default it goes along with every error and sampled trace.
        max_request_body_size="never",
        before_send=_before_send,
    )


def _init_sentry(app):
    """Error reporting, on only when SENTRY_DSN is set (deploy/README.md).

    The Flask integration captures every unhandled exception with the request
    attached; the logging integration turns every ERROR log line (db.py logs one
    for each failed query before the route swallows it) into an event too. That
    is what makes the 188 `except Exception: render empty page` blocks visible
    without rewriting them; the route's own re-log of the same failure is
    dropped (_reported_by_db). Traces are sampled low to get per-route timing
    without paying for every request.
    """
    if not app.config.get("SENTRY_DSN"):
        return False
    import sentry_sdk

    sentry_sdk.init(**_sentry_options(app))
    return True


def create_app(config_class=Config):
    app = Flask(__name__)
    app.config.from_object(config_class)

    # A deployment overlay's templates/static win over ours (webbsite/overlay.py).
    # Applied first, before anything renders; a configured-but-missing overlay
    # raises here rather than serving upstream branding.
    from webbsite import overlay

    overlay.apply(app, app.config.get("WEBBSITE_OVERLAY_DIR"))

    _configure_logging(app)
    sentry_on = _init_sentry(app)

    # No in-process compression: Caddy's `encode gzip` (deploy/Caddyfile) does it
    # off the worker thread. Flask-Compress at level 6 was burning request-slot
    # CPU on work the proxy repeated.

    # Initialize database
    from webbsite import db

    db.init_app(app)

    # Register template filters and globals from asp_helpers
    from webbsite.asp_helpers import (
        sig,
        sig2,
        mobile,
        checked,
        checkbox,
        selected,
        tick,
        ms_date,
        force_date,
        date_str,
        int_str,
        pc_str,
        digits,
        iif,
        if_null,
        sp_date,
        yn,
        write_nav,
    )

    app.jinja_env.filters["sig"] = sig
    app.jinja_env.filters["sig2"] = sig2
    app.jinja_env.filters["ms_date"] = ms_date
    app.jinja_env.filters["force_date"] = force_date
    app.jinja_env.filters["date_str"] = date_str
    app.jinja_env.filters["int_str"] = int_str
    app.jinja_env.filters["pc_str"] = pc_str
    app.jinja_env.filters["digits"] = digits
    app.jinja_env.filters["sp_date"] = sp_date
    app.jinja_env.filters["yn"] = yn

    # Register as global functions (can be called directly)
    app.jinja_env.globals["mobile"] = mobile
    app.jinja_env.globals["checked"] = checked
    app.jinja_env.globals["checkbox"] = checkbox
    app.jinja_env.globals["selected"] = selected
    app.jinja_env.globals["tick"] = tick
    app.jinja_env.globals["sig"] = sig
    app.jinja_env.globals["iif"] = iif
    app.jinja_env.globals["if_null"] = if_null
    app.jinja_env.globals["write_nav"] = write_nav

    # Deep links from HK registry numbers to crhk.guru company pages.
    from webbsite.crhk import crhk_company_url

    app.jinja_env.globals["crhk_company_url"] = crhk_company_url

    # Register blueprints with URL prefixes matching original ASP structure
    # URLs include .asp extension for exact match with original site
    from webbsite.routes import (
        search,
        prices,
        ccass,
        articles,
        webbmail,
        vote,
        pollman,
        mailman,
        contact,
        dbeditor,
        pages,
        sitemap,
    )
    from webbsite.routes import dbpub

    # Main database query pages - dbpub is now split into multiple sub-modules
    dbpub.register_blueprints(app)
    app.register_blueprint(search.bp, url_prefix="/dbpub")
    app.register_blueprint(ccass.bp, url_prefix="/ccass")
    # prices.asp: economic-data chart (CPI, import prices, etc.), keyed by dataitem id
    app.register_blueprint(prices.bp, url_prefix="/dbpub")

    # Articles (729 routes via stories table)
    app.register_blueprint(articles.bp, url_prefix="/articles")

    # Static content pages
    app.register_blueprint(pages.bp, url_prefix="/pages")

    # XML sitemap (sitemap index + child sitemaps) for crawler discovery
    app.register_blueprint(sitemap.bp)

    # User features
    app.register_blueprint(webbmail.bp, url_prefix="/webbmail")
    app.register_blueprint(vote.bp, url_prefix="/vote")
    app.register_blueprint(pollman.bp, url_prefix="/pollman")
    app.register_blueprint(mailman.bp, url_prefix="/mailman")
    app.register_blueprint(contact.bp, url_prefix="/contact")

    # Database editor (requires authentication)
    app.register_blueprint(dbeditor.bp, url_prefix="/dbeditor")

    # Home page - redirect to database query interface
    @app.route("/")
    def index():
        return redirect("/dbpub/")

    # Health check endpoint.
    #
    # Bare /health is a liveness probe: cheap, no I/O, answers "this process is
    # up and routing". /health?deep=1 is the readiness probe an external uptime
    # monitor should point at, because a shallow 200 is exactly what let a real
    # outage hide -- and the failure it hides is not hypothetical: on 2026-09-11
    # this app stayed perfectly healthy for five days while the site served 521s.
    #
    # The deep check deliberately does NOT go through webbsite.watermarks: that
    # module swallows DB errors and returns a frozen-archive fallback so pages
    # degrade instead of 500ing, which is right for pages and exactly wrong here
    # -- it would report ok with Postgres dead. It also deliberately does not
    # render a page (the pattern used elsewhere in the fleet): the heavy pages
    # here cost hundreds of ms, and a 5-minute probe that adds load to a box
    # whose failure mode IS load would be a monitor that causes outages.
    @app.route("/_probe/swr/<variant>")
    def swr_probe(variant):
        """No database, no template: a timestamp under one header variant."""
        headers = SWR_PROBE_HEADERS.get(variant)
        if headers is None:
            return Response("unknown variant\n", status=404, mimetype="text/plain")
        return Response(f"{time.time():.3f}\n", mimetype="text/plain", headers=headers)

    @app.route("/health")
    def health():
        if request.args.get("deep", "") not in ("1", "true", "True", "yes"):
            return {"status": "ok"}, 200

        from .db import execute_scalar

        body = {"status": "ok", "deep": "ok"}
        try:
            # One round-trip that proves the pool, the connection, the schema and
            # the refresh loader's own watermark all still exist.
            ccass_done = execute_scalar(
                "SELECT val FROM enigma.log WHERE name = %s", ("CCASSdateDone",)
            )
            if not ccass_done:
                raise RuntimeError("enigma.log has no CCASSdateDone row")

            # Same freshness semantics as the loader's healthcheck gate
            # (scripts/refresh/refresh.py::freshness_ok): how many trading days
            # have closed that we have not loaded CCASS for, against the budget
            # both sides read from deploy/freshness.toml (4 today, so a long
            # weekend or one late upstream run is not an alarm).
            behind = execute_scalar(
                "SELECT count(*) FROM ccass.calendar WHERE tradedate > %s", (ccass_done,)
            )
            body["ccass_done"] = str(ccass_done)
            body["trading_days_behind"] = int(behind)
            body["budget_trading_days"] = freshness.budget_for(_date.today())
        except Exception as exc:
            logger.exception("deep health check failed")
            # 500, not 503: the data being stale is a different fact from the
            # database being unreachable, and they want different pages.
            # Only the class name goes out: this endpoint is public, and a
            # driver message can carry the DSN host and port. The full error
            # is in the log line above, and so in Sentry.
            return {"status": "error", "deep": type(exc).__name__}, 500

        if body["trading_days_behind"] > body["budget_trading_days"]:
            body["status"] = "stale"
            return body, 503
        return body, 200

    @app.route("/robots.txt")
    def robots_txt():
        lines = (
            ["User-agent: *"]
            + [f"Disallow: {d}" for d in ROBOTS_DISALLOW]
            + [
                "Crawl-delay: 10",
                "",
                f"Sitemap: https://{app.config['CANONICAL_HOST']}/sitemap.xml",
                "",
            ]
        )
        return Response("\n".join(lines), mimetype="text/plain")

    # One id per request. Caddy mints X-Request-Id (deploy/Caddyfile) and we
    # echo it on the response, tag Sentry with it and put it in the slow-request
    # log, so every record of one request shares one string. A request that
    # arrives without one (local dev, direct curl) gets a fresh id here.
    # Registered first so even a 403/410 short-circuit below carries it.
    @app.before_request
    def _request_id():
        rid = request.headers.get("X-Request-Id", "").strip() or uuid.uuid4().hex
        g.request_id = rid[:64]
        if sentry_on:
            import sentry_sdk
            sentry_sdk.set_tag("request_id", g.request_id)
            # The 04:30 route check (tests/check_all_routes.py): its timeouts are
            # real signal, but under its own 6-way load, so say so.
            ua = request.headers.get("User-Agent", "")
            if ua.startswith("webbsite-route-check/"):
                sentry_sdk.set_tag("synthetic", "route-check")
            elif ua.startswith("webbsite-warm/"):
                # The cache warmer: deliberate cold computes, not visitor latency.
                sentry_sdk.set_tag("synthetic", "warm")

    @app.after_request
    def _echo_request_id(response):
        rid = getattr(g, "request_id", None)
        if rid:
            response.headers["X-Request-Id"] = rid
        return response

    # Server-Timing on every response (webbsite/timing.py). Registered this early
    # so it runs after the cache-header and slow-log hooks and times them too.
    from webbsite import timing

    timing.init_app(app)

    # Block aggressive crawlers at the origin (defense-in-depth; CF WAF is primary)
    @app.before_request
    def _block_bots():
        ua = request.headers.get("User-Agent", "").lower()
        if ua and any(s in ua for s in BLOCKED_BOT_UA_SUBSTRINGS):
            return Response("Forbidden\n", status=403, mimetype="text/plain")

    # A crawler that ignores robots.txt gets a 403 on a Disallowed URL before
    # any query runs. On 2026-11-12 one crawler fetched 14.6k distinct
    # historical portchg.asp date pairs in a day: two thirds of all database
    # time, and the disk queue it built timed out unrelated routes. no-store:
    # the edge keys on the URL, not the UA, so a 403 must never be cached.
    @app.before_request
    def _refuse_disallowed_to_crawlers():
        ua = request.headers.get("User-Agent", "")
        if not _CRAWLER_UA_RE.search(ua) or _LINK_PREVIEW_UA_RE.search(ua):
            return None
        # Decoded, as request.args sees it: "page=%61ll" is "page=all".
        qs = unquote_plus(request.query_string.decode("latin-1"))
        if robots_disallowed(request.path + ("?" + qs if qs else "")):
            return Response(
                "Disallowed by /robots.txt\n", status=403, mimetype="text/plain",
                headers={"Cache-Control": "no-store"},
            )
        return None

    # Interactive/account features (webbmail, voting, polls, mailing lists, the
    # editor) depend on auth/write paths that don't apply to a read-only archive;
    # they were intentionally never implemented. Return a clean 410 Gone instead
    # of leaking a 500 from a half-wired handler. (These prefixes are also
    # Disallowed in robots.txt.)
    @app.before_request
    def _deferred_features_gone():
        path = request.path
        for pre in DEFERRED_FEATURE_PREFIXES:
            if path == pre or path.startswith(pre + "/"):
                return render_template("unavailable.html"), 410

    # Slow request logging
    @app.before_request
    def _start_timer():
        g._request_start = time.monotonic()
        timing.start_request()

    @app.after_request
    def _log_slow_requests(response):
        elapsed = time.monotonic() - getattr(g, "_request_start", time.monotonic())
        if elapsed > 5:
            logger.warning(
                "SLOW REQUEST: %.1fs %s %s (status %s) rid=%s",
                elapsed, request.method, request.path, response.status_code,
                getattr(g, "request_id", "-"),
            )
        return response

    @app.after_request
    def _set_cache_headers(response):
        # A route that caught a database failure rendered a partial or empty
        # page (a 200, or a "not found" it could not really know): serve it,
        # but never cache it (db._mark_failed).
        if g.get("db_failed"):
            response.headers["Cache-Control"] = "no-store"
            response.headers.pop("CDN-Cache-Control", None)
            return response
        if response.status_code >= 400:
            return response
        path = request.path

        # Static assets: 1 day browser, 30 days edge
        if path.startswith("/static/"):
            response.headers["Cache-Control"] = "public, max-age=86400, immutable"
            response.headers["CDN-Cache-Control"] = "max-age=2592000"
            return response

        # Health endpoint: never cache
        if path == "/health":
            response.headers.setdefault("Cache-Control", "no-store")
            return response

        # CSV exports. A CSV that pins an old end-date is settled history (1d/1d);
        # a "latest" CSV (no end-date, or a recent one) tracks the daily refresh (1h/4h).
        if path.endswith("CSV.asp"):
            if _asof_from_args(request.args) and _data_page_ttls(request.args) != _TTL_LATEST:
                response.headers.setdefault("Cache-Control", "public, max-age=86400")
                response.headers["CDN-Cache-Control"] = "max-age=86400"
            else:
                response.headers.setdefault("Cache-Control", "public, max-age=3600")
                response.headers["CDN-Cache-Control"] = "max-age=14400"
            return response

        # Articles never change once published: 7 day browser, 1 year edge
        if path.startswith("/articles/"):
            response.headers.setdefault("Cache-Control", "public, max-age=604800")
            response.headers["CDN-Cache-Control"] = "max-age=31536000"
            return response

        # Static info pages: 1 day browser, 7 days edge. The status page and the FAQ show
        # how far the data goes (includes/what_is_updated.html): they are data pages, below.
        if path.startswith("/pages/") and request.endpoint not in ("pages.status", "pages.faq"):
            response.headers.setdefault("Cache-Control", "public, max-age=86400")
            response.headers["CDN-Cache-Control"] = "max-age=604800"
            return response

        # Data pages (.asp or directory index). The archive is refreshed daily, so a
        # page's TTL follows the age of the date it pins: a "latest" view (no end-date
        # or a recent one) is fresh for only ~4h at the edge so a refresh shows up quickly
        # without a purge, while a page pinned to old history caches 30d/1y. A
        # high-cardinality crawler page with no ?d= (orgdata.asp?p=…) renders refreshed
        # data, so the shorter latest-tier TTL is correct.
        if path.endswith(".asp") or path.endswith("/"):
            ttl_browser, ttl_edge, swr = _data_page_ttls(request.args)
            # A precomputed page served the previous data version while another
            # worker recomputes it (webbsite/precompute.py): keep it only briefly.
            if g.get("cache_state") == "stale":
                ttl_browser, ttl_edge, swr = _TTL_STALE
            response.headers.setdefault("Cache-Control", f"public, max-age={ttl_browser}")
            response.headers["CDN-Cache-Control"] = _edge_cc(ttl_edge, swr)
        return response

    # Make today's date available to every template (the shared navbars.html
    # stockbar/hklistings macro compares delist dates against `now`; without this
    # any caller that doesn't pass `now` 500s on a delisted listing).
    @app.context_processor
    def _inject_now():
        from datetime import date as _date
        return {"now": _date.today()}

    # Expose the live data watermarks to every template (the CTA banner says how
    # current the archive is). Best-effort — never break rendering on a DB hiccup.
    @app.context_processor
    def _inject_data_asof():
        from webbsite import watermarks
        try:
            return {"data_asof": watermarks.quotes_end(), "ccass_asof": watermarks.ccass_done()}
        except Exception:
            return {"data_asof": None, "ccass_asof": None}

    # Site identity for templates: page titles, headings, the search box.
    # CANONICAL_HOST rides along so an overlay need not reach into config.
    app.jinja_env.globals["site_name"] = app.config["SITE_NAME"]
    app.jinja_env.globals["site_short_name"] = app.config["SITE_SHORT_NAME"]
    app.jinja_env.globals["canonical_host"] = app.config["CANONICAL_HOST"]

    # Expose canonical_query() to templates (base.html builds rel=canonical from it).
    from webbsite.asp_helpers import canonical_query
    app.jinja_env.globals["canonical_query"] = canonical_query
    from webbsite.pagination import page_url

    app.jinja_env.globals["page_url"] = page_url

    # Custom error handlers
    from webbsite.db import QueryTimeoutError

    @app.errorhandler(QueryTimeoutError)
    def query_timeout(e):
        return render_template("errors/timeout.html"), 504

    @app.errorhandler(404)
    def page_not_found(e):
        return render_template("errors/404.html"), 404

    @app.errorhandler(500)
    def internal_server_error(e):
        return render_template("errors/500.html"), 500

    return app
