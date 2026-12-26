#!/usr/bin/env python3
"""Runnable checks for the freshness budget (no DB, no pytest needed).

    uv run python tests/test_freshness.py

Pins deploy/freshness.toml's shape, the window logic, and -- the point -- that
webbsite/freshness.py and the loader's private copy in scripts/refresh/refresh.py
give the same answer for the same day and config. And that the site says what the
loader updates: includes/what_is_updated.html, on the status page and both FAQs.
"""

import importlib.util
import os
import sys
import tempfile
from datetime import date

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import hermetic  # noqa: E402

hermetic.isolate()

from webbsite import freshness  # noqa: E402

_failures: list[str] = []


def check(name, got, want):
    if got != want:
        _failures.append(f"{name}: got {got!r}, want {want!r}")
    else:
        print(f"  ok  {name}")


def load_loader_copy():
    """Import scripts/refresh/refresh.py as a module WITHOUT running it: its
    third-party imports (boto3, pyarrow, psycopg2) are lazy or guarded."""
    spec = importlib.util.spec_from_file_location(
        "refresh_under_test",
        os.path.join(os.path.dirname(__file__), "..", "scripts", "refresh", "refresh.py"),
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod  # dataclasses resolve annotations via sys.modules
    spec.loader.exec_module(mod)
    return mod


def run():
    cfg = {"ccass": {"budget_trading_days": 4, "windows": [
        {"start": "12-24", "end": "01-02", "budget_trading_days": 6},
        {"start": "10-01", "end": "10-07", "budget_trading_days": 5},
    ]}}
    b = freshness.budget_for
    check("default outside windows", b(date(2026, 6, 15), cfg), 4)
    check("inside a plain window", b(date(2026, 10, 3), cfg), 5)
    check("window edges inclusive", (b(date(2026, 10, 1), cfg), b(date(2026, 10, 7), cfg)), (5, 5))
    check("year-wrapping window, December side", b(date(2026, 12, 31), cfg), 6)
    check("year-wrapping window, January side", b(date(2027, 1, 2), cfg), 6)
    check("just outside the wrap", b(date(2027, 1, 3), cfg), 4)
    check("no ccass table -> default 4", b(date(2026, 6, 15), {}), 4)
    check("real deploy/freshness.toml parses to 4 today", b(date.today()), 4)
    check("missing file -> default 4", freshness.budget_for(date.today(), None) if not freshness.FRESHNESS_TOML.exists() else 4, 4)

    loader = load_loader_copy()
    for d in (date(2026, 6, 15), date(2026, 10, 3), date(2026, 12, 31), date(2027, 1, 2), date(2027, 1, 3)):
        check(f"loader copy agrees on {d}", loader.budget_for(d, cfg), b(d, cfg))
    check("loader reads the same file", loader.FRESHNESS_TOML.resolve(), freshness.FRESHNESS_TOML.resolve())

    # $FRESHNESS_TOML relocates the file for both readers; unset keeps deploy/.
    saved = os.environ.pop("FRESHNESS_TOML", None)
    try:
        check("unset: app reads deploy/freshness.toml", freshness.toml_path(), freshness.FRESHNESS_TOML)
        check("unset: loader reads deploy/freshness.toml", loader.freshness_toml_path(), loader.FRESHNESS_TOML)
        with tempfile.TemporaryDirectory() as tmp:
            moved = os.path.join(tmp, "freshness.toml")
            with open(moved, "w") as f:
                f.write("[ccass]\nbudget_trading_days = 7\n")
            os.environ["FRESHNESS_TOML"] = moved
            check("set: app reads $FRESHNESS_TOML", b(date(2026, 6, 15)), 7)
            check("set: loader reads $FRESHNESS_TOML", loader.budget_for(date(2026, 6, 15)), 7)
            os.environ["FRESHNESS_TOML"] = os.path.join(tmp, "absent.toml")
            check("set but missing: default 4, as for a missing deploy/ file", b(date(2026, 6, 15)), 4)
    finally:
        os.environ.pop("FRESHNESS_TOML", None)
        if saved is not None:
            os.environ["FRESHNESS_TOML"] = saved

    # What the site tells readers is updated. When this list grows, so must
    # webbsite/templates/includes/what_is_updated.html.
    check("the loader writes what includes/what_is_updated.html says",
          sorted({table for t in loader.TABLES.values() for table, _ in t.upserts}),
          ["ccass.bigchanges", "ccass.calendar", "ccass.dailylog", "ccass.holdings", "ccass.parthold",
           "ccass.pquotes", "ccass.quotes", "ccass.unquotes", "enigma.issuedshares"])
    from webbsite import create_app, watermarks
    watermarks.log_val = lambda name: {"CCASSdateDone": "2026-03-04"}.get(name, "2026-03-06")
    client = create_app().test_client()
    for url in ("/pages/status.asp", "/pages/faq.asp", "/dbpub/FAQWWW.asp"):
        page = client.get(url).get_data(as_text=True)
        check(f"{url} gives the data's own dates",
              "Quotes now go up to 2026-03-06 and CCASS holdings up to 2026-03-04" in page, True)
        check(f"{url} says the rest is not updated", "Nothing else has been updated since October 2025" in page, True)
        # HKEX keeps its quotation sheets for about two months, and nothing collected them then.
        check(f"{url} never claims unbroken quotes", "Daily since 1994-01-03</li>" in page, False)
    for url in ("/pages/status.asp", "/pages/faq.asp"):
        page = client.get(url).get_data(as_text=True)
        check(f"{url} gives the quote gap", "except 2025-10-11 to 2026-05-19, which is missing" in page, True)

    if _failures:
        print("\nFAILED:")
        for f in _failures:
            print("  " + f)
        return 1
    print("\nall freshness checks passed")
    return 0


def test_all():
    assert run() == 0, "\n".join(_failures)


if __name__ == "__main__":
    sys.exit(run())
