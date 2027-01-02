"""
Statistical analysis and reporting routes
"""

from flask import Blueprint, render_template, request, abort, current_app, Response, stream_with_context
from datetime import date, datetime, time, timedelta
import calendar
import csv as csvlib  # a route below is named csv
import io
import re
from urllib.parse import quote as url_quote
from sqlalchemy import text
from werkzeug.exceptions import HTTPException
from webbsite.db import execute_query, execute_scalar, get_db, stream_query
from webbsite.asp_helpers import get_int, get_bool, get_str, get_dbl, get_date_or_default
from webbsite import watermarks
from webbsite.crhk import crhk_company_url

from webbsite.pagination import current_page
from webbsite.precompute import ordinal, precomputed, sort_rows
from webbsite.sqlfrag import cum_adjust


# (field, descending) for each leagueDirsHK sort key, mirroring order_map's
# SQL; the name sorts on its database ordinal, so the cached path orders names
# by the collation as the SQL does (PG: NULLs last ascending, first descending).
_LEAGUE_SORT = {
    "cntdn": ("cntpos", True), "cntup": ("cntpos", False),
    "nameup": ("o_name", False), "namedn": ("o_name", True),
    "cagreldn": ("cagrel", True), "cagrelup": ("cagrel", False),
    "agedn": ("yob", False), "ageup": ("yob", True),
    "sexdn": ("sex", True), "sexup": ("sex", False),
}


def _sort_league_rows(rows, sort_keys):
    """Apply the requested sort keys s1 > s2 > s3."""
    return sort_rows(rows, [_LEAGUE_SORT[sort_keys[i]] for i in (1, 2, 3)
                            if sort_keys.get(i) in _LEAGUE_SORT])

def _today_or_live(page, d, compute):
    """A snapshot-at-d page: today's view (the default, and what crawlers and
    visitors overwhelmingly ask for) is precomputed once per data version and
    day; any other date is computed live."""
    if d == date.today():
        return precomputed(page, "today", ("enigma", "today"), compute, module=__name__)
    return compute()


bp = Blueprint("dbpub_statistics", __name__)

_LEAGUE_NAME = "p.name1 || COALESCE(', ' || p.name2, '') || COALESCE(' ' || p.cname, '')"


def _hkid_check_digit(id_no_cd):
    """HK Identity Card check digit for an ID *without* its check digit.

    Port of the original VBScript (idcheck.asp / the checkdigit() proc): weighted
    sum mod 11. Note VBScript Int() floors toward -infinity, so its
    `cd - 11*Int(cd/11)` is exactly Python's floor-based `% 11`. Returns a str
    '0'-'9' or 'A', or None if the input isn't a valid 7/8-char ID.
    """
    s = (id_no_cd or "").strip().upper()
    n = s[-6:]
    if len(s) < 7 or len(s) > 8 or not n.isdigit():
        return None
    cd = 0
    if len(s) == 8:
        cd = 9 * (ord(s[0]) - 58)
    cd += (
        8 * (ord(s[-7]) - 64)
        + 7 * int(n[0]) + 6 * int(n[1]) + 5 * int(n[2])
        + 4 * int(n[3]) + 3 * int(n[4]) + 2 * int(n[5])
    )
    cd = (11 - cd) % 11
    return "A" if cd == 10 else str(cd)


@bp.route("/idcheck.asp")
def idcheck():
    """Hong Kong Identity Card check-digit generator - port of idcheck.asp.
    Pure client-input calculation (no DB)."""
    raw = get_str("ID", "").strip().upper()
    cd = _hkid_check_digit(raw)
    if cd is not None:
        hint = "The check digit is: " + cd
    else:
        hint = ""
        if len(raw) < 7 or len(raw) > 8:
            hint = "The ID must be 7 or 8 characters. "
        if not raw[-6:].isdigit():
            hint += "The last 6 characters must be digits 0-9. "
    return render_template("dbpub/idcheck.html", id=raw, hint=hint)


@bp.route("/HKIDindex120215.asp")
def hkidindex_full():
    """The pre-2013 HK Identity Card index — SUSPENDED by default.

    David Webb took the public bulk HKID index offline in 2013 (Privacy
    Commissioner concerns); we honour that. The underlying data still exists
    (enigma.people.hkid / .hkidsource, drawn from already-public documents) and
    the full page is implemented below, but it only renders when the operator
    opts in via PUBLISH_HKID_INDEX=true (see config.py). Otherwise it shows the
    same suspension notice as HKIDindex.asp. Re-publishing IDs is a deliberate
    operator decision — do not enable casually.
    """
    if not current_app.config.get("PUBLISH_HKID_INDEX"):
        return render_template("dbpub/hkidindex.html")  # suspension notice

    sort = get_str("sort", "hkidup")
    order_map = {
        "hkidup": "hkid",
        "hkiddn": "hkid DESC",
        "nameup": "name1, name2",
        "namedn": "name1 DESC, name2 DESC",
    }
    if sort not in order_map:
        sort = "hkidup"
    rows = execute_query(
        f"""
        SELECT personid, name1, name2, hkid, hkidsource
        FROM enigma.people
        WHERE hkidsource IS NOT NULL
        ORDER BY {order_map[sort]}
        """
    )
    for r in rows:
        r["cd"] = _hkid_check_digit(r["hkid"]) or ""
    total = len(rows)
    prefixes = execute_query(
        """
        SELECT LEFT(hkid, LENGTH(hkid) - 6) AS prefix, COUNT(personid) AS count
        FROM enigma.people
        WHERE hkidsource IS NOT NULL
        GROUP BY prefix ORDER BY prefix
        """
    )
    return render_template(
        "dbpub/hkidindex_full.html",
        people=rows, prefixes=prefixes, total=total, sort=sort,
    )


@bp.route("/enigma.orgdata.asp")
def enigma_orgdata():
    """
    Spurious migration-artifact route (there is no original enigma.orgdata.asp);
    the real, fully-featured page is orgdata.asp. Redirect there, preserving
    the query string, rather than render this duplicate's mismatched output.
    """
    from flask import redirect

    _qs = request.query_string.decode()
    return redirect("/dbpub/orgdata.asp" + (("?" + _qs) if _qs else ""), code=301)


@bp.route("/enigma.positions.asp")
def enigma_positions():
    """
    Director enigma.positions across all companies - port of enigma.positions.asp

    Every query parameter is forwarded untouched, so a link that arrives here
    with a ?sort= keeps working; positions.asp owns those.
    """
    # Spurious migration-artifact route (there is no original enigma.positions.asp);
    # the real, fully-featured page is positions.asp. Redirect there, preserving
    # the query string, rather than render this duplicate's mismatched output.
    from flask import redirect

    _qs = request.query_string.decode()
    return redirect("/dbpub/positions.asp" + (("?" + _qs) if _qs else ""), code=301)


# Alias route for positions.asp (backward compatibility with ASP URLs)


@bp.route("/websites.asp")
def websites():
    """
    Company websites listing

    Query params:
    - p: personid (organization)

    Shows all websites associated with an organization (active and archived)
    Tables used: enigma.web
    """
    person_id = get_int("p", 0)

    if not person_id:
        return "PersonID required", 400

    # Query websites for this organization
    websites_data = execute_query(
        """
        SELECT url, dead
        FROM enigma.web
        WHERE personid = %s
        ORDER BY dead, url
    """,
        (person_id,),
    )

    return render_template(
        "dbpub/websites.html", person_id=person_id, websites=websites_data
    )


# Matches (overlapping directors)


@bp.route("/matches.asp")
def matches():
    """
    Find common directors between two organizations

    Query params:
    - org1: first organization personid
    - org2: second organization personid
    - d: snapshot date (defaults to today)
    - sort: sorting column

    Shows people who hold positions in both organizations at a given date
    Tables used: enigma.directorships, enigma.people, enigma.positions
    """
    from datetime import date

    org1 = get_int("org1", 0)
    org2 = get_int("org2", 0)
    d = get_date_or_default("d", str(date.today()))
    sort_param = request.args.get("sort", "name")

    # Get organization names (use placeholder if missing)
    org1_name = "No organisation was specified"
    org2_name = "No organisation was specified"

    if org1:
        org1_result = execute_query(
            "SELECT name1 FROM enigma.organisations WHERE personid = %s",
            (org1,),
        )
        if org1_result:
            org1_name = org1_result[0]["name1"]

    if org2:
        org2_result = execute_query(
            "SELECT name1 FROM enigma.organisations WHERE personid = %s",
            (org2,),
        )
        if org2_result:
            org2_name = org2_result[0]["name1"]

    # Sort order mapping
    sort_mappings = {
        "app1": "app1, app2, name",
        "app2": "app2, app1, name",
        "pos1": "pos1, name",
        "pos2": "pos2, name",
        "name": "name",
    }
    ob = sort_mappings.get(sort_param, "name")

    # Query overlapping directors (only if both org IDs provided)
    matches_data = []
    if org1 and org2:
        matches_data = execute_query(
            f"""
            SELECT
                d1.director AS personid,
                p.name1 || COALESCE(', ' || p.name2, '') || COALESCE(' ' || p.cname, '') AS name,
                pns1.posshort AS pos1,
                pns1.poslong AS pos1long,
                pns2.posshort AS pos2,
                pns2.poslong AS pos2long,
                TO_CHAR(d1.apptdate, 'YYYY-MM-DD') AS app1,
                TO_CHAR(d2.apptdate, 'YYYY-MM-DD') AS app2
            FROM enigma.directorships d1
            JOIN enigma.directorships d2 ON d1.director = d2.director
            JOIN enigma.people p ON d1.director = p.personid
            JOIN enigma.positions pns1 ON d1.positionid = pns1.positionid
            JOIN enigma.positions pns2 ON d2.positionid = pns2.positionid
            WHERE d1.company = %s
              AND d2.company = %s
              AND (d1.resdate IS NULL OR d1.resdate > CAST(%s AS date))
              AND (d2.resdate IS NULL OR d2.resdate > CAST(%s AS date))
              AND (d1.apptdate IS NULL OR d1.apptdate <= CAST(%s AS date))
              AND (d2.apptdate IS NULL OR d2.apptdate <= CAST(%s AS date))
            ORDER BY {ob}
        """,
            (org1, org2, d, d, d, d),
        )

    return render_template(
        "dbpub/matches.html",
        org1=org1,
        org2=org2,
        org1_name=org1_name,
        org2_name=org2_name,
        d=d,
        matches=matches_data,
        sort_param=sort_param,
    )


# Domiciles


@bp.route("/namechangeHK.asp")
def namechange_hk():
    """
    Recent name changes for HK-incorporated companies

    Shows name changes in the last 30 days for companies incorporated in Hong Kong
    """
    sort_param = request.args.get("sort", "newup")

    # Sorts mirror the ASP's ORDER BY; names sort on database ordinals.
    sort_mappings = {
        "oldup": [("o_old", False)],
        "olddn": [("o_old", True)],
        "newdn": [("o_new", True)],
        "newup": [("o_new", False)],
        "datup": [("datechanged", False), ("o_new", False)],
        "datdn": [("datechanged", True), ("o_new", False)],
    }
    sort_spec = sort_mappings.get(sort_param, sort_mappings["newup"])

    # Query name changes for HK companies in last 30 days relative to latest data
    # domicile=1 is Hong Kong
    # Use latest data date as reference instead of CURRENT_DATE to handle stale data
    sql = f"""
        SELECT o.personid,
               nc.datechanged,
               nc.oldname,
               nc.oldcname,
               o.name1,
               o.cname,
               {ordinal("nc.oldname", "o_old")},
               {ordinal("o.name1", "o_new")}
        FROM enigma.namechanges nc
        JOIN enigma.organisations o ON nc.personid = o.personid
        WHERE o.domicile = 1
          AND o.incid IS NOT NULL
          AND (nc.oldname IS NOT NULL OR nc.oldcname IS NOT NULL)
          AND ((nc.oldname <> o.name1 OR nc.oldname IS NULL)
               OR (nc.oldcname <> o.cname OR nc.oldcname IS NULL))
          AND nc.datechanged >= (
              LEAST(CURRENT_DATE, COALESCE(
                  (SELECT MAX(datechanged) FROM enigma.namechanges WHERE datechanged < '9999-01-01'),
                  CURRENT_DATE
              )) - INTERVAL '30 days'
          )
    """
    # Scans every name change (5 s cold): once per data version and day.
    changes_data = sort_rows(
        precomputed("namechangehk", "all", ("enigma", "today"),
                    lambda: execute_query(sql, timeout_s=30), module=__name__),
        sort_spec)

    return render_template(
        "dbpub/namechange_hk.html", changes_data=changes_data, sort_param=sort_param
    )


@bp.route("/namechangeHKlisted.asp")
def namechange_hk_listed():
    """
    Name changes for HK-listed companies

    Shows all name changes for companies ever listed in Hong Kong
    """
    sort_param = request.args.get("sort", "datdn")

    # Sort order mapping
    sort_mappings = {
        "oldup": [("o_old", False), ("datechanged", False)],
        "olddn": [("o_old", True), ("datechanged", True)],
        "datup": [("datechanged", False), ("o_new", False)],
        "datdn": [("datechanged", True), ("o_new", False)],
        "newup": [("o_new", False), ("datechanged", True)],
        "newdn": [("o_new", True), ("datechanged", False)],
    }
    sort_spec = sort_mappings.get(sort_param, sort_mappings["datdn"])

    # Query name changes for listed companies
    sql = f"""
        SELECT o.personid,
               nc.datechanged,
               nc.oldname,
               nc.oldcname,
               o.name1,
               o.cname,
               {ordinal("nc.oldname", "o_old")},
               {ordinal("o.name1", "o_new")}
        FROM enigma.namechanges nc
        JOIN enigma.organisations o ON nc.personid = o.personid
        JOIN enigma.listedcoshkever l ON nc.personid = l.personid
        WHERE (nc.oldname IS NOT NULL OR nc.oldcname IS NOT NULL)
          AND ((nc.oldname <> o.name1 OR nc.oldname IS NULL)
               OR (nc.oldcname <> o.cname OR nc.oldcname IS NULL))
    """
    changes_data = sort_rows(
        precomputed("namechangehklisted", "all", ("enigma",),
                    lambda: execute_query(sql, timeout_s=30), module=__name__),
        sort_spec)

    return render_template(
        "dbpub/namechange_hk_listed.html",
        changes_data=changes_data,
        sort_param=sort_param,
    )


# Directors stats


@bp.route("/DirsPerListcoHKdstn.asp")
def dirs_per_listco_hk():
    """
    Distribution of directors per HK-listed company - port of DirsPerListcoHKdstn.asp
    Shows how many companies have 1, 2, 3... directors on their boards

    Query params:
    - d: snapshot date (defaults to today)

    Tables used: enigma.directorships, enigma.issue, enigma.stocklistings, enigma.people, enigma.positions
    """
    from flask import current_app
    from webbsite.asp_helpers import get_str

    d = get_str("d", str(date.today()))
    try:
        snapshot_date = date.fromisoformat(d)
    except ValueError:
        snapshot_date = date.today()

    snap_year = snapshot_date.year

    # Query distribution of directors per company - matches HKdirsDistnCos stored procedure
    distribution = []
    total_cos = 0
    try:
        # First get the total count of listed companies at the snapshot date
        total_cos_result = execute_query(
            """
            SELECT COUNT(DISTINCT i.issuer) AS cnt
            FROM enigma.issue i
            JOIN enigma.stocklistings sl ON i.id1 = sl.issueid
            WHERE sl.stockexid IN (1, 20)
              AND i.typeid NOT IN (1, 2, 40, 41, 46)
              AND (sl.firsttradedate IS NULL OR sl.firsttradedate <= %s)
              AND (sl.delistdate IS NULL OR sl.delistdate > %s)
        """,
            (snapshot_date, snapshot_date),
        )
        total_cos = total_cos_result[0]["cnt"] if total_cos_result else 0

        # Get distribution of directors per company
        distribution = execute_query(
            """
            WITH listed_issuers AS (
                SELECT DISTINCT i.issuer
                FROM enigma.issue i
                JOIN enigma.stocklistings sl ON i.id1 = sl.issueid
                WHERE sl.stockexid IN (1, 20)
                  AND i.typeid NOT IN (1, 2, 40, 41, 46)
                  AND (sl.firsttradedate IS NULL OR sl.firsttradedate <= %s)
                  AND (sl.delistdate IS NULL OR sl.delistdate > %s)
            ),
            company_director_counts AS (
                SELECT
                    li.issuer,
                    COUNT(DISTINCT d.director) AS numSeats,
                    SUM(CASE WHEN p.sex = 'F' THEN 1 ELSE 0 END) AS female,
                    AVG(p.yob) AS yob1
                FROM listed_issuers li
                JOIN enigma.directorships d ON li.issuer = d.company
                JOIN enigma.positions pos ON d.positionid = pos.positionid
                JOIN enigma.people p ON d.director = p.personid
                WHERE pos.rank = 1
                  AND (d.apptdate IS NULL OR d.apptdate <= %s)
                  AND (d.resdate IS NULL OR d.resdate > %s)
                GROUP BY li.issuer
            )
            SELECT
                numSeats,
                COUNT(issuer) AS numCos,
                SUM(female) AS femSeats,
                AVG(yob1) AS yob2
            FROM company_director_counts
            GROUP BY numSeats
            ORDER BY numSeats DESC
        """,
            (snapshot_date, snapshot_date, snapshot_date, snapshot_date),
            # Whole market: timed out once at 8 s under load (WEBBSITE-2T).
            timeout_s=25,
        )

    except Exception as ex:
        current_app.logger.error(
            f"Error querying dirs per listco distribution: {ex}", exc_info=True
        )

    return render_template(
        "dbpub/dirs_per_listco_hk.html",
        distribution=distribution,
        d=snapshot_date.isoformat(),
        snap_year=snap_year,
        total_cos=total_cos,
    )


@bp.route("/DirsHKDistnPeople.asp")
def dirs_hk_distn_people():
    """
    Distribution of people by number of HK-listed directorships
    Port of DirsHKDistnPeople.asp
    Query params: d (snapshot date)
    """
    from datetime import date
    from webbsite.asp_helpers import get_str, mobile

    # Get snapshot date with validation
    d_str = get_str("d", "")
    if d_str:
        try:
            d = date.fromisoformat(d_str)
            if d < date(1990, 1, 1):
                d = date(1990, 1, 1)
            elif d > date.today():
                d = date.today()
            d_str = d.isoformat()
        except ValueError:
            d = date.today()
            d_str = d.isoformat()
    else:
        d = date.today()
        d_str = d.isoformat()

    # Port of HKdirsDistnPpl stored procedure
    sql = """
        SELECT
            numSeats,
            COUNT(director) AS numPeople,
            SUM(CASE WHEN sex = 'F' THEN 1 ELSE 0 END) AS female
        FROM (
            SELECT
                director,
                COUNT(issuer) AS numSeats,
                sex
            FROM (
                SELECT DISTINCT issuer
                FROM enigma.issue
                JOIN enigma.stocklistings ON issue.id1 = stocklistings.issueid
                WHERE stockexid IN (1, 20)
                  AND typeid NOT IN (1, 2, 40, 41, 46)
                  AND (firsttradedate IS NULL OR firsttradedate <= %s)
                  AND (delistdate IS NULL OR delistdate > %s)
            ) AS t1
            JOIN enigma.directorships ON t1.issuer = directorships.company
            JOIN enigma.people ON directorships.director = people.personid
            JOIN enigma.positions ON directorships.positionid = positions.positionid
            WHERE positions.rank = 1
              AND (apptdate IS NULL OR apptdate <= %s)
              AND (resdate IS NULL OR resdate > %s)
            GROUP BY director, sex
        ) AS t3
        GROUP BY numSeats
        ORDER BY numSeats DESC
    """

    # Whole market: ~0.5 s with a warm buffer cache, but it hit the 8 s default
    # once when cold (WEBBSITE-47). Today's distribution (the default) is kept for
    # the day and warmed after a deploy (webbsite/warm.py); other dates are live.
    try:
        # Copy the rows: the cumulative columns below must not write into the
        # precomputed result shared between requests.
        distribution = [dict(row) for row in _today_or_live(
            "dirshkdistnpeople", d, lambda: execute_query(sql, (d_str,) * 4))]

        # Calculate cumulative values and statistics
        cum_seats = 0
        cum_female_seats = 0
        cum_people = 0
        cum_female = 0

        for row in distribution:
            num_seats = row["numseats"]
            num_people = row["numpeople"]
            female = row["female"]

            cum_seats += num_seats * num_people
            cum_female_seats += num_seats * female
            cum_people += num_people
            cum_female += female

            # Add cumulative values to row
            row["cum_seats"] = cum_seats
            row["cum_female_seats"] = cum_female_seats
            row["cum_people"] = cum_people
            row["cum_female"] = cum_female

        # Calculate statistics
        stats = {}
        if cum_people > 0:
            stats["avg_seats"] = cum_seats / cum_people
            stats["pct_female_dirs"] = (cum_female / cum_people) * 100
        else:
            stats["avg_seats"] = 0
            stats["pct_female_dirs"] = 0

        if cum_female > 0:
            stats["avg_female_seats"] = cum_female_seats / cum_female
        else:
            stats["avg_female_seats"] = 0

        if cum_seats > 0:
            stats["pct_female_seats"] = (cum_female_seats / cum_seats) * 100
        else:
            stats["pct_female_seats"] = 0

        return render_template(
            "dbpub/dirs_hk_distn_people.html",
            title=f"Distribution of HK-listed directorships per person at {d_str}",
            distribution=distribution,
            stats=stats,
            d=d_str,
            mobile_alert=mobile(3),
        )
    except Exception as e:
        current_app.logger.error(f"Error in dirs_hk_distn_people: {e}")
        abort(500)


@bp.route("/DirsHKAgeDistn.asp")
def dirs_hk_age_distn():
    """
    Distribution of HK-listed directors by age
    Port of DirsHKAgeDistn.asp
    Query params: d (snapshot date), sort
    """
    from datetime import date
    from webbsite.asp_helpers import get_str, mobile, sl

    # Get snapshot date with validation
    d_str = get_str("d", "")
    if d_str:
        try:
            d = date.fromisoformat(d_str)
            if d < date(1990, 1, 1):
                d = date(1990, 1, 1)
            elif d > date.today():
                d = date.today()
            d_str = d.isoformat()
        except ValueError:
            d = date.today()
            d_str = d.isoformat()
    else:
        d = date.today()
        d_str = d.isoformat()

    year_now = d.year

    # Get sort parameter
    sort_param = get_str("sort", "YOBup")
    order_by_map = {"YOBdn": [("yob", True)], "YOBup": [("yob", False)]}
    sort_spec = order_by_map.get(sort_param, order_by_map["YOBup"])

    # Port of HKdirsAgeDistn stored procedure
    sql = """
        SELECT
            YOB,
            COUNT(director) AS dirs,
            SUM(numCos) AS seats,
            SUM(CASE WHEN sex = 'F' THEN 1 ELSE 0 END) AS female,
            SUM(CASE WHEN sex = 'F' THEN numCos ELSE 0 END) AS femSeats
        FROM (
            SELECT
                director,
                COUNT(company) AS numCos,
                YOB,
                sex
            FROM (
                SELECT DISTINCT issuer
                FROM enigma.issue
                JOIN enigma.stocklistings ON issue.id1 = stocklistings.issueid
                WHERE stockexid IN (1, 20)
                  AND typeid NOT IN (1, 2, 40, 41, 46)
                  AND (firsttradedate IS NULL OR firsttradedate <= %s)
                  AND (delistdate IS NULL OR delistdate > %s)
            ) AS t1
            JOIN enigma.directorships ON t1.issuer = directorships.company
            JOIN enigma.people ON directorships.director = people.personid
            JOIN enigma.positions ON directorships.positionid = positions.positionid
            WHERE positions.rank = 1
              AND (apptdate IS NULL OR apptdate <= %s)
              AND (resdate IS NULL OR resdate > %s)
            GROUP BY director, YOB, sex
        ) AS t3
        GROUP BY YOB
    """

    try:
        # Sorted before the running totals below, which follow the row order.
        distribution = sort_rows(_today_or_live(
            "dirshkagedistn", d,
            lambda: execute_query(sql, (d_str,) * 4, timeout_s=30)), sort_spec)

        # Calculate cumulative values and age statistics
        cum_seats = 0
        cum_dirs = 0
        cum_female = 0
        cum_female_seats = 0
        total_age = 0
        female_age = 0
        unk_dirs = 0
        unk_female = 0

        for row in distribution:
            yob = row["yob"]
            seats = int(row["seats"])
            dirs = int(row["dirs"])
            female = int(row["female"])
            fem_seats = int(row["femseats"])

            if yob is None:
                row["age"] = "?"
                unk_dirs = dirs
                unk_female = female
            else:
                age = year_now - yob
                row["age"] = age
                total_age += dirs * age
                female_age += female * age

            cum_seats += seats
            cum_dirs += dirs
            cum_female += female
            cum_female_seats += fem_seats

            # Add cumulative values to row
            row["cum_dirs"] = cum_dirs
            row["cum_seats"] = cum_seats
            row["cum_female"] = cum_female
            row["cum_female_seats"] = cum_female_seats

        # Calculate summary statistics
        stats = {
            "cum_dirs": cum_dirs,
            "cum_seats": cum_seats,
            "cum_female": cum_female,
            "cum_female_seats": cum_female_seats,
            "male_dirs": cum_dirs - cum_female,
            "male_seats": cum_seats - cum_female_seats,
        }

        if cum_dirs > 0:
            stats["avg_seats_all"] = cum_seats / cum_dirs
        else:
            stats["avg_seats_all"] = 0

        if cum_dirs - cum_female > 0:
            stats["avg_seats_male"] = stats["male_seats"] / stats["male_dirs"]
        else:
            stats["avg_seats_male"] = 0

        if cum_female > 0:
            stats["avg_seats_female"] = cum_female_seats / cum_female
        else:
            stats["avg_seats_female"] = 0

        # Average age calculations (excluding unknowns)
        if cum_dirs - unk_dirs > 0:
            stats["avg_age_all"] = total_age / (cum_dirs - unk_dirs)
        else:
            stats["avg_age_all"] = 0

        if stats["male_dirs"] - unk_dirs + unk_female > 0:
            stats["avg_age_male"] = (total_age - female_age) / (
                stats["male_dirs"] - unk_dirs + unk_female
            )
        else:
            stats["avg_age_male"] = 0

        if cum_female - unk_female > 0:
            stats["avg_age_female"] = female_age / (cum_female - unk_female)
        else:
            stats["avg_age_female"] = 0

        # Build sort links
        base_url = f"/dbpub/DirsHKAgeDistn.asp?d={d_str}"
        sort_links = {
            "yob_age": sl(
                "Year<br>of<br>birth", "YOBup", "YOBdn", sort_param, base_url
            )
        }

        return render_template(
            "dbpub/dirs_hk_age_distn.html",
            title="Distribution of HK-listed directors by age",
            distribution=distribution,
            stats=stats,
            year_now=year_now,
            d=d_str,
            sort=sort_param,
            sort_links=sort_links,
            mobile_alert=mobile(3),
        )
    except Exception as e:
        current_app.logger.error(f"Error in dirs_hk_age_distn: {e}")
        abort(500)


@bp.route("/HKdirsTypeSex.asp")
def hk_dirs_type_sex():
    """
    HK-listed directorships by type and gender
    Port of HKdirsTypeSex.asp
    Query params: d (snapshot date)
    """
    from datetime import date
    from webbsite.asp_helpers import get_str

    # Get snapshot date with validation
    d_str = get_str("d", "")
    if d_str:
        try:
            d = date.fromisoformat(d_str)
            if d < date(1990, 1, 1):
                d = date(1990, 1, 1)
            elif d > date.today():
                d = date.today()
            d_str = d.isoformat()
        except ValueError:
            d = date.today()
            d_str = d.isoformat()
    else:
        d = date.today()
        d_str = d.isoformat()

    # Port of HKdirsTypeSex stored procedure
    sql = """
        SELECT
            sex,
            SUM(dirs) AS seats,
            SUM(NED) AS NEDs,
            SUM(INED) AS INEDs
        FROM (
            SELECT
                COUNT(director) AS dirs,
                issuer,
                sex,
                SUM(CASE WHEN status = 2 THEN 1 ELSE 0 END) AS NED,
                SUM(CASE WHEN status = 3 THEN 1 ELSE 0 END) AS INED
            FROM (
                SELECT DISTINCT issuer
                FROM enigma.issue
                JOIN enigma.stocklistings ON issue.id1 = stocklistings.issueid
                WHERE stockexid IN (1, 20)
                  AND typeid NOT IN (1, 2, 40, 41, 46)
                  AND (firsttradedate IS NULL OR firsttradedate <= %s)
                  AND (delistdate IS NULL OR delistdate > %s)
            ) AS t1
            JOIN enigma.directorships ON t1.issuer = directorships.company
            JOIN enigma.people ON directorships.director = people.personid
            JOIN enigma.positions ON directorships.positionid = positions.positionid
            JOIN enigma.status ON positions.status = status.statusid
            WHERE positions.rank = 1
              AND (apptdate IS NULL OR apptdate <= %s)
              AND (resdate IS NULL OR resdate > %s)
            GROUP BY issuer, sex
        ) AS t3
        GROUP BY sex
        ORDER BY sex
    """

    try:
        results = _today_or_live(
            "hkdirstypesex", d, lambda: execute_query(sql, (d_str,) * 4, timeout_s=30))

        # Organize results by sex
        data = {"F": {}, "M": {}, "U": {}}
        for row in results:
            sex = row["sex"] if row["sex"] else "U"
            data[sex] = {
                "seats": int(row["seats"]),
                "neds": int(row["neds"]),
                "ineds": int(row["ineds"]),
            }

        # Fill in missing sex categories with zeros
        for sex in ["F", "M", "U"]:
            if sex not in data or not data[sex]:
                data[sex] = {"seats": 0, "neds": 0, "ineds": 0}

        # Calculate EDs (Executive Directors)
        for sex in data:
            data[sex]["eds"] = (
                data[sex]["seats"] - data[sex]["neds"] - data[sex]["ineds"]
            )

        # Calculate totals
        totals = {
            "seats": sum(d["seats"] for d in data.values()),
            "eds": sum(d["eds"] for d in data.values()),
            "neds": sum(d["neds"] for d in data.values()),
            "ineds": sum(d["ineds"] for d in data.values()),
        }

        return render_template(
            "dbpub/hk_dirs_type_sex.html",
            title=f"HK-listed directorships by type and gender at {d_str}",
            data=data,
            totals=totals,
            d=d_str,
        )
    except Exception as e:
        current_app.logger.error(f"Error in hk_dirs_type_sex: {e}")
        abort(500)


# Pay stats


@bp.route("/pay.asp")
def pay():
    """
    Director remuneration details by company and year

    Query params:
    - p: organization personid
    - d: record date (financial year end)
    - sort: fee/sal/bon/ret/sha/tot/nam/pos

    Tables used: enigma.pay, enigma.people, enigma.directorships, enigma.documents
    """

    person_id = get_int("p", 0)
    d = get_date_or_default("d")
    sort_param = request.args.get("sort", "nam")

    # Get organization name
    org_name = ""
    if person_id:
        org_result = execute_query(
            """
            SELECT name1 FROM enigma.organisations WHERE personid = %s
        """,
            (person_id,),
        )
        if org_result:
            org_name = org_result[0]["name1"]

    # If no date provided or invalid, get latest pay record date
    found = False
    rep_url = ""
    if d and person_id:
        # Check if we have a pay record for this date
        doc_result = execute_query(
            """
            SELECT r.url, d.paypage
            FROM enigma.documents d
            JOIN enigma.repfilings r ON d.repid = r.id
            WHERE d.orgid = %s
              AND d.doctypeid = 0
              AND d.recorddate = %s
              AND d.pay
        """,
            (person_id, d),
        )
        if doc_result:
            rep_url = f"https://www.hkexnews.hk/listedco/listconews/{doc_result[0]['url']}#page={doc_result[0]['paypage']}"
            found = True

    if not found or not d:
        # Get most recent pay record date
        date_result = execute_query(
            """
            SELECT MAX(recorddate) AS d
            FROM enigma.documents
            WHERE doctypeid = 0 AND pay AND orgid = %s
        """,
            (person_id,),
        )
        if date_result and date_result[0]["d"]:
            d = str(date_result[0]["d"])
            found = True

    # Build order by
    sort_map = {
        "fee": "fees DESC, dirname",
        "sal": "salary DESC, dirname",
        "bon": "bonus DESC, dirname",
        "ret": "retire DESC, dirname",
        "sha": "share DESC, dirname",
        "tot": "total DESC, dirname",
        "pos": "posshort, dirname",
        "nam": "dirname",
    }
    ob = sort_map.get(sort_param, "dirname")

    # Query pay records
    pay_records = []
    if person_id and d and found:
        pay_records = execute_query(
            f"""
            SELECT
                pay.pplid,
                CONCAT_WS(' ', COALESCE(p.name1, ''), COALESCE(p.name2, '')) AS dirname,
                (SELECT pos.posshort
                 FROM enigma.directorships d
                 JOIN enigma.positions pos ON d.positionid = pos.positionid
                 WHERE d.director = pay.pplid
                   AND d.company = %s
                   AND pos.rank = pay.prank
                   AND (d.apptdate IS NULL OR d.apptdate <= pay.d)
                 ORDER BY d.apptdate DESC
                 LIMIT 1) AS posshort,
                pay.fees,
                pay.salary,
                pay.bonus,
                pay.retire,
                pay.share,
                pay.total,
                pay.prank,
                c.currency
            FROM enigma.pay pay
            JOIN enigma.people p ON pay.pplid = p.personid
            JOIN enigma.currencies c ON pay.currid = c.id
            WHERE pay.orgid = %s
              AND pay.d = %s
            ORDER BY c.currency, pay.prank, {ob}
        """,
            (person_id, person_id, d),
        )

    return render_template(
        "dbpub/pay.html",
        person_id=person_id,
        org_name=org_name,
        d=d,
        sort=sort_param,
        rep_url=rep_url,
        found=found,
        pay_records=pay_records,
    )


@bp.route("/payleague.asp")
def payleague():
    """
    HK-listed directors pay league table
    Shows director pay aggregated across all companies
    Query params: y (year), c (currency), i (INED only), s (exclude share-based), sort
    """
    from webbsite.asp_helpers import get_int, get_bool, get_str

    # Constants
    MAX_YEAR = 2024
    LIMIT = 1000

    # Parameters
    year = get_int("y", MAX_YEAR)
    if year < 2005:
        year = 2005
    elif year > MAX_YEAR:
        year = MAX_YEAR

    currency = get_int("c", 0)  # 0 = HKD
    ined_only = get_bool("i")  # Only INED positions
    exclude_share = get_bool("s")  # Exclude share-based pay from total
    sort_param = get_str("sort", "totdn")

    # Get available currencies
    curr_query = """
        SELECT DISTINCT curr1 as id, currency
        FROM enigma.currpair p
        JOIN enigma.currencies c ON p.curr1 = c.id
        UNION SELECT 18, 'MOP'
        UNION SELECT 0, 'HKD'
        ORDER BY currency
    """

    # Count companies with missing pay data
    todo_query = """
        SELECT COUNT(DISTINCT p.orgid)
        FROM enigma.pay p
        JOIN enigma.documents d ON p.orgid = d.orgid AND p.d = d.recorddate
        WHERE d.doctypeid = 0
          AND NOT d.pay
          AND EXTRACT(YEAR FROM p.d) = %s
    """

    # Sort mapping
    sort_map = {
        "feedn": [("fee", True), ("o_name", False)],
        "feeup": [("fee", False), ("o_name", False)],
        "saldn": [("sal", True), ("o_name", False)],
        "salup": [("sal", False), ("o_name", False)],
        "bondn": [("bon", True), ("o_name", False)],
        "bonup": [("bon", False), ("o_name", False)],
        "retdn": [("ret", True), ("o_name", False)],
        "retup": [("ret", False), ("o_name", False)],
        "shadn": [("sha", True), ("o_name", False)],
        "shaup": [("sha", False), ("o_name", False)],
        "totdn": [("tot", True), ("o_name", False)],
        "totup": [("tot", False), ("o_name", False)],
        "cntdn": [("c", True), ("o_name", False)],
        "cntup": [("c", False), ("o_name", False)],
    }
    sort_spec = sort_map.get(sort_param, sort_map["totdn"])

    # Total calculation - optionally exclude share-based
    total_calc = "total - COALESCE(share, 0)" if exclude_share else "total"

    # Build query
    if ined_only:
        # For INED only - need to check position status at time of pay record
        sql = f"""
            SELECT
                pplid,
                CONCAT(name1, COALESCE(', ' || name2, ''), COALESCE(' ' || cname, '')) as name,
                {ordinal("CONCAT(name1, COALESCE(', ' || name2, ''), COALESCE(' ' || cname, ''))", "o_name")},
                COALESCE(ROUND(SUM(f * fee)::numeric)::integer, 0) as fee,
                COALESCE(ROUND(SUM(f * sal)::numeric)::integer, 0) as sal,
                COALESCE(ROUND(SUM(f * bon)::numeric)::integer, 0) as bon,
                COALESCE(ROUND(SUM(f * ret)::numeric)::integer, 0) as ret,
                COALESCE(ROUND(SUM(f * sha)::numeric)::integer, 0) as sha,
                COALESCE(ROUND(SUM(f * tot)::numeric)::integer, 0) as tot,
                COUNT(*) as c
            FROM (
                SELECT
                    orgid, pplid, currid, p.d,
                    fees as fee, salary as sal, bonus as bon,
                    retire as ret, share as sha, {total_calc} as tot,
                    (
                        SELECT status
                        FROM enigma.directorships d
                        JOIN enigma.positions pn ON d.positionid = pn.positionid
                        WHERE d.director = p.pplid
                          AND d.company = p.orgid
                          AND pn.rank = 1
                          AND (d.apptdate IS NULL OR d.apptdate <= p.d)
                          AND (d.resdate IS NULL OR d.resdate > COALESCE(
                              (SELECT recorddate FROM enigma.documents
                               WHERE doctypeid = 0 AND orgid = p.orgid
                                 AND recorddate < p.d
                               ORDER BY recorddate DESC LIMIT 1),
                              p.d - INTERVAL '1 year'
                          ))
                        ORDER BY d.apptdate DESC LIMIT 1
                    ) as stat
                FROM enigma.pay p
                WHERE EXTRACT(YEAR FROM p.d) = %s AND p.prank = 1
            ) t
            JOIN enigma.documents d ON t.orgid = d.orgid
                AND d.doctypeid = 0
                AND t.d = d.recorddate
            JOIN enigma.payfx f ON t.d = f.d
                AND t.currid = f.repcurr
                AND f.dispcurr = %s
            JOIN enigma.people pl ON t.pplid = pl.personid
            WHERE stat = 3 AND d.pay
            GROUP BY pplid, name
        """
        params = (year, currency)
    else:
        # All directors
        sql = f"""
            SELECT
                pplid,
                CONCAT(name1, COALESCE(', ' || name2, ''), COALESCE(' ' || cname, '')) as name,
                {ordinal("CONCAT(name1, COALESCE(', ' || name2, ''), COALESCE(' ' || cname, ''))", "o_name")},
                COALESCE(ROUND(SUM(f * fees)::numeric)::integer, 0) as fee,
                COALESCE(ROUND(SUM(f * salary)::numeric)::integer, 0) as sal,
                COALESCE(ROUND(SUM(f * bonus)::numeric)::integer, 0) as bon,
                COALESCE(ROUND(SUM(f * retire)::numeric)::integer, 0) as ret,
                COALESCE(ROUND(SUM(f * share)::numeric)::integer, 0) as sha,
                COALESCE(ROUND(SUM(f * {total_calc})::numeric)::integer, 0) as tot,
                COUNT(*) as c
            FROM enigma.pay p
            JOIN enigma.documents d ON p.orgid = d.orgid
                AND d.doctypeid = 0
                AND p.d = d.recorddate
            JOIN enigma.payfx f ON p.d = f.d
                AND p.currid = f.repcurr
                AND f.dispcurr = %s
            JOIN enigma.people pl ON p.pplid = pl.personid
            WHERE EXTRACT(YEAR FROM p.d) = %s
              AND p.prank = 1
              AND d.pay
            GROUP BY pplid, name
        """
        params = (currency, year)

    # The whole year's league (no LIMIT), once per data version: sorting it
    # in Python and keeping the first LIMIT rows is what ORDER BY .. LIMIT
    # returned. Junk currencies (no rows anyway) are never saved.
    def compute():
        currencies = execute_query(curr_query)
        todo_count = execute_query(todo_query, (year,))
        return {"currencies": currencies,
                "todo": todo_count[0]["count"] if todo_count else 0,
                "rows": execute_query(sql, params, timeout_s=30)}

    try:
        variant = f"y{year}_c{currency}_i{int(ined_only)}_s{int(exclude_share)}"
        if 0 <= currency <= 99:
            data = precomputed("payleague", variant, ("enigma",), compute,
                               module=__name__, max_entries=400)
        else:
            data = compute()
        currencies, todo = data["currencies"], data["todo"]
        league = sort_rows(data["rows"], sort_spec)[:LIMIT]
    except Exception as ex:
        current_app.logger.error(f"Error in payleague.asp: {ex}", exc_info=True)
        currencies, todo, league = [], 0, []

    return render_template(
        "dbpub/payleague.html",
        year=year,
        currency=currency,
        currencies=currencies,
        ined_only=ined_only,
        exclude_share=exclude_share,
        sort=sort_param,
        league=league,
        todo=todo,
        max_year=MAX_YEAR,
    )


@bp.route("/payleagueorg.asp")
def payleague_org():
    """
    HK-listed board pay league table (by company)
    Shows total pay per company aggregated across all directors
    Query params: y (year), c (currency), i (INED only), s (exclude share-based), sort
    """
    from webbsite.asp_helpers import get_int, get_bool, get_str

    # Constants
    MAX_YEAR = 2024
    LIMIT = 10000

    # Parameters
    year = get_int("y", MAX_YEAR)
    if year < 2005:
        year = 2005
    elif year > MAX_YEAR:
        year = MAX_YEAR

    currency = get_int("c", 0)  # 0 = HKD
    ined_only = get_bool("i")  # Only INED positions
    exclude_share = get_bool("s")  # Exclude share-based pay from total
    sort_param = get_str("sort", "totdn")

    # Get available currencies
    curr_query = """
        SELECT DISTINCT curr1 as id, currency
        FROM enigma.currpair p
        JOIN enigma.currencies c ON p.curr1 = c.id
        UNION SELECT 18, 'MOP'
        UNION SELECT 0, 'HKD'
        ORDER BY currency
    """

    # Count companies with missing pay data
    todo_query = """
        SELECT COUNT(DISTINCT p.orgid)
        FROM enigma.pay p
        JOIN enigma.documents d ON p.orgid = d.orgid AND p.d = d.recorddate
        WHERE d.doctypeid = 0
          AND NOT d.pay
          AND EXTRACT(YEAR FROM p.d) = %s
    """

    # Sort mapping
    sort_map = {
        "feedn": [("fee", True), ("o_name", False)],
        "feeup": [("fee", False), ("o_name", False)],
        "saldn": [("sal", True), ("o_name", False)],
        "salup": [("sal", False), ("o_name", False)],
        "bondn": [("bon", True), ("o_name", False)],
        "bonup": [("bon", False), ("o_name", False)],
        "retdn": [("ret", True), ("o_name", False)],
        "retup": [("ret", False), ("o_name", False)],
        "shadn": [("sha", True), ("o_name", False)],
        "shaup": [("sha", False), ("o_name", False)],
        "totdn": [("tot", True), ("o_name", False)],
        "totup": [("tot", False), ("o_name", False)],
    }
    sort_spec = sort_map.get(sort_param, sort_map["totdn"])

    # Total calculation - optionally exclude share-based
    total_calc = "total - COALESCE(share, 0)" if exclude_share else "total"

    # Build query
    if ined_only:
        # For INED only - need to check position status at time of pay record
        sql = f"""
            SELECT
                t.orgid,
                name1 as name,
                {ordinal('name1', "o_name")},
                COALESCE(ROUND(SUM(f * fee)::numeric)::integer, 0) as fee,
                COALESCE(ROUND(SUM(f * sal)::numeric)::integer, 0) as sal,
                COALESCE(ROUND(SUM(f * bon)::numeric)::integer, 0) as bon,
                COALESCE(ROUND(SUM(f * ret)::numeric)::integer, 0) as ret,
                COALESCE(ROUND(SUM(f * sha)::numeric)::integer, 0) as sha,
                COALESCE(ROUND(SUM(f * tot)::numeric)::integer, 0) as tot,
                t.d
            FROM (
                SELECT
                    orgid, pplid, currid, p.d,
                    fees as fee, salary as sal, bonus as bon,
                    retire as ret, share as sha, {total_calc} as tot,
                    (
                        SELECT status
                        FROM enigma.directorships d
                        JOIN enigma.positions pn ON d.positionid = pn.positionid
                        WHERE d.director = p.pplid
                          AND d.company = p.orgid
                          AND pn.rank = 1
                          AND (d.apptdate IS NULL OR d.apptdate <= p.d)
                          AND (d.resdate IS NULL OR d.resdate > COALESCE(
                              (SELECT recorddate FROM enigma.documents
                               WHERE doctypeid = 0 AND orgid = p.orgid
                                 AND recorddate < p.d
                               ORDER BY recorddate DESC LIMIT 1),
                              p.d - INTERVAL '1 year'
                          ))
                        ORDER BY d.apptdate DESC LIMIT 1
                    ) as stat
                FROM enigma.pay p
                WHERE EXTRACT(YEAR FROM p.d) = %s AND p.prank = 1
            ) t
            JOIN enigma.documents d ON t.orgid = d.orgid
                AND d.doctypeid = 0
                AND t.d = d.recorddate
            JOIN enigma.payfx f ON t.d = f.d
                AND t.currid = f.repcurr
                AND f.dispcurr = %s
            JOIN enigma.organisations o ON t.orgid = o.personid
            WHERE stat = 3 AND d.pay
            GROUP BY t.orgid, name, t.d
        """
        params = (year, currency)
    else:
        # All directors
        sql = f"""
            SELECT
                p.orgid,
                name1 as name,
                {ordinal('name1', "o_name")},
                COALESCE(ROUND(SUM(f * fees)::numeric)::integer, 0) as fee,
                COALESCE(ROUND(SUM(f * salary)::numeric)::integer, 0) as sal,
                COALESCE(ROUND(SUM(f * bonus)::numeric)::integer, 0) as bon,
                COALESCE(ROUND(SUM(f * retire)::numeric)::integer, 0) as ret,
                COALESCE(ROUND(SUM(f * share)::numeric)::integer, 0) as sha,
                COALESCE(ROUND(SUM(f * {total_calc})::numeric)::integer, 0) as tot,
                p.d
            FROM enigma.pay p
            JOIN enigma.documents d ON p.orgid = d.orgid
                AND d.doctypeid = 0
                AND p.d = d.recorddate
            JOIN enigma.payfx f ON p.d = f.d
                AND p.currid = f.repcurr
                AND f.dispcurr = %s
            JOIN enigma.organisations o ON p.orgid = o.personid
            WHERE EXTRACT(YEAR FROM p.d) = %s
              AND p.prank = 1
              AND d.pay
            GROUP BY p.orgid, name, p.d
        """
        params = (currency, year)

    # The whole year's league (no LIMIT), once per data version: sorting it
    # in Python and keeping the first LIMIT rows is what ORDER BY .. LIMIT
    # returned. Junk currencies (no rows anyway) are never saved.
    def compute():
        currencies = execute_query(curr_query)
        todo_count = execute_query(todo_query, (year,))
        return {"currencies": currencies,
                "todo": todo_count[0]["count"] if todo_count else 0,
                "rows": execute_query(sql, params, timeout_s=30)}

    try:
        variant = f"y{year}_c{currency}_i{int(ined_only)}_s{int(exclude_share)}"
        if 0 <= currency <= 99:
            data = precomputed("payleagueorg", variant, ("enigma",), compute,
                               module=__name__, max_entries=400)
        else:
            data = compute()
        currencies, todo = data["currencies"], data["todo"]
        league = sort_rows(data["rows"], sort_spec)[:LIMIT]
    except Exception as ex:
        current_app.logger.error(f"Error in payleagueorg.asp: {ex}", exc_info=True)
        currencies, todo, league = [], 0, []

    return render_template(
        "dbpub/payleague_org.html",
        year=year,
        currency=currency,
        currencies=currencies,
        ined_only=ined_only,
        exclude_share=exclude_share,
        sort=sort_param,
        league=league,
        todo=todo,
        max_year=MAX_YEAR,
    )


# Public housing


@bp.route("/prhestates.asp")
def prh_estates():
    """
    Hong Kong public rental housing estates in a district
    Port of dbpub/prhestates.asp

    Query params:
    - dis: district ID (1-18, default=1)
    - sort: en/end/cn/cnd/tota/totad/a/ad/c/cd

    Tables used: enigma.prhestate, enigma.prhblock, enigma.prhflat, enigma.hkdistrict
    """
    from webbsite.asp_helpers import get_int
    from webbsite.db import execute_query
    from flask import render_template, request

    dis = get_int("dis", 1)
    if dis < 1 or dis > 18:
        dis = 1

    sort_param = request.args.get("sort", "en")

    # Map sort parameters to ORDER BY clauses
    order_by_map = {
        "en": "en",
        "end": "en DESC",
        "cn": "cn",
        "cnd": "cn DESC",
        "tota": "tota",
        "totad": "tota DESC",
        "a": "a",
        "ad": "a DESC",
        "c": "c, en",
        "cd": "c DESC, en",
    }
    order_by = order_by_map.get(sort_param, "en")

    # Get district name
    district_info = execute_query(
        """
        SELECT CONCAT(en, ' ', cn) as name FROM enigma.hkdistrict WHERE id = %s
    """,
        (dis,),
    )
    dis_name = district_info[0]["name"] if district_info else ""

    # Query estates in district with aggregated flat data
    estates = execute_query(
        f"""
        SELECT
            e.id,
            e.en,
            e.cn,
            COUNT(*) as c,
            SUM(f.area) as tota,
            CASE WHEN COUNT(*) > 0 THEN SUM(f.area) / COUNT(*) ELSE 0 END as a,
            SUM(f.elevator::int) as elev,
            e.latitude,
            e.longitude
        FROM enigma.prhflat f
        JOIN enigma.prhblock b ON f.blockid = b.id
        JOIN enigma.prhestate e ON b.estateid = e.id
        WHERE e.district = %s
          AND f.lastseen >= (SELECT DATE(MAX(lastseen)) FROM enigma.prhflat)
        GROUP BY e.id, e.en, e.cn, e.latitude, e.longitude
        ORDER BY {order_by}
    """,
        (dis,),
    )

    return render_template(
        "dbpub/prh_estates.html",
        dis=dis,
        dis_name=dis_name,
        sort_param=sort_param,
        estates=estates,
    )


@bp.route("/prhblocks.asp")
def prh_blocks():
    """
    Hong Kong public rental housing blocks in an estate
    Port of dbpub/prhblocks.asp

    Query params:
    - e: estate ID (required)
    - sort: en/end/cn/cnd/tota/totad/a/ad/c/cd

    Tables used: enigma.prhblock, enigma.prhestate, enigma.prhflat, enigma.hkdistrict
    """
    from webbsite.asp_helpers import get_int
    from webbsite.db import execute_query
    from flask import render_template, request

    estate_id = get_int("e", 1)
    sort_param = request.args.get("sort", "en")

    # Map sort parameters to ORDER BY clauses
    order_by_map = {
        "en": "en",
        "end": "en DESC",
        "cn": "cn",
        "cnd": "cn DESC",
        "tota": "tota",
        "totad": "tota DESC",
        "a": "a",
        "ad": "a DESC",
        "c": "c, en",
        "cd": "c DESC, en",
    }
    order_by = order_by_map.get(sort_param, "en")

    # Get estate and district info
    estate_info = execute_query(
        """
        SELECT
            d.id as dis,
            CONCAT(e.en, ' ', e.cn) as est_name,
            CONCAT(d.en, ' ', d.cn) as dis_name,
            e.latitude,
            e.longitude
        FROM enigma.prhestate e
        JOIN enigma.hkdistrict d ON e.district = d.id
        WHERE e.id = %s
    """,
        (estate_id,),
    )

    if estate_info:
        dis = estate_info[0]["dis"]
        est_name = estate_info[0]["est_name"]
        dis_name = estate_info[0]["dis_name"]
        coords = f"{estate_info[0]['latitude']},{estate_info[0]['longitude']}"
    else:
        dis = 1
        est_name = ""
        dis_name = ""
        coords = ""

    # Query blocks in estate with aggregated flat data
    blocks = execute_query(
        f"""
        SELECT
            b.id,
            b.en,
            b.cn,
            COUNT(*) as c,
            SUM(f.area) as tota,
            CASE WHEN COUNT(*) > 0 THEN SUM(f.area) / COUNT(*) ELSE 0 END as a,
            SUM(f.elevator::int) as elev
        FROM enigma.prhflat f
        JOIN enigma.prhblock b ON f.blockid = b.id
        WHERE b.estateid = %s
          AND f.lastseen >= (SELECT DATE(MAX(lastseen)) FROM enigma.prhflat)
        GROUP BY b.id, b.en, b.cn
        ORDER BY {order_by}
    """,
        (estate_id,),
    )

    return render_template(
        "dbpub/prh_blocks.html",
        estate_id=estate_id,
        dis=dis,
        est_name=est_name,
        dis_name=dis_name,
        coords=coords,
        sort_param=sort_param,
        blocks=blocks,
    )


@bp.route("/prhfloors.asp")
def prh_floors():
    """
    Hong Kong public rental housing floors in a block
    Port of dbpub/prhfloors.asp

    Query params:
    - b: block ID (required)
    - sort: en/end/tota/totad/a/ad/c/cd

    Tables used: enigma.prhflat, enigma.prhblock, enigma.prhestate, enigma.hkdistrict
    """
    from webbsite.asp_helpers import get_int
    from webbsite.db import execute_query
    from flask import render_template, request

    block_id = get_int("b", 1)
    sort_param = request.args.get("sort", "en")

    # Map sort parameters to ORDER BY clauses
    order_by_map = {
        "en": "floor",
        "end": "floor DESC",
        "tota": "tota",
        "totad": "tota DESC",
        "a": "a",
        "ad": "a DESC",
        "c": "c, floor",
        "cd": "c DESC, floor DESC",
    }
    order_by = order_by_map.get(sort_param, "floor DESC")

    # Get block, estate and district info
    block_info = execute_query(
        """
        SELECT
            CONCAT(b.en, ' ', b.cn) as block_name,
            e.id as eid,
            CONCAT(e.en, ' ', e.cn) as est_name,
            d.id as dis,
            CONCAT(d.en, ' ', d.cn) as dis_name,
            e.latitude,
            e.longitude
        FROM enigma.prhblock b
        JOIN enigma.prhestate e ON b.estateid = e.id
        JOIN enigma.hkdistrict d ON e.district = d.id
        WHERE b.id = %s
    """,
        (block_id,),
    )

    if block_info:
        block_name = block_info[0]["block_name"]
        eid = block_info[0]["eid"]
        est_name = block_info[0]["est_name"]
        dis = block_info[0]["dis"]
        dis_name = block_info[0]["dis_name"]
        coords = f"{block_info[0]['latitude']},{block_info[0]['longitude']}"
    else:
        block_name = est_name = dis_name = coords = ""
        eid = dis = 1

    # Query floors in block with aggregated flat data
    floors = execute_query(
        f"""
        SELECT
            floor,
            COUNT(*) as c,
            SUM(area) as tota,
            CASE WHEN COUNT(*) > 0 THEN SUM(area) / COUNT(*) ELSE 0 END as a,
            SUM(elevator::int) as elev
        FROM enigma.prhflat
        WHERE blockid = %s
          AND lastseen >= (SELECT DATE(MAX(lastseen)) FROM enigma.prhflat)
        GROUP BY floor
        ORDER BY {order_by}
    """,
        (block_id,),
    )

    return render_template(
        "dbpub/prh_floors.html",
        block_id=block_id,
        block_name=block_name,
        eid=eid,
        est_name=est_name,
        dis=dis,
        dis_name=dis_name,
        coords=coords,
        sort_param=sort_param,
        floors=floors,
    )


@bp.route("/prhunits.asp")
def prh_units():
    """
    Hong Kong public rental housing flats on a floor
    Port of dbpub/prhunits.asp

    Query params:
    - b: block ID (required)
    - f: floor (required)
    - sort: en/end/a/ad/el/eln

    Tables used: enigma.prhflat, enigma.prhblock, enigma.prhestate, enigma.hkdistrict
    """
    from webbsite.asp_helpers import get_int
    from webbsite.db import execute_query
    from flask import render_template, request

    block_id = get_int("b", 1)
    floor = request.args.get("f", "")[:6]  # Limit length to avoid injection
    sort_param = request.args.get("sort", "en")

    # Get default floor if not specified
    if not floor:
        floor_result = execute_query(
            """
            SELECT floor FROM enigma.prhflat
            WHERE blockid = %s
            ORDER BY floor
            LIMIT 1
        """,
            (block_id,),
        )
        if floor_result:
            floor = floor_result[0]["floor"]

    # Map sort parameters to ORDER BY clauses
    order_by_map = {
        "en": "flat",
        "end": "flat DESC",
        "a": "area, flat",
        "ad": "area DESC, flat",
        "el": "elevator, flat DESC",
        "eln": "elevator DESC, flat",
    }
    order_by = order_by_map.get(sort_param, "flat")

    # Get block, estate and district info
    block_info = execute_query(
        """
        SELECT
            CONCAT(b.en, ' ', b.cn) as block_name,
            e.id as eid,
            CONCAT(e.en, ' ', e.cn) as est_name,
            d.id as dis,
            CONCAT(d.en, ' ', d.cn) as dis_name,
            e.latitude,
            e.longitude
        FROM enigma.prhblock b
        JOIN enigma.prhestate e ON b.estateid = e.id
        JOIN enigma.hkdistrict d ON e.district = d.id
        WHERE b.id = %s
    """,
        (block_id,),
    )

    if block_info:
        block_name = block_info[0]["block_name"]
        eid = block_info[0]["eid"]
        est_name = block_info[0]["est_name"]
        dis = block_info[0]["dis"]
        dis_name = block_info[0]["dis_name"]
        coords = f"{block_info[0]['latitude']},{block_info[0]['longitude']}"
    else:
        block_name = est_name = dis_name = coords = ""
        eid = dis = 1

    # Query flats on floor
    flats = execute_query(
        f"""
        SELECT flat, area, elevator
        FROM enigma.prhflat
        WHERE blockid = %s
          AND floor = %s
          AND lastseen >= (SELECT DATE(MAX(lastseen)) FROM enigma.prhflat)
        ORDER BY {order_by}
    """,
        (block_id, floor),
    )

    return render_template(
        "dbpub/prh_units.html",
        block_id=block_id,
        block_name=block_name,
        floor=floor,
        eid=eid,
        est_name=est_name,
        dis=dis,
        dis_name=dis_name,
        coords=coords,
        sort_param=sort_param,
        flats=flats,
    )


# Government accounts


@bp.route("/govac.asp")
def govac():
    """Government accounts explorer (actuals) - hierarchical budget data with drill-down."""
    return _gov_explorer(get_int("i", 1251), get_int("t", 0), get_bool("g"), "act", "govac.asp")


@bp.route("/govest.asp")
def govest():
    """Government revenue/expenditure ESTIMATES explorer - port of govest.asp.
    Identical to govac() but sums the est (estimate) column; drill-downs stay on govest."""
    return _gov_explorer(get_int("i", 1251), get_int("t", 0), get_bool("g"), "est", "govest.asp")


def _gov_explorer(i, t, g, value_col, self_route):
    """Shared hierarchical government-accounts explorer for govac.asp / govest.asp.

    i=govitem ID (default Consolidated Accounts), t=tree, g=as % of GDP.
    value_col 'act' (govac) or 'est' (govest); self_route is the drill-down target.
    """

    # Get current item details
    item_query = """
        SELECT
            g.id,
            COALESCE(a.parentid, g.parentid) as parentid,
            COALESCE(a.txt, g.txt) as txt,
            g.txt as origtxt,
            g.firstd,
            g.head,
            g.rev,
            g.approved,
            g.h3
        FROM enigma.govitems g
        LEFT JOIN enigma.govadopt a ON g.id = a.govitem AND a.tree = %s
        WHERE g.id = %s
    """
    item_rows = execute_query(item_query, (t, i))

    if not item_rows:
        return "Item not found", 404

    item = item_rows[0]
    parent_id = item["parentid"]
    title = item["txt"]
    first_d = item["firstd"]
    head = item["head"]
    origtxt = item["origtxt"]
    approved = item["approved"]
    h3 = item["h3"]
    neg = 1 if item["rev"] else -1  # Revenue is positive, expenditure is negative

    # Build breadcrumbs by traversing up the parent chain
    breadcrumbs = []
    current_parent = parent_id
    while current_parent is not None:
        parent_rows = execute_query(
            """
            SELECT
                COALESCE(a.parentid, g.parentid) as p,
                COALESCE(a.txt, g.txt) as txt
            FROM enigma.govitems g
            LEFT JOIN enigma.govadopt a ON g.id = a.govitem AND a.tree = %s
            WHERE g.id = %s
        """,
            (t, current_parent),
        )

        if parent_rows:
            parent = parent_rows[0]
            breadcrumbs.insert(0, {"id": current_parent, "txt": parent["txt"]})
            current_parent = parent["p"]
        else:
            break

    # Get all fiscal periods (annual data only)
    periods_query = """
        SELECT DISTINCT d::text as d
        FROM enigma.govac
        WHERE ann = true AND act > 0 AND d >= %s
        ORDER BY d
    """
    periods_rows = execute_query(periods_query, (first_d,))
    periods = [row["d"] for row in periods_rows]
    num_periods = len(periods)

    if num_periods == 0:
        return "No data available for this item", 404

    # Get child items (or siblings if this item has no children)
    # Exclude transfers to funds and reimbursements (matches ASP line 98)
    where_clause = " WHERE NOT g.transfer AND NOT g.reimb "

    items_query = (
        """
        SELECT
            g.id,
            COALESCE(a.txt, g.txt) as txt,
            g.head,
            COALESCE(COALESCE(a.short, a.txt), COALESCE(g.short, g.txt)) as short,
            g.rev
        FROM enigma.govitems g
        LEFT JOIN enigma.govadopt a ON g.id = a.govitem AND a.tree = %s
        """
        + where_clause
        + """
        AND COALESCE(a.parentid, g.parentid) = %s
        ORDER BY COALESCE(a.priority, g.priority) DESC, txt
    """
    )
    items_rows = execute_query(items_query, (t, i))

    links = True  # Show drill-down links
    graph_title = title

    if not items_rows:
        # No breakdown - show this item as a sibling view
        links = False
        if parent_id:
            graph_title_rows = execute_query(
                "SELECT txt FROM enigma.govitems WHERE id = %s", (parent_id,)
            )
            if graph_title_rows:
                graph_title = graph_title_rows[0]["txt"]

        items_rows = execute_query(items_query, (t, i))
        if not items_rows:
            # Still no items, use current item
            items_rows = [item]

    items, results, totals = govac_table(
        i, items_rows, periods, where_clause, t, neg, value_col
    )
    num_items = len(items)

    # Divide by GDP if requested
    y_title = "HK$000"
    y_round = 0
    if g:
        gdp_query = """
            SELECT d::text as d, act
            FROM enigma.govac
            WHERE govitem = 6060 AND d >= %s
            ORDER BY d
        """
        gdp_rows = execute_query(gdp_query, (periods[0],))
        gdp_data = {row["d"]: row["act"] for row in gdp_rows}

        # Divide all values by GDP
        for period_idx, period in enumerate(periods):
            if period in gdp_data and gdp_data[period] > 0:
                gdp_val = gdp_data[period]
                for item_idx in range(num_items):
                    results[period_idx][item_idx] = results[period_idx][item_idx] / (
                        10 * gdp_val
                    )
                totals[period_idx] = totals[period_idx] / (10 * gdp_val)

        y_title = "% of GDP"
        y_round = 3

    # Prepare data for template
    # Transpose results for easier template access: results_t[item][period]
    results_transposed = [
        [results[p][i] for p in range(num_periods)] for i in range(num_items)
    ]

    return render_template(
        "dbpub/govac.html",
        i=i,
        t=t,
        g=g,
        self_route=self_route,
        title=title,
        breadcrumbs=breadcrumbs,
        graph_title=graph_title,
        periods=periods,
        items=items,
        results=results,  # [period][item]
        results_t=results_transposed,  # [item][period] for join_row
        totals=totals,
        num_periods=num_periods,
        num_items=num_items,
        y_title=y_title,
        y_round=y_round,
        links=links,
        approved=approved,
        h3=h3,
    )


def govac_table(i, items, periods, where_clause, tree_id, neg, value_col="act"):
    """The breakdown of item i, as govac.asp and govacCSV.asp both built it.

    items are the columns (i's children, or i itself when it has none).
    Returns (items, results[period][item], totals[period]). Where i's own
    value in a period differs from its columns' sum, an "Others/no breakdown"
    column carries the difference and the total is i's own value.
    """
    sums = [
        get_govac_sum(it["id"], it["head"], periods, where_clause, tree_id, neg, value_col)
        for it in items
    ]
    results = [[s.get(p, 0) for s in sums] for p in periods]
    direct = get_govac_sum(i, False, periods, where_clause, tree_id, neg, value_col)
    col_sums = [sum(row) for row in results]
    others = [
        direct[p] - total if direct[p] != 0 and direct[p] != total else 0
        for p, total in zip(periods, col_sums)
    ]
    totals = [direct[p] or total for p, total in zip(periods, col_sums)]
    if not any(others):
        return list(items), results, totals
    others_item = {
        "id": i,
        "txt": "Others/no breakdown",
        "short": "Others/no breakdown",
        "head": False,
        "rev": items[-1]["rev"] if items else False,
    }
    return (
        [*items, others_item],
        [[*row, o] for row, o in zip(results, others)],
        totals,
    )


def get_govac_sum(item_id, is_head, periods, where_clause, tree_id, neg, value_col="act"):
    """
    Recursively sum government account values for an item across periods.
    Returns dict: {period: value}. value_col selects 'act' (actuals, govac.asp)
    or 'est' (estimates, govest.asp); it is a controlled literal, not user input.
    """
    result = {period: 0 for period in periods}

    if is_head:
        # Sum all non-head children
        non_head_query = (
            f"""
            SELECT d::text as d, SUM({value_col} * CASE WHEN g.rev THEN 1 ELSE -1 END) as act
            FROM enigma.govac
            JOIN enigma.govitems g ON govitem = g.id
            LEFT JOIN enigma.govadopt a ON g.id = a.govitem AND a.tree = %s
            """
            + where_clause
            + """
            AND NOT g.head
            AND COALESCE(a.parentid, g.parentid) = %s
            GROUP BY d
            ORDER BY d
        """
        )
        rows = execute_query(non_head_query, (tree_id, item_id))

        for row in rows:
            period = row["d"]
            if period in result:
                result[period] += int(row["act"]) * neg

        # Recursively sum head children
        head_children_query = (
            """
            SELECT g.id
            FROM enigma.govitems g
            LEFT JOIN enigma.govadopt a ON g.id = a.govitem AND a.tree = %s
            """
            + where_clause
            + """
            AND g.head
            AND COALESCE(a.parentid, g.parentid) = %s
        """
        )
        head_children = execute_query(head_children_query, (tree_id, item_id))

        for child in head_children:
            child_data = get_govac_sum(
                child["id"], True, periods, where_clause, tree_id, neg, value_col
            )
            for period in periods:
                result[period] += child_data.get(period, 0)

        # Also check for direct values on this head item
        # Note: Do NOT apply where_clause filter here (no transfer/reimb check)
        # This matches ASP line 42 which only checks "WHERE govitem=..."
        direct_query = f"""
            SELECT d::text as d, {value_col} * CASE WHEN rev THEN 1 ELSE -1 END as act
            FROM enigma.govac
            JOIN enigma.govitems ON govitem = id
            WHERE govitem = %s
            ORDER BY d
        """
        direct_rows = execute_query(direct_query, (item_id,))

        for row in direct_rows:
            period = row["d"]
            if period in result:
                result[period] = int(row["act"]) * neg

    else:
        # Not a head - get direct values only
        direct_query = (
            f"""
            SELECT d::text as d, {value_col} * CASE WHEN g.rev THEN 1 ELSE -1 END as act
            FROM enigma.govac
            JOIN enigma.govitems g ON govitem = g.id
            """
            + where_clause
            + """
            AND govitem = %s
            ORDER BY d
        """
        )
        rows = execute_query(direct_query, (item_id,))

        for row in rows:
            period = row["d"]
            if period in result:
                result[period] = int(row["act"]) * neg

    return result


@bp.route("/govacCSV.asp")
def govac_csv():
    """Government accounts CSV export"""
    # Parameters (same as main govac route)
    i = get_int("i", 1251)
    t = get_int("t", 0)

    # Get current item details
    item_rows = execute_query(
        """
        SELECT
            g.id,
            COALESCE(a.parentid, g.parentid) as parentid,
            COALESCE(a.txt, g.txt) as txt,
            g.firstd,
            g.head,
            g.rev
        FROM enigma.govitems g
        LEFT JOIN enigma.govadopt a ON g.id = a.govitem AND a.tree = %s
        WHERE g.id = %s
    """,
        (t, i),
    )

    if not item_rows:
        return "Item not found", 404

    item = item_rows[0]
    title = item["txt"]
    first_d = item["firstd"]
    neg = 1 if item["rev"] else -1

    # Get periods
    periods_rows = execute_query(
        """
        SELECT DISTINCT d::text as d
        FROM enigma.govac
        WHERE ann = true AND act > 0 AND d >= %s
        ORDER BY d
    """,
        (first_d,),
    )
    periods = [row["d"] for row in periods_rows]

    if not periods:
        return "No data available", 404

    # Get child items
    # Exclude transfers to funds and reimbursements (matches ASP line 98)
    where_clause = " WHERE NOT g.transfer AND NOT g.reimb "
    items_rows = execute_query(
        """
        SELECT
            g.id,
            COALESCE(a.txt, g.txt) as txt,
            g.head,
            g.rev
        FROM enigma.govitems g
        LEFT JOIN enigma.govadopt a ON g.id = a.govitem AND a.tree = %s
        """
        + where_clause
        + """
        AND COALESCE(a.parentid, g.parentid) = %s
        ORDER BY COALESCE(a.priority, g.priority) DESC, txt
    """,
        (t, i),
    )

    graph_title = title
    if not items_rows:
        # No children, show just this item (so its row must select id and head),
        # titled by its parent as the ASP's graphTitle was
        items_rows = [item]
        parent = execute_query(
            "SELECT txt FROM enigma.govitems WHERE id = %s", (item["parentid"],)
        )
        if parent:
            graph_title = parent[0]["txt"]

    items, results, totals = govac_table(i, items_rows, periods, where_clause, t, neg)

    # One row per item across the periods, then a Total row when there is more
    # than one, as the ASP wrote it; csv quotes names (the ASP's \" escaping
    # was not RFC 4180, so a name with a quote broke the file for Excel).
    output = io.StringIO()
    writer = csvlib.writer(output, lineterminator="\r\n")
    writer.writerow(["Year ended", *periods])
    for item_idx, it in enumerate(items):
        writer.writerow([it["txt"], *(row[item_idx] for row in results)])
    if len(items) > 1:
        writer.writerow(["Total", *totals])

    return Response(
        output.getvalue(),
        mimetype="text/csv",
        headers={
            "Content-Disposition": "attachment; filename*=UTF-8''"
            + url_quote(f"{graph_title}.csv", safe="")
        },
    )


@bp.route("/govacNotes.asp")
def govac_notes():
    """Government accounts notes"""
    return render_template("dbpub/govac_notes.html")


@bp.route("/govacsearch.asp", methods=["GET", "POST"])
def govac_search():
    """Government accounts search - search govitems by text"""
    from webbsite.asp_helpers import make_select
    from flask import request

    # Get search parameters (check both GET and POST like ASP Request())
    n = request.values.get("n", "")  # search term
    st = request.values.get(
        "st", "a"
    )  # search type: 'a' = any match (full-text), 'l' = left match (LIKE)

    # Sanitize search term (replace "Hong Kong" with "HK" case-insensitive)
    n = re.sub(r"\bHong Kong\b", "HK", n, flags=re.IGNORECASE)
    n = n.strip()

    title = "Search the HKSAR Government accounts"
    limit = 50
    matches = []

    if n:
        # Build search query based on search type
        if st == "a":
            # Full-text search. plainto_tsquery parses arbitrary user text into
            # an AND query (bound param), so punctuation/operators can't break it.
            if n.split():
                sql = """
                    SELECT id, txt, parentid
                    FROM enigma.govitems
                    WHERE to_tsvector('simple', txt) @@ plainto_tsquery('simple', %s)
                    ORDER BY txt
                    LIMIT %s
                """
                results = execute_query(sql, (n, limit))
        else:
            # Left match using LIKE
            sql = """
                SELECT id, txt, parentid
                FROM enigma.govitems
                WHERE txt LIKE %s
                ORDER BY txt
                LIMIT %s
            """
            results = execute_query(sql, (n + "%", limit))

        # For each result, build breadcrumb trail up to root (1251)
        for row in results:
            item_id = row["id"]
            item_txt = row["txt"]
            parent_id = row["parentid"]

            # Build breadcrumb trail
            trail = [{"id": item_id, "txt": item_txt, "indent": 0}]

            # Traverse up the parent chain
            current_id = item_id
            current_parent = parent_id
            indent = 1

            while current_parent is not None and current_id != 1251:
                parent_row = execute_query(
                    """
                    SELECT id, txt, parentid
                    FROM enigma.govitems
                    WHERE id = %s
                """,
                    (current_parent,),
                )

                if parent_row:
                    trail.append(
                        {
                            "id": current_parent,
                            "txt": parent_row[0]["txt"],
                            "indent": indent,
                        }
                    )
                    current_id = current_parent
                    current_parent = parent_row[0]["parentid"]
                    indent += 1
                else:
                    break

            matches.append(trail)

    return render_template(
        "dbpub/govacsearch.html",
        title=title,
        n=n,
        st=st,
        matches=matches,
        limit=limit,
        make_select=make_select,
    )


# Overlap analysis


@bp.route("/overlap.asp")
def overlap():
    """
    Director overlap between companies - shows organizations that share directors

    Query params:
    - p: organization personid
    - d: date for overlap analysis (default: today)
    - sort: nam=by name, cnt=by overlap count

    Tables used: enigma.directorships, enigma.organisations, enigma.stockListings
    """
    from datetime import date as dt

    person_id = get_int("p", 0)
    d = get_date_or_default("d", str(dt.today()))
    sort_param = request.args.get("sort", "cnt")

    # Get organization name
    org_name = ""
    if person_id:
        org_result = execute_query(
            """
            SELECT name1 FROM enigma.organisations WHERE personid = %s
        """,
            (person_id,),
        )
        if org_result:
            org_name = org_result[0]["name1"]

    # Build order by
    if sort_param == "nam":
        order_by = "o.name1"
    else:
        order_by = "cd DESC, o.name1"

    # Find overlapping organizations
    overlaps = []
    if person_id:
        overlaps = execute_query(
            f"""
            SELECT t.company AS orgid,
                   COUNT(t.director) AS cd,
                   o.name1,
                   sl.stockexid
            FROM (
                SELECT DISTINCT d2.company, d2.director
                FROM enigma.directorships d1
                JOIN enigma.directorships d2 ON d1.director = d2.director
                WHERE d2.company <> %s
                  AND d1.company = %s
                  AND (d1.resdate IS NULL OR d1.resdate > %s)
                  AND (d2.resdate IS NULL OR d2.resdate > %s)
                  AND (d1.apptdate IS NULL OR d1.apptdate <= %s)
                  AND (d2.apptdate IS NULL OR d2.apptdate <= %s)
            ) t
            JOIN enigma.organisations o ON t.company = o.personid
            LEFT JOIN LATERAL (
                SELECT sl.stockexid
                FROM enigma.stocklistings sl
                JOIN enigma.issue iss ON sl.issueid = iss.id1
                WHERE iss.issuer = o.personid
                  AND (sl.firsttradedate IS NULL OR sl.firsttradedate <= %s)
                  AND (sl.delistdate IS NULL OR sl.delistdate > %s)
                LIMIT 1
            ) sl ON TRUE
            GROUP BY t.company, o.name1, sl.stockexid
            ORDER BY {order_by}
        """,
            (person_id, person_id, d, d, d, d, d, d),
        )

    return render_template(
        "dbpub/overlap.html",
        person_id=person_id,
        org_name=org_name,
        d=d,
        sort=sort_param,
        overlaps=overlaps,
    )


# Outstanding shares


@bp.route("/outstanding.asp")
def outstanding():
    """
    Outstanding shares history with market capitalization

    Query params:
    - i: issueID (via findStock from sc stock code)
    - sc: stock code

    Tables used: enigma.issuedshares, ccass.quotes, enigma.splitpends
    """
    issue_id = get_int("i", 0)
    stock_code = request.args.get("sc", "")

    # Resolve stock code to issueID if provided
    if stock_code and not issue_id:
        result = execute_query(
            """
            SELECT issueid FROM enigma.stockListings
            WHERE stockCode = %s
            ORDER BY FirstTradeDate DESC LIMIT 1
        """,
            (stock_code,),
        )
        if result:
            issue_id = result[0]["issueid"]

    # Get company name
    company_name = ""
    if issue_id:
        org_result = execute_query(
            """
            SELECT o.name1
            FROM enigma.issue i
            JOIN enigma.organisations o ON i.issuer = o.personid
            WHERE i.ID1 = %s
        """,
            (issue_id,),
        )
        if org_result:
            company_name = org_result[0]["name1"]

    # Query outstanding shares history with market cap
    history = []
    if issue_id:
        history = execute_query(
            """
            SELECT
                iss.atDate,
                iss.outstanding,
                (SELECT MAX(q.atDate)
                 FROM ccass.quotes q
                 WHERE q.issueid = %s AND q.atDate <= iss.atDate) AS maxDate,
                (SELECT q.closing
                 FROM ccass.quotes q
                 WHERE q.issueid = %s AND q.atDate <= iss.atDate
                 ORDER BY q.atDate DESC LIMIT 1) AS closing,
                -- enigma.splitpends (pending, not-yet-effective splits) is a
                -- master-only working table, never part of the public archive,
                -- so there are no pending splits here: pendsh is always 0.
                0 AS pendsh
            FROM enigma.issuedshares iss
            WHERE iss.issueid = %s
            ORDER BY iss.atDate DESC
        """,
            (issue_id, issue_id, issue_id),
        )

    return render_template(
        "dbpub/outstanding.html",
        issue_id=issue_id,
        stock_code=stock_code,
        company_name=company_name,
        history=history,
    )


# CSV exports


@bp.route("/CSV.asp")
def csv():
    """
    Generic CSV export utility
    Port of dbpub/CSV.asp

    Query params:
    - t: table name to export (airlines, airports, destor, flights, hkpx, hkpxtypes,
         hkports, qt, qtcentres, vax, jails, jailtypes, prisoners, vaxcohorts)

    Tables used: various enigma schema tables for COVID/transport data
    """
    table = request.args.get("t", "")

    # Whitelist of allowed tables and queries. Whole tables, as the ASP wrote
    # them: a LIMIT here silently truncated the file.
    whole = ("airlines", "airports", "destor", "flights", "hkpx", "hkpxtypes",
             "hkports", "qt", "qtcentres", "vax", "jails", "jailtypes",
             "prisoners", "prisorigin")
    valid_exports = {
        **{name: f"SELECT * FROM enigma.{name}" for name in whole},
        "vaxcohorts": "SELECT id, minage, popn, mpopn, fpopn FROM enigma.vaxcohorts",
    }

    if table not in valid_exports:
        return Response("Not a valid download", mimetype="text/plain"), 400

    # Streamed, as the ASP's GetCSV was (Response.Buffer=False): a whole table
    # held as dicts could exhaust the worker. Starting it goes through db.py, so
    # a failure is logged once and the error page is never cached.
    columns, rows = stream_query(valid_exports[table], timeout_s=30)

    def lines():
        # As the ASP's GetCSV: a bare header, then each row's cells.
        try:
            yield ",".join(columns) + "\r\n"
            for row in rows:
                yield ",".join(_csv_cell(v) for v in row) + "\r\n"
        finally:
            rows.close()  # a dropped download too, before its first row

    response = Response(
        stream_with_context(lines()),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename={table}.csv"},
    )
    # And when the response closes: a HEAD request's body is discarded before
    # lines() ever starts, so its finally alone left the connection checked out.
    response.call_on_close(rows.close)
    return response


def _csv_cell(v):
    """One value as the ASP's GetCSV wrote it: strings quoted (quotes doubled),
    floats to 5 places, a date as yyyy-mm-dd, booleans as MySQL's 1/0, NULL as
    nothing; a timestamp keeps its time of day."""
    if v is None:
        return ""
    if isinstance(v, str):
        return '"' + v.replace('"', '""') + '"'
    if isinstance(v, bool):
        return str(int(v))
    if isinstance(v, float):
        return str(round(v, 5))
    if isinstance(v, datetime):
        # The session's wall clock without an offset, as the HTML pages' to_char
        # shows it (the ASP's MSdate dropped the time; flight times need it).
        v = v.replace(tzinfo=None)
        return v.date().isoformat() if v.time() == time() else v.isoformat(sep=" ")
    if isinstance(v, date):
        return v.isoformat()
    return str(v)


# FAQ pages


@bp.route("/FAQW.asp")
def faq_w():
    """FAQ - Webb-site"""
    return render_template("dbpub/faq_w.html")


@bp.route("/FAQWWW.asp")
def faq_www():
    """FAQ - WWW and internet"""
    return render_template("dbpub/faq_www.html")


@bp.route("/auditornotes.asp")
def auditor_notes():
    """Notes on auditor changes - static explanatory page"""
    return render_template("dbpub/auditor_notes.html")


@bp.route("/LIRteamNotes.asp")
def lir_team_notes():
    """About the Listing Teams of SEHK - static explanatory page"""
    return render_template("dbpub/lir_team_notes.html")


# Navbars (shared components)


@bp.route("/navbars.asp")
def navbars():
    """Navigation bars include file"""
    return render_template("dbpub/navbars.html")


@bp.route("/functions1.asp")
def functions1():
    """Functions library (ASP include)"""
    # This is an include file, not a standalone page
    return "This is an include file", 200


# Roles


@bp.route("/roles.asp")
def roles():
    """
    Webb-site League Tables - Directory of adviser roles

    Shows count of positions for each adviser role (auditors, bankers, IFAs, etc.)
    """
    from webbsite.db import execute_query
    from flask import render_template

    # Query the WebCountAdvByRole view
    roles_data = execute_query(
        """
        SELECT roleid, role, onetime, countofrole
        FROM enigma.webcountadvbyrole
        ORDER BY role
    """
    )

    return render_template("dbpub/roles.html", roles_data=roles_data)


@bp.route("/advltsnap.asp")
def advltsnap():
    """
    Adviser league table snapshot

    Shows advisers (auditors, bankers, IFAs, etc.) and their client counts
    at a specific snapshot date. Shows only continuing roles (not one-time).
    """
    from webbsite.asp_helpers import get_int, get_str
    from webbsite.db import execute_query
    from flask import render_template, current_app
    from datetime import date

    r = get_int("r", 0)  # Role ID
    d = get_date_or_default("d", str(date.today()))  # Snapshot date
    sort_param = get_str("sort", "cntdn")

    # Get role information
    role_name = "Advisers"
    try:
        role_result = execute_query(
            "SELECT rolelong FROM enigma.roles WHERE NOT onetime AND roleid = %s", (r,)
        )
        if role_result:
            role_name = role_result[0]["rolelong"]
    except Exception:
        pass

    # Determine sort order
    sort_orders = {
        "nameup": "name1",
        "namedn": "name1 DESC",
        "cntup": "c, name1",
        "cntdn": "c DESC, name1 DESC",
    }
    ob = sort_orders.get(sort_param, "c DESC, name1 DESC")
    if sort_param not in sort_orders:
        sort_param = "cntdn"

    # Query advisers at snapshot date
    try:
        results = execute_query(
            f"""
            SELECT o.personid, o.name1,
                   COUNT(a.company) AS c
            FROM enigma.adviserships a
            JOIN enigma.organisations o ON a.adviser = o.personid
            WHERE a.company IN (
                SELECT DISTINCT i.issuer
                FROM enigma.stocklistings s
                JOIN enigma.issue i ON s.issueid = i.id1
                WHERE i.typeid IN (0,6,7,10,42)
                  AND s.stockexid IN (1,20,23)
                  AND (s.firsttradedate IS NULL OR s.firsttradedate <= %s)
                  AND (s.delistdate IS NULL OR s.delistdate > %s)
            )
            AND a.role = %s
            AND (a.adddate IS NULL OR a.adddate <= %s)
            AND (a.remdate IS NULL OR a.remdate > %s)
            GROUP BY o.personid, o.name1
            ORDER BY {ob}
        """,
            (d, d, r, d, d),
        )

        # Calculate total
        total = sum(row["c"] for row in results) if results else 0
    except Exception as ex:
        current_app.logger.error(f"Error in advltsnap.asp: {ex}", exc_info=True)
        results = []
        total = 0

    # Get role options for dropdown
    try:
        roles = execute_query(
            "SELECT roleid, rolelong FROM enigma.roles WHERE NOT onetime ORDER BY rolelong"
        )
    except Exception:
        roles = []

    return render_template(
        "dbpub/advltsnap.html",
        results=results,
        r=r,
        d=d,
        role_name=role_name,
        total=total,
        roles=roles,
        sort=sort_param,
    )


@bp.route("/advbyrole.asp")
def advbyrole():
    """
    Advisers league table by role with total returns

    Shows league table of advisers by role (auditors, bankers, IFAs, etc.)
    with compound average total returns over a specified period.
    Supports both one-time roles (appointed in period) and continuing roles (serving during period).

    Query params:
    - r: roleID (defaults to 0 = auditor)
    - f: fromYear (defaults to previous year)
    - t: toYear (defaults to current year)
    - y: years for CAG calculation (defaults to 1)
    - sort: sorting column
    """
    from webbsite.asp_helpers import get_int, get_dbl
    from webbsite.db import execute_query
    from flask import render_template, current_app
    from datetime import date as dt_date

    now_year = dt_date.today().year
    r = get_int("r", 0)
    from_year = get_int("f", now_year - 1)
    to_year = get_int("t", now_year)
    years = get_dbl("y", 1.0)
    sort_param = get_str("sort", "cntdn")

    # Validate and adjust years (clamp both, else last_trading can build an
    # invalid date like "-1-12-31")
    if from_year < 1993 or from_year > now_year:
        from_year = now_year - 1
    if to_year < 1993 or to_year > now_year:
        to_year = now_year
    if to_year < from_year:
        from_year, to_year = to_year, from_year

    # Calculate days for CAG returns
    # round(x) (no ndigits) returns int in Python 3; round(x, 0) returns float,
    # which renders as a numeric literal and breaks the enigma.cagretdays/
    # cagreldays(integer, date, integer) overload lookup.
    days = round(years * 365.25)

    # Helper function to find last trading date
    def last_trading(year):
        """Find last trading date on or before Dec 31 of given year"""
        # For now, just use Dec 31 - in production would check specialdays table
        year = max(1993, min(year, now_year))  # never produce an out-of-range date
        return f"{year}-12-31"

    from_date = last_trading(from_year - 1)
    to_date = last_trading(to_year)

    # Get role information
    role_name = "Auditor"
    one_time = False
    role_known = False
    try:
        role_result = execute_query(
            "SELECT rolelong, onetime FROM enigma.roles WHERE roleid = %s", (r,)
        )
        role_known = bool(role_result)
        if role_result:
            role_name = role_result[0]["rolelong"]
            one_time = role_result[0]["onetime"]
    except Exception:
        r = 0  # Default to auditor

    # Build sort order
    # Sorts mirror the ASP's ORDER BY; the name sorts on its database ordinal.
    sort_orders = {
        "nameup": [("o_name", False)],
        "namedn": [("o_name", True)],
        "cntup": [("cntpos", False), ("o_name", False)],
        "cntdn": [("cntpos", True), ("o_name", True)],
        "cagretup": [("cagret", False), ("o_name", False)],
        "cagretdn": [("cagret", True), ("o_name", False)],
        "cagrelup": [("cagrel", False), ("o_name", False)],
        "cagreldn": [("cagrel", True), ("o_name", False)],
    }
    sort_spec = sort_orders.get(sort_param, [("cntpos", True), ("cagret", True)])
    if sort_param not in sort_orders:
        sort_param = "cntdn"

    # Return functions per appointment over every listed issue (2 s): the
    # default period of each known role is computed once per data version and
    # sorted per request; a custom period or y is computed live.
    def compute():
        if one_time:
            # One-time roles: appointments in the period
            sql = f"""
                SELECT o.personid, o.name1,
                       {ordinal("o.name1", "o_name")},
                       COUNT(a.company) AS cntPos,
                       AVG(enigma.cagretdays(i.ID1, a.addDate, {days})) - 1 AS CAGret,
                       AVG(enigma.cagreldays(i.ID1, a.addDate, {days})) - 1 AS CAGrel
                FROM enigma.adviserships a
                JOIN enigma.issue i ON a.company = i.issuer
                JOIN enigma.organisations o ON a.adviser = o.personid
                WHERE i.typeid IN (0,6,7,8,10,42)
                  AND i.ID1 IN (
                      SELECT DISTINCT issueid FROM enigma.stocklistings
                      WHERE stockexid IN (1,20,23)
                        AND (delistdate IS NULL OR delistdate > %s)
                  )
                  AND a.role = %s
                  AND a.adddate > %s
                  AND a.adddate <= %s
                GROUP BY o.personid, o.name1
            """
            return execute_query(sql, (from_date, r, from_date, to_date), timeout_s=25)
        else:
            # Continuing roles: serving during the period
            sql = f"""
                SELECT o.personid, o.name1,
                       {ordinal("o.name1", "o_name")},
                       COUNT(a.company) AS cntPos,
                       AVG(enigma.CAGret(i.ID1, %s, LEAST(%s, COALESCE(a.remdate, %s)))) - 1 AS CAGret,
                       AVG(enigma.CAGrel(i.ID1, %s, LEAST(%s, COALESCE(a.remdate, %s)))) - 1 AS CAGrel
                FROM enigma.adviserships a
                JOIN enigma.issue i ON a.company = i.issuer
                JOIN enigma.organisations o ON a.adviser = o.personid
                WHERE i.typeid IN (0,6,7,8,10,42)
                  AND i.ID1 IN (
                      SELECT DISTINCT issueid FROM enigma.stocklistings
                      WHERE stockexid IN (1,20,23)
                        AND (firsttradedate IS NULL OR firsttradedate <= %s)
                        AND (delistdate IS NULL OR delistdate > %s)
                  )
                  AND a.role = %s
                  AND (a.adddate IS NULL OR a.adddate <= %s)
                  AND (a.remdate IS NULL OR a.remdate > %s)
                GROUP BY o.personid, o.name1
            """
            # Two PL/pgSQL return functions per appointment: up to 6 s warm,
            # and it hit the 8 s default (WEBBSITE-2H).
            return execute_query(
                sql, (from_date, to_date, to_date, from_date, to_date, to_date,
                      from_date, from_date, r, from_date, from_date),
                timeout_s=25,
            )

    defaults = (from_year == now_year - 1 and to_year == now_year and days == 365)
    try:
        if defaults and role_known:
            rows = precomputed("advbyrole", f"r{r}_{from_year}_{to_year}", ("market", "enigma", "today"),
                               compute, module=__name__)
        else:
            rows = compute()
        results = sort_rows(rows, sort_spec)
    except Exception as ex:
        current_app.logger.error(f"Error in advbyrole.asp: {ex}", exc_info=True)
        results = []

    # Get all roles for dropdown
    try:
        roles = execute_query(
            "SELECT roleid, rolelong FROM enigma.roles ORDER BY rolelong"
        )
    except Exception:
        roles = []

    return render_template(
        "dbpub/advbyrole.html",
        results=results,
        r=r,
        from_date=from_date,
        to_date=to_date,
        role_name=role_name,
        one_time=one_time,
        from_year=from_year,
        to_year=to_year,
        years=years,
        sort=sort_param,
        roles=roles,
        now_year=now_year,
    )


@bp.route("/HKBRcheck.asp")
def hkbrcheck():
    """
    Hong Kong Business Registration number check digit calculator

    Takes first 7 digits of BR number and calculates the 8th check digit
    using the formula: (8*d1 + d2 + 2*d3 + 3*d4 + 6*d5 + 7*d6 + 8*d7) mod 10
    """
    from flask import render_template, request

    b = request.args.get("b", "").strip()
    hint = ""
    check_digit = None

    if b:
        if len(b) != 7:
            hint = "Enter the first 7 digits. "
        elif not b.isdigit():
            hint = "The first 7 digits must be numerals. "
        else:
            # Calculate check digit using the formula
            check_digit = (
                8 * int(b[0])
                + int(b[1])
                + 2 * int(b[2])
                + 3 * int(b[3])
                + 6 * int(b[4])
                + 7 * int(b[5])
                + 8 * int(b[6])
            ) % 10
            hint = f"The last digit is: {check_digit}"

    return render_template(
        "dbpub/hkbrcheck.html", b=b, hint=hint, check_digit=check_digit
    )


@bp.route("/cosperdomHK.asp")
def cosperdomhk():
    """
    Foreign companies registered in HK per domicile

    Shows foreign companies currently registered in Hong Kong,
    grouped by their domicile. Displays surviving companies only.
    """
    from webbsite.asp_helpers import get_int, get_str
    from webbsite.db import execute_query
    from flask import render_template, current_app

    dom = get_int("dom", 2)  # Default to BVI (domicile 2)
    sort_param = get_str("sort", "namup")

    # Get domicile name
    friendly = "Unknown"
    try:
        result = execute_query(
            "SELECT friendly FROM enigma.domiciles WHERE id = %s", (dom,)
        )
        if result:
            friendly = result[0]["friendly"]
    except Exception:
        pass

    # Determine sort order
    sort_orders = {
        "namdn": "name DESC, regdate DESC",
        "regup": "regdate, name",
        "regdn": "regdate DESC, name DESC",
        "namup": "name, regdate",
    }
    ob = sort_orders.get(sort_param, "name, regdate")
    if sort_param not in sort_orders:
        sort_param = "namup"

    # Query foreign companies registered in HK
    try:
        results = execute_query(
            f"""
            SELECT o.personid, o.name1 AS name, f.regdate
            FROM enigma.organisations o
            JOIN enigma.freg f ON o.personid = f.orgid
            WHERE f.hostdom = 1
              AND o.disdate IS NULL
              AND o.domicile = %s
            ORDER BY {ob}
        """,
            (dom,),
        )
    except Exception as ex:
        current_app.logger.error(f"Error in cosperdomHK.asp: {ex}", exc_info=True)
        results = []

    return render_template(
        "dbpub/cosperdomhk.html",
        results=results,
        dom=dom,
        friendly=friendly,
        sort=sort_param,
    )


@bp.route("/possum.asp")
def possum():
    """
    Position Summary Analysis - consolidates consecutive directorships and calculates returns

    Query params:
    - p: personid (required)
    - sort: Sort column (orgup/orgdn, appup/appdn, resup/resdn, serup/serdn, totup/totdn, cagretup/cagretdn, cagrelup/cagreldn)
    - hide: Y/N - show only current positions or all history
    - f: from date filter
    - t: to date filter (default: today)
    - c: boolean - include appointments after start date
    - n: boolean - show old organization names

    Tables: enigma.directorships, organisations, positions, namechanges, hklistedordsever
    Functions: totRet(), CAGRet(), CAGRel(), service(), MSdateAcc(), orgName()
    """
    from datetime import date

    person_id = get_int("p", 0)
    sort_param = request.args.get("sort", "orgup")
    hide = request.args.get("hide", "Y")
    # Validated to YYYY-MM-DD: both are interpolated into the SQL below.
    from_date = get_date_or_default("f", "")
    to_date = get_date_or_default("t", str(date.today()))
    c = get_bool("c")  # include appointments after start date
    n = get_bool("n")  # show old names

    is_org = False
    name = "No person was specified"

    if person_id:
        # Get person/org info
        person_info = execute_query(
            """
            SELECT p.name1, p.name2, p.cName,
                   CASE WHEN EXISTS(SELECT 1 FROM enigma.organisations WHERE personid = %s)
                   THEN TRUE ELSE FALSE END as is_org
            FROM enigma.people p
            WHERE p.personid = %s
            UNION
            SELECT o.name1, NULL, NULL, TRUE as is_org
            FROM enigma.organisations o
            WHERE o.personid = %s
            LIMIT 1
            """,
            (person_id, person_id, person_id)
        )

        if not person_info:
            return render_template("error.html", message="Person not found"), 404

        is_org = person_info[0]["is_org"]
        name = person_info[0]["name1"]
        if person_info[0].get("name2"):
            name = f"{person_info[0]['name1']}, {person_info[0]['name2']}"

    positions = []
    has_ret = False
    avg_cagret = None
    avg_cagrel = None

    if person_id:
        # Build date filter conditions for WHERE clause
        hide_str = ""
        if from_date and not c:
            hide_str = f" AND (d.apptDate IS NULL OR d.apptDate <= '{from_date}')"
        elif to_date:
            hide_str = f" AND (d.apptDate IS NULL OR d.apptDate <= '{to_date}')"

        if hide == "Y":
            hide_str += f" AND (d.resDate IS NULL OR d.resDate > '{to_date}')"

        # Determine sort order
        sort_map = {
            "orgup": "name1, d1_apptdate",
            "orgdn": "name1 DESC, d1_apptdate",
            "appup": "d1_apptdate, name1",
            "appdn": "d1_apptdate DESC, name1",
            "resup": "d2_resdate, name1",
            "resdn": "d2_resdate DESC, name1",
            "serup": "service_years, name1",
            "serdn": "service_years DESC, name1",
            "totup": "totret_value, name1",
            "totdn": "totret_value DESC, name1",
            "cagretup": "cagret_value, name1",
            "cagretdn": "cagret_value DESC, name1",
            "cagrelup": "cagrel_value, name1",
            "cagreldn": "cagrel_value DESC, name1",
        }
        order_by = sort_map.get(sort_param, "name1, d1_apptdate")

        # Calculate date range for total returns
        ret_from_date = f"GREATEST(COALESCE(d1.apptDate, '{from_date or to_date}'), '{from_date}')" if from_date else "d1.apptDate"
        ret_to_date = f"LEAST(COALESCE(d2.resDate, '{to_date}'), '{to_date}')"

        # Optional old name field
        org_name_field = "enigma.orgname(d1.company, COALESCE(d1.apptDate, d2.resDate)) AS old_name," if n else ""

        # Main SQL query with window functions to consolidate consecutive directorships
        sql = f"""
        WITH ordered_dirs AS (
            -- First pass: capture the previous resignation date (LAG). Done in its
            -- own CTE because a window function cannot be nested inside another.
            SELECT
                d.id1, d.director, d.company, d.apptDate, d.resDate, d.apptAcc, d.resAcc,
                LAG(d.resDate) OVER (
                    PARTITION BY d.company ORDER BY COALESCE(d.apptDate, '1000-01-01'), d.id1
                ) AS prev_res
            FROM enigma.directorships d
            JOIN enigma.positions p ON d.positionid = p.positionid
            WHERE d.director = %s
              AND p.rank = 1
            {hide_str}
        ),
        consecutive_directorships AS (
            -- Second pass: running group id (new group when prev resignation != appt)
            SELECT
                id1, director, company, apptDate, resDate, apptAcc, resAcc,
                SUM(CASE WHEN prev_res = apptDate THEN 0 ELSE 1 END) OVER (
                    PARTITION BY company ORDER BY COALESCE(apptDate, '1000-01-01'), id1
                ) AS group_id
            FROM ordered_dirs
        ),
        consolidated AS (
            -- Consolidate consecutive directorships into single rows
            SELECT
                MIN(id1) as first_pos,
                MAX(id1) as last_pos,
                company,
                MIN(apptDate) as apptDate,
                MAX(resDate) as resDate,
                MIN(apptAcc) as apptAcc,
                MAX(resAcc) as resAcc
            FROM consecutive_directorships
            GROUP BY company, group_id
        )
        SELECT
            {org_name_field}
            o.name1,
            d1.apptDate as d1_apptdate,
            d2.resDate as d2_resdate,
            enigma.msdateacc(d1.apptDate, d1.apptAcc) as app,
            enigma.msdateacc(d2.resDate, d2.resAcc) as res,
            d1.company as orgid,
            hkl.issueID,
            enigma.totret(hkl.issueID, {ret_from_date}, {ret_to_date}) as totret_value,
            enigma.cagret(hkl.issueID, {ret_from_date}, {ret_to_date}) as cagret_value,
            enigma.cagrel(hkl.issueID, {ret_from_date}, {ret_to_date}) as cagrel_value,
            enigma.service(d1.apptDate, d2.resDate, '{to_date}') as service_years
        FROM consolidated c
        JOIN enigma.directorships d1 ON c.first_pos = d1.id1
        JOIN enigma.directorships d2 ON c.last_pos = d2.id1
        JOIN enigma.organisations o ON d1.company = o.personid
        LEFT JOIN enigma.hklistedordsever hkl ON d1.company = hkl.issuer
        ORDER BY {order_by}
        """

        positions = execute_query(sql, (person_id,))

        # Calculate averages for footer (only for listed companies with returns)
        has_ret = any(row.get("totret_value") for row in positions)

        if has_ret:
            cagret_values = [row["cagret_value"] - 1 for row in positions if row.get("cagret_value")]
            cagrel_values = [row["cagrel_value"] - 1 for row in positions if row.get("cagrel_value")]
            avg_cagret = sum(cagret_values) / len(cagret_values) if cagret_values else None
            avg_cagrel = sum(cagrel_values) / len(cagrel_values) if cagrel_values else None

    return render_template(
        "dbpub/possum.html",
        person_id=person_id,
        name=name,
        is_org=is_org,
        positions=positions,
        has_ret=has_ret,
        avg_cagret=avg_cagret,
        avg_cagrel=avg_cagrel,
        sort=sort_param,
        hide=hide,
        from_date=from_date,
        to_date=to_date,
        c=c,
        n=n,
    )


# Recent HK-listed director appointments


@bp.route("/latestdirsHK.asp")
def latest_dirs_hk():
    """
    Recent HK-listed director appointments
    Port of latestdirsHK.asp
    Query params: d1 (start date), d2 (end date), sort
    """
    from datetime import date, timedelta
    from webbsite.asp_helpers import get_str, mobile, sl

    # Get end date (defaults to today)
    d2_str = get_str("d2", "")
    if d2_str:
        try:
            d2 = date.fromisoformat(d2_str)
            if d2 > date.today():
                d2 = date.today()
        except ValueError:
            d2 = date.today()
    else:
        d2 = date.today()

    # Get start date (defaults to 60 days before end date)
    d1_str = get_str("d1", "")
    if d1_str:
        try:
            d1 = date.fromisoformat(d1_str)
        except ValueError:
            d1 = d2 - timedelta(days=59)
    else:
        d1 = d2 - timedelta(days=59)

    # Validate date range
    if d2 < d1:
        d1 = d2 - timedelta(days=59)
    if (d2 - d1).days > 365:
        d1 = d2 - timedelta(days=365)

    d1_str = d1.isoformat()
    d2_str = d2.isoformat()
    now_year = d2.year

    # Get sort parameter
    sort_param = get_str("sort", "dirup")
    order_by_map = {
        "dirup": "Dir, ApptDate",
        "dirdn": "Dir DESC, ApptDate",
        "appup": "ApptDate, Dir",
        "appdn": "ApptDate DESC, Dir",
        "posup": "posShort, Dir, ApptDate",
        "posdn": "posShort DESC, Dir, ApptDate",
        "agedn": "YOB, Dir, ApptDate",
        "ageup": "YOB DESC, ApptDate",
        "sexup": "sex, Dir, org",
        "sexdn": "sex DESC, Dir, org",
        "orgdn": "org DESC, apptDate, dir",
        "orgup": "org, apptDate, dir",
    }
    order_by = order_by_map.get(sort_param, order_by_map["dirup"])

    # Direct SQL query (no stored procedure in ASP)
    sql = f"""
        SELECT
            p.name1 || COALESCE(', ' || p.name2, '') || COALESCE(' ' || p.cname, '') AS dir,
            director AS dirID,
            company AS orgid,
            o.name1 AS org,
            sex,
            TO_CHAR(apptDate, 'YYYY-MM-DD') AS appt,
            posShort,
            posLong,
            YOB
        FROM enigma.directorships d
        JOIN enigma.listedcoshkever ON d.company = listedcoshkever.personid
        JOIN enigma.people p ON director = p.personid
        JOIN enigma.organisations o ON company = o.personid
        JOIN enigma.positions pn ON d.positionid = pn.positionid
        WHERE apptDate <= %s
          AND apptDate >= %s
          AND rank = 1
        ORDER BY {order_by}
    """

    try:
        appointments = execute_query(sql, (d2_str, d1_str))

        # Calculate statistics
        male = 0
        female = 0
        nosex = 0
        mage = 0
        fage = 0
        nage = 0
        magecnt = 0
        fagecnt = 0
        nagecnt = 0

        for row in appointments:
            yob = row["yob"]
            sex = row["sex"]

            # Calculate age
            if yob:
                row["age"] = now_year - yob
            else:
                row["age"] = None

            # Count by sex
            if sex == "M":
                male += 1
                if yob:
                    magecnt += 1
                    mage += yob
            elif sex == "F":
                female += 1
                if yob:
                    fagecnt += 1
                    fage += yob
            else:
                nosex += 1
                if yob:
                    nagecnt += 1
                    nage += yob

        # Calculate analysis statistics
        total = len(appointments)
        stats = {
            "male": male,
            "female": female,
            "nosex": nosex,
            "total": total,
            "male_pct": (male / total * 100) if total > 0 else 0,
            "female_pct": (female / total * 100) if total > 0 else 0,
            "nosex_pct": (nosex / total * 100) if total > 0 else 0,
            "male_age_cnt": magecnt,
            "female_age_cnt": fagecnt,
            "nosex_age_cnt": nagecnt,
            "total_age_cnt": magecnt + fagecnt + nagecnt,
            "male_avg_age": (now_year - mage / magecnt) if magecnt > 0 else None,
            "female_avg_age": (now_year - fage / fagecnt) if fagecnt > 0 else None,
            "nosex_avg_age": (now_year - nage / nagecnt) if nagecnt > 0 else None,
            "total_avg_age": (
                (now_year - (mage + fage + nage) / (magecnt + fagecnt + nagecnt))
                if (magecnt + fagecnt + nagecnt) > 0
                else None
            ),
        }

        # Calculate period length
        period_days = (d2 - d1).days + 1

        # Build sort links
        base_url = f"/dbpub/latestdirsHK.asp?d1={d1_str}&d2={d2_str}"
        sort_links = {
            "director": sl("Director", "dirup", "dirdn", sort_param, base_url),
            "sex": sl(
                "<span style='font-size:large'>&#x26A5;</span>",
                "sexup",
                "sexdn",
                sort_param,
                base_url,
            ),
            "age": sl(f"Age in<br>{now_year}", "agedn", "ageup", sort_param, base_url),
            "position": sl("Position", "posup", "posdn", sort_param, base_url),
            "from": sl("From", "appdn", "appup", sort_param, base_url),
            "company": sl("Company", "orgup", "orgdn", sort_param, base_url),
        }

        return render_template(
            "dbpub/latest_dirs_hk.html",
            title="Recent HK-listed director appointments",
            appointments=appointments,
            stats=stats,
            d1=d1_str,
            d2=d2_str,
            now_year=now_year,
            period_days=period_days,
            sort=sort_param,
            sort_links=sort_links,
            mobile_alert=mobile(2),
        )
    except Exception as e:
        current_app.logger.error(f"Error in latest_dirs_hk: {e}")
        abort(500)


# Board composition per company


@bp.route("/boardcomp.asp")
def boardcomp():
    """
    Board composition per HK-listed company
    Query params: d (snapshot date), sort
    """
    from datetime import date
    from webbsite.asp_helpers import get_str, mobile, sl

    # Get snapshot date
    d_str = get_str("d", "")
    try:
        d = date.fromisoformat(d_str) if d_str else date.today()
    except ValueError:
        d = date.today()
    # Clamped like dirsHKPerPerson.asp: there is no board data before 1990, and
    # a future date is today's board.
    d = min(max(d, date(1990, 1, 1)), date.today())
    d_str = d.isoformat()

    # Get sort parameter
    sort_param = get_str("sort", "dirdn")
    # Sorted per request from one compute; text sorts on database ordinals.
    def by(field):
        return ([(field, True), ("o_name", False)], [(field, False), ("o_name", False)])

    order_by_map = {
        "inpdn": by("inepropn")[0], "inpup": by("inepropn")[1],
        "fmpdn": by("fempropn")[0], "fmpup": by("fempropn")[1],
        "agedn": by("age")[0], "ageup": by("age")[1],
        "inedn": by("ine")[0], "ineup": by("ine")[1],
        "femdn": by("female")[0], "femup": by("female")[1],
        "dirdn": by("dirs")[0], "dirup": by("dirs")[1],
        "namup": [("o_name", False)],
        "namdn": [("o_name", True)],
        "stkup": [("o_sc", False)],
        "stkdn": [("o_sc", True)],
    }
    sort_spec = order_by_map.get(sort_param, order_by_map["dirdn"])

    # Query board composition - direct port from hkbdanalsnap stored procedure
    sql = f"""
        SELECT
            issuer as personid,
            name,
            dirs,
            ine,
            female,
            CASE WHEN avg_yob IS NOT NULL THEN EXTRACT(YEAR FROM CAST(%s AS date)) - avg_yob END as age,
            sc,
            ine::numeric / NULLIF(dirs, 0) as inepropn,
            female::numeric / NULLIF(dirs, 0) as fempropn,
            {ordinal("name", "o_name")},
            {ordinal("sc", "o_sc")}
        FROM (
            SELECT
                t2.issuer,
                t2.name,
                t2.sc,
                COUNT(DISTINCT d.director) as dirs,
                SUM(CASE WHEN pn.status = 3 THEN 1 ELSE 0 END) as ine,
                SUM(CASE WHEN p.sex = 'F' THEN 1 ELSE 0 END) as female,
                AVG(p.yob) as avg_yob
            FROM (
                SELECT DISTINCT
                    i.issuer,
                    o.name1 as name,
                    (
                        SELECT sl2.stockcode
                        FROM enigma.issue i2
                        JOIN enigma.stocklistings sl2 ON i2.id1 = sl2.issueid
                        WHERE i2.issuer = i.issuer
                          AND i2.typeid NOT IN (1, 2, 40, 41, 46)
                          AND sl2.stockexid IN (1, 20, 22, 23, 38)
                          AND sl2."2ndCtr" = FALSE
                          AND (sl2.firsttradedate IS NULL OR sl2.firsttradedate <= %s)
                          AND (sl2.delistdate IS NULL OR sl2.delistdate > %s)
                        ORDER BY sl2.stockcode
                        LIMIT 1
                    ) as sc
                FROM enigma.issue i
                JOIN enigma.stocklistings sl ON i.id1 = sl.issueid
                JOIN enigma.organisations o ON i.issuer = o.personid
                WHERE sl.stockexid IN (1, 20)
                  AND i.typeid NOT IN (1, 2, 40, 41, 46)
                  AND (sl.firsttradedate IS NULL OR sl.firsttradedate <= %s)
                  AND (sl.delistdate IS NULL OR sl.delistdate > %s)
            ) t2
            LEFT JOIN enigma.directorships d ON t2.issuer = d.company
                AND (d.apptdate IS NULL OR d.apptdate <= %s)
                AND (d.resdate IS NULL OR d.resdate > %s)
            LEFT JOIN enigma.people p ON d.director = p.personid
            LEFT JOIN enigma.positions pn ON d.positionid = pn.positionid
            WHERE pn.rank = 1 OR d.director IS NULL
            GROUP BY t2.issuer, t2.name, t2.sc
        ) t4
        ORDER BY dirs DESC, name
    """

    # Whole market, 0.6-4.2 s warm; it hit the 8 s default under load
    # (WEBBSITE-2V). Today's board is kept for the day, other dates are live.
    def compute():
        return execute_query(sql, (d, d, d, d, d, d, d), timeout_s=25)

    try:
        results = sort_rows(_today_or_live("boardcomp", d, compute), sort_spec)
    except Exception as ex:
        current_app.logger.error(f"Error in boardcomp.asp: {ex}", exc_info=True)
        results = []

    title = f"Board composition per HK-listed company on {d}"

    # Build base URL for sort links
    base_url = "/dbpub/boardcomp.asp"
    if d_str:
        base_url += f"?d={d_str}"

    # Generate sort links using sl() function (port of ASP SL function)
    sort_links = {
        "stock": sl("Stock<br>code", "stkup", "stkdn", sort_param, base_url),
        "name": sl("Name", "namup", "namdn", sort_param, base_url),
        "dirs": sl("No.<br>of<br>dirs", "dirdn", "dirup", sort_param, base_url),
        "ine": sl("INE", "inedn", "ineup", sort_param, base_url),
        "female": sl(
            "<span style='font-size:large'>&#x2640;</span>",
            "femdn",
            "femup",
            sort_param,
            base_url,
        ),
        "inepropn": sl("INE<br>Ratio", "inpdn", "inpup", sort_param, base_url),
        "fempropn": sl("Fem.<br>Ratio", "fmpdn", "fmpup", sort_param, base_url),
        "age": sl(
            f"Mean<br>age in<br>{d.year}", "agedn", "ageup", sort_param, base_url
        ),
    }

    return render_template(
        "dbpub/boardcomp.html",
        boards=results,
        d=d,
        d_str=d_str,
        sort=sort_param,
        title=title,
        mobile_alert=mobile(3),
        sort_links=sort_links,
    )


# Listing trend by year


@bp.route("/listingtrend.asp")
def listingtrend():
    """
    Number of HK-listed issuers by market annually
    Shows Main Board, GEM, Secondary, REIT, CIS counts per year
    """
    from datetime import date

    # Query enigma.listings by market and year
    # Port of ListCosByMktAtDate stored procedure
    start_year = 1986
    current_year = date.today().year

    years_data = []

    for year in range(start_year, current_year + 1):
        if year == current_year:
            snapshot_date = date.today()
        else:
            snapshot_date = date(year, 12, 31)

        sql = """
            SELECT
                sl.stockexid,
                COUNT(DISTINCT i.issuer) as count
            FROM enigma.stocklistings sl
            JOIN enigma.issue i ON sl.issueid = i.id1
            WHERE sl."2ndCtr" = FALSE
              AND (sl.firsttradedate IS NULL OR sl.firsttradedate <= %s)
              AND (sl.delistdate IS NULL OR sl.delistdate > %s)
            GROUP BY sl.stockexid
            ORDER BY sl.stockexid
        """

        try:
            results = execute_query(sql, (snapshot_date, snapshot_date))

            # Parse results into market categories
            counts = {1: 0, 20: 0, 22: 0, 23: 0, 38: 0}  # Main, GEM, Sec, REIT, CIS
            for row in results:
                counts[row["stockexid"]] = row["count"]

            years_data.append(
                {
                    "year": year,
                    "is_ytd": (year == current_year),
                    "main": counts[1],
                    "gem": counts[20],
                    "secondary": counts[22],
                    "reit": counts[23],
                    "cis": counts[38],
                    "total_cos": counts[1] + counts[20] + counts[22],
                    "total_utmf": counts[23] + counts[38],
                    "date": snapshot_date.isoformat(),
                }
            )
        except Exception as ex:
            current_app.logger.error(
                f"Error in listingtrend for year {year}: {ex}", exc_info=True
            )
            # Continue with empty data for this year
            years_data.append(
                {
                    "year": year,
                    "is_ytd": (year == current_year),
                    "main": 0,
                    "gem": 0,
                    "secondary": 0,
                    "reit": 0,
                    "cis": 0,
                    "total_cos": 0,
                    "total_utmf": 0,
                    "date": snapshot_date.isoformat(),
                }
            )

    return render_template("dbpub/listingtrend.html", years=years_data)


# Year-end distribution


@bp.route("/yearend.asp")
def yearend():
    """
    Financial year-end distribution for HK-listed companies
    Query params: e (exchange: m=Main, g=GEM, a=All), sort
    """
    from webbsite.asp_helpers import get_str

    e = get_str("e", "a")
    sort_param = get_str("sort", "monup")

    # Build title and exchange filter. The enigma.listedcoshk view exposes only
    # `personid` and bakes in stockExID IN (1,20,23), so it cannot separate Main
    # from GEM; query the base tables (stocklistings + issue) instead, mirroring
    # the verified pattern in incorporations.domicile().
    if e == "g":
        ex_str = "20"
        title = "GEM"
    elif e == "m":
        ex_str = "1"
        title = "Main Board"
    else:
        e = "a"
        ex_str = "1, 20"
        title = "Main Board and GEM"

    # Build sort
    order_by_map = {
        "cntdn": "cnt DESC, monthid",
        "cntup": "cnt, monthid",
        "mondn": "monthid DESC",
        "monup": "monthid",
    }
    order_by = order_by_map.get(sort_param, order_by_map["monup"])

    # Query year-end distribution
    # ASP: LEFT JOIN (listedcoshk l JOIN orgdata o ON l.issuer=o.PersonID AND stockExID IN(...))
    #      ON m.monthID=o.yearendMonth
    sql = f"""
        SELECT
            m.monthid,
            m.shortname,
            COUNT(yearends.personid) as cnt
        FROM enigma.months m
        LEFT JOIN (
            SELECT DISTINCT i.issuer AS personid, od.yearendmonth
            FROM enigma.stocklistings sl
            JOIN enigma.issue i ON sl.issueid = i.id1
            JOIN enigma.orgdata od ON i.issuer = od.personid
            WHERE sl.stockexid IN ({ex_str})
              AND i.typeid NOT IN (1, 2, 40, 41, 46)
        ) AS yearends ON m.monthid = yearends.yearendmonth
        GROUP BY m.monthid, m.shortname
        ORDER BY {order_by}
    """

    results = execute_query(sql)
    total = execute_query(
        f"""
        SELECT COUNT(DISTINCT i.issuer) AS total
        FROM enigma.stocklistings sl
        JOIN enigma.issue i ON sl.issueid = i.id1
        WHERE sl.stockexid IN ({ex_str})
          AND i.typeid NOT IN (1, 2, 40, 41, 46)
    """
    )[0]["total"]

    return render_template(
        "dbpub/yearend.html",
        months=results,
        e=e,
        sort=sort_param,
        title=title,
        total=total,
    )


@bp.route("/yearendcos.asp")
def yearendcos():
    """Companies with a given financial year-end month - port of yearendcos.asp.

    The original used the listedcoshkall view + stockExID filter, but that view
    exposes only personid (no stockExID), so query the base tables for the
    Main/GEM split, mirroring yearend()/incorporations.domicile().
    """
    import calendar as _cal

    e = get_str("e", "a")
    m = get_int("m", 12)
    if m < 1 or m > 12:
        m = 12
    sort = get_str("sort", "nameup")
    if e == "g":
        ex_str, title_ex = "20", "GEM"
    elif e == "m":
        ex_str, title_ex = "1", "Main Board"
    else:
        e, ex_str, title_ex = "a", "1, 20", "Main Board and GEM"
    order_map = {"scup": "sc", "scdn": "sc DESC", "namedn": "name DESC", "nameup": "name"}
    if sort not in order_map:
        sort = "nameup"
    title = f"{title_ex} companies with {_cal.month_name[m]} year-end"

    companies = execute_query(
        f"""
        SELECT DISTINCT o.name1 AS name, i.issuer AS personid,
               (SELECT MIN(sl2.stockcode)
                FROM enigma.stocklistings sl2
                JOIN enigma.issue i2 ON sl2.issueid = i2.id1
                WHERE i2.issuer = i.issuer AND sl2."2ndCtr" = FALSE
                  AND (sl2.delistdate IS NULL OR sl2.delistdate > CURRENT_DATE)) AS sc
        FROM enigma.stocklistings sl
        JOIN enigma.issue i ON sl.issueid = i.id1
        JOIN enigma.organisations o ON i.issuer = o.personid
        JOIN enigma.orgdata od ON i.issuer = od.personid
        WHERE od.yearendmonth = %s AND sl.stockexid IN ({ex_str})
          AND i.typeid NOT IN (1, 2, 40, 41, 46)
        ORDER BY {order_map[sort]}
        """,
        (m,),
    )
    return render_template(
        "dbpub/yearendcos.html", companies=companies, e=e, m=m, sort=sort, title=title
    )


# Companies with websites


@bp.route("/hklistcowebs.asp")
def hklistcowebs():
    """
    HK-listed companies with websites
    Query params: sort
    """
    from webbsite.asp_helpers import get_str

    sort_param = get_str("sort", "namup")
    order_by_map = {
        "codup": "code",
        "coddn": "code DESC",
        "namdn": "name DESC",
        "namup": "name",
    }
    order_by = order_by_map.get(sort_param, order_by_map["namup"])

    # Query companies with websites
    sql = f"""
        SELECT
            a.personid,
            a.name1 AS name,
            w.url,
            (SELECT MIN(sl.stockcode)
             FROM enigma.stocklistings sl
             JOIN enigma.issue i ON sl.issueid = i.id1
             WHERE i.issuer = a.personid
               AND sl."2ndCtr" = FALSE
               AND (sl.delistdate IS NULL OR sl.delistdate > CURRENT_DATE)
            ) as code
        FROM enigma.listedcoshkall a
        JOIN enigma.web w ON a.personid = w.personid
        WHERE NOT w.dead
        ORDER BY {order_by}
    """

    try:
        results = execute_query(sql)
    except Exception as ex:
        current_app.logger.error(f"Error in hklistcowebs.asp: {ex}", exc_info=True)
        results = []

    return render_template(
        "dbpub/hklistcowebs.html", companies=results, sort=sort_param
    )


# Companies without websites


@bp.route("/hklistconowebs.asp")
def hklistconowebs():
    """
    HK-listed companies without web sites - Port of dbpub/hklistconowebs.asp
    ASP query: SELECT a.personID,name from listedcosHKall a
               LEFT JOIN (SELECT * FROM web WHERE NOT dead)t ON a.personID=t.personID
               WHERE isNull(URL)
    No sort parameter - ASP returns results in default order (by name)
    """
    # Match ASP query: LEFT JOIN non-dead web entries, keep rows where URL is NULL
    sql = """
        SELECT a.personid, a.name1 AS name
        FROM enigma.listedcoshkall a
        LEFT JOIN (SELECT * FROM enigma.web WHERE NOT dead) t ON a.personid = t.personid
        WHERE t.url IS NULL
        ORDER BY a.name1
    """

    try:
        results = execute_query(sql)
    except Exception as ex:
        current_app.logger.error(f"Error in hklistconowebs.asp: {ex}", exc_info=True)
        results = []

    return render_template(
        "dbpub/hklistconowebs.html", companies=results
    )


# League table of directors


@bp.route("/leagueDirsHK.asp")
def league_dirs_hk():
    """
    Webb-site League Table of HK-listed enigma.directorships
    Shows people with most HK-listed enigma.directorships
    Query params: d (snapshot date), sort
    """
    from datetime import date as date_type
    from webbsite.asp_helpers import get_int, get_str, get_bool

    today = date_type.today()
    hide = get_str("h", "N")
    if hide not in ("Y", "N"):
        hide = "N"
    min_pos = max(get_int("m", 3), 3)
    from_date = get_str("f", "")
    to_date = get_str("t", str(today))

    try:
        date_type.fromisoformat(to_date)
    except (ValueError, TypeError):
        to_date = str(today)
    if from_date:
        try:
            date_type.fromisoformat(from_date)
        except (ValueError, TypeError):
            from_date = ""
    if from_date and from_date > to_date:
        from_date, to_date = to_date, from_date

    c = get_bool("c")

    sort_keys = {i: get_str(f"s{i}", "") for i in range(1, 4)}
    order_map = {
        "cntdn": "cntpos DESC",
        "cntup": "cntpos",
        "nameup": "name",
        "namedn": "name DESC",
        "cagreldn": "cagrel DESC",
        "cagrelup": "cagrel",
        "agedn": "yob",
        "ageup": "yob DESC",
        "sexdn": "sex DESC",
        "sexup": "sex",
    }
    if not sort_keys[1] or sort_keys[1] not in order_map:
        sort_keys[1] = "cntdn"
    if not sort_keys[2] or sort_keys[2] not in order_map:
        sort_keys[2] = (
            "cagreldn"
            if sort_keys[1] not in ("cagreldn", "cagrelup")
            else "nameup"
        )
    order_parts = [order_map[sort_keys[1]], order_map[sort_keys[2]]]
    if sort_keys.get(3) and sort_keys[3] in order_map:
        order_parts.append(order_map[sort_keys[3]])
    order_by = ", ".join(order_parts)

    # Date filter replicating ASP stored procedure logic
    date_filter_parts = []
    params = []
    if from_date and not c:
        date_filter_parts.append("(MIN(apptdate) <= %s OR MIN(apptdate) IS NULL)")
        params.append(from_date)
    else:
        date_filter_parts.append("(MIN(apptdate) <= %s OR MIN(apptdate) IS NULL)")
        params.append(to_date)
    if hide == "Y":
        date_filter_parts.append("(MAX(resdate) > %s OR MAX(resdate) IS NULL)")
        params.append(to_date)
    elif from_date:
        date_filter_parts.append("(MAX(resdate) > %s OR MAX(resdate) IS NULL)")
        params.append(from_date)
    date_filter_sql = (
        " AND ".join(date_filter_parts) if date_filter_parts else "TRUE"
    )

    # CAGR date expressions
    cagr_params = []
    if from_date:
        cagr_from = "GREATEST(COALESCE(mt.apptdate, CAST(%s AS date)), CAST(%s AS date))"
        cagr_params = [from_date, from_date]
    else:
        cagr_from = "mt.apptdate"
    cagr_to_expr = "LEAST(COALESCE(mt.resdate, CAST(%s AS date)), CAST(%s AS date))"
    cagr_params.extend([to_date, to_date])

    # CTE query replicating the leagueDirsHK stored procedure:
    # merges consecutive appointments, counts tenures, calculates CAGR
    sql = f"""
        WITH ordered_dirs AS (
            SELECT d.id1, d.company, d.director, d.apptdate, d.resdate,
                   LAG(d.resdate) OVER (
                       PARTITION BY d.company, d.director ORDER BY d.apptdate
                   ) AS prev_resdate
            FROM enigma.directorships d
            JOIN enigma.positions p ON d.positionid = p.positionid
            JOIN enigma.listedcoshkever lhk ON d.company = lhk.personid
            WHERE p.rank = 1
        ),
        tenure_groups AS (
            SELECT *,
                   SUM(CASE
                       WHEN apptdate IS NULL OR prev_resdate IS NULL
                            OR apptdate <> prev_resdate THEN 1
                       ELSE 0
                   END) OVER (
                       PARTITION BY company, director ORDER BY apptdate
                   ) AS tenure_group
            FROM ordered_dirs
        ),
        merged_tenures AS (
            SELECT company AS org, director AS dir,
                   MIN(apptdate) AS apptdate, MAX(resdate) AS resdate
            FROM tenure_groups
            GROUP BY company, director, tenure_group
            HAVING {date_filter_sql}
        ),
        dir_counts AS (
            SELECT dir, COUNT(*) AS cntpos
            FROM merged_tenures
            GROUP BY dir
            HAVING COUNT(*) >= %s
        )
        SELECT mt.dir, dc.cntpos,
               {_LEAGUE_NAME} AS name,
               p.yob, p.sex,
               {ordinal(_LEAGUE_NAME, "o_name")},
               AVG(enigma.cagrel(hkl.issueid, {cagr_from}, {cagr_to_expr})) - 1 AS cagrel
        FROM merged_tenures mt
        JOIN dir_counts dc ON mt.dir = dc.dir
        JOIN enigma.hklistedordsever hkl ON mt.org = hkl.issuer
        JOIN enigma.people p ON mt.dir = p.personid
        GROUP BY mt.dir, dc.cntpos, name, p.yob, p.sex
        ORDER BY {order_by}
    """

    all_params = params + [min_pos] + cagr_params

    # The cold run does ~23k enigma.cagrel() total-return calls over the large
    # quotes/events tables (≈5s warm, but tens of seconds cold/contended). Over
    # the frozen dataset the *default* table (no from-date, current to-date,
    # min 3 positions, not hidden) is constant, so compute it at most once and
    # serve from an on-disk cache thereafter; sort the small result in Python.
    is_default = (
        not from_date
        and not c
        and min_pos == 3
        and hide == "N"
        and date.fromisoformat(to_date) >= watermarks.data_end()
    )
    if is_default:
        def compute():
            rows = execute_query(sql, tuple(all_params), timeout_s=50)
            for r in rows:
                if r.get("cagrel") is not None:
                    r["cagrel"] = float(r["cagrel"])
            return rows

        results = _sort_league_rows(
            precomputed("leaguedirshk", "default", ("market", "enigma", "today"), compute,
                        module=__name__),
            sort_keys)
    else:
        # Rare custom-range/hidden variants: compute live (DB sorts).
        results = execute_query(sql, tuple(all_params), timeout_s=50)

    return render_template(
        "dbpub/league_dirs_hk.html",
        directors=results,
        hide=hide,
        min_pos=min_pos,
        from_date=from_date,
        to_date=to_date,
        c=c,
        sort_keys=sort_keys,
        current_year=today.year,
    )


@bp.route("/leagueNotesD.asp")
def league_notes_d():
    """Notes on director league tables - static explanatory page"""
    return render_template("dbpub/league_notes_d.html")


@bp.route("/leagueNotesA.asp")
def league_notes_a():
    """Notes on adviser league tables - static explanatory page"""
    return render_template("dbpub/league_notes_a.html")


# Birthdays by day of year


@bp.route("/bornday.asp")
def bornday():
    """
    People born on a specific day/month
    Query params: d (day), m (month), sort
    """
    # Get current date as default
    today = date.today()
    m = get_int("m", today.month)
    d = get_int("d", today.day)

    # Validate month
    if m < 1 or m > 12:
        m = today.month

    # Validate day for month
    mend = calendar.monthrange(2000, m)[1]  # Use leap year to get max days
    if d < 1 or d > mend:
        d = min(today.day, mend)

    # Get sort parameter
    sort_param = get_str("sort", "yearup")
    order_by_map = {
        "nameup": "name1, name2",
        "namedn": "name1 DESC, name2 DESC",
        "yeardn": "yob DESC",
        "yearup": "yob",
    }
    order_by = order_by_map.get(sort_param, order_by_map["yearup"])

    # Query people born on this day
    sql = f"""
        SELECT
            personid,
            CASE WHEN name2 IS NULL THEN name1
                 ELSE name1 || ', ' || name2
            END as name,
            yob,
            yod,
            dod
        FROM enigma.people
        WHERE mob = %s
          AND dob = %s
          AND yob IS NOT NULL
        ORDER BY {order_by}
    """

    try:
        results = execute_query(sql, (m, d))
    except Exception as ex:
        current_app.logger.error(f"Error in bornday.asp: {ex}", exc_info=True)
        results = []

    return render_template(
        "dbpub/bornday.html",
        people=results,
        d=d,
        m=m,
        sort=sort_param,
        month_name=calendar.month_name[m],
        current_year=today.year,
    )


# Birthdays by year of birth


@bp.route("/bornyear.asp")
def bornyear():
    """
    People born in a specific year and month.
    Matches ASP bornyear.asp which filters by YOB and MOB.
    Query params: y (year, default 1949), m (month 1-12, default 1), sort
    """
    from datetime import date
    from webbsite.asp_helpers import get_int, get_str

    now_year = date.today().year
    y = get_int("y", 1949)
    if y > now_year:
        y = now_year

    # Month parameter: 1-12, default 1 (January). 0 means unknown month (MOB IS NULL).
    m = get_int("m", 1)
    if m < 0 or m > 12:
        m = 1

    # Get sort parameter - match ASP sort options
    sort_param = get_str("sort", "nameup")
    order_by_map = {
        "nameup": "name1, name2",
        "namedn": "name1 DESC, name2 DESC",
        "bornup": "yob, mob, dob, name1, name2",
        "borndn": "yob DESC, mob DESC, dob DESC, name1, name2",
        "deadup": "yod, mond, dod, name1, name2",
        "deaddn": "yod DESC, mond DESC, dod DESC, name1, name2",
    }
    order_by = order_by_map.get(sort_param, order_by_map["nameup"])

    # Build month filter: m=0 means unknown month (MOB IS NULL), else MOB=m
    if m == 0:
        month_filter = "mob IS NULL"
        params = (y,)
    else:
        month_filter = "mob = %s"
        params = (m, y)

    # Query people born in this year/month - matches ASP:
    # SELECT PersonID, fnameppl(name1,name2,cName) name, YOB, MOB, DOB, YOD, MonD, DOD
    # FROM People WHERE MOB=m AND YOB=y
    sql = f"""
        SELECT
            personid,
            name1 || COALESCE(', ' || name2, '') || COALESCE(' ' || cname, '') AS name,
            yob, mob, dob,
            yod, mond, dod
        FROM enigma.people
        WHERE {month_filter} AND yob = %s
        ORDER BY {order_by}
    """

    try:
        results = execute_query(sql, params)
    except Exception as ex:
        current_app.logger.error(f"Error in bornyear.asp: {ex}", exc_info=True)
        results = []

    return render_template(
        "dbpub/bornyear.html",
        people=results,
        y=y,
        m=m,
        sort=sort_param,
        current_year=now_year,
    )


# Free stock codes under 1000


@bp.route("/freecodesunder1000.asp")
def freecodesunder1000():
    """
    Available stock codes under 1000
    Shows which 3-digit codes are currently unused
    """
    # Use the StockCodes1000 view which filters to currently listed stocks only
    sql = """
        SELECT stockcode::int AS stockcode
        FROM enigma.stockcodes1000
        ORDER BY stockcode::int
    """

    try:
        used_results = execute_query(sql)
        used_codes = set(row["stockcode"] for row in used_results)

        # Find unused codes
        unused_codes = [code for code in range(1, 1000) if code not in used_codes]
    except Exception as ex:
        current_app.logger.error(
            f"Error in freecodesunder1000.asp: {ex}", exc_info=True
        )
        unused_codes = []

    return render_template(
        "dbpub/freecodesunder1000.html",
        unused_codes=unused_codes,
        count=len(unused_codes),
    )


# Total Returns notes


@bp.route("/TRnotes.asp")
def tr_notes():
    """
    About Webb-site Total Returns - explanatory page
    This is a static informational page
    """
    return render_template("dbpub/tr_notes.html")


# Rights issues and open offers


@bp.route("/rightsoo.asp")
def rightsoo():
    """
    Rights issues and open offers listing.
    Matches ASP: eventType IN (2,8) with cancelDate, listing date, and market filters.
    Query params: sort, t (r=rights, o=open offer, b=both), e (m=Main, g=GEM, b=both)
    """
    sort_param = get_str("sort", "annddn")
    t = get_str("t", "b")
    e = get_str("e", "b")

    # Sort mapping matching ASP exactly
    order_by_map = {
        "anndup": "e.announced, e.exdate",
        "stckup": "o.name1, e.announced DESC",
        "stckdn": "o.name1 DESC, e.announced DESC",
        "exdtdn": "e.exdate DESC, e.announced DESC",
        "exdtup": "e.exdate, e.announced",
        "paydtdn": "e.acceptdate DESC, e.announced DESC",
        "paydtup": "e.acceptdate, e.announced",
        "adjudn": "e.adjust DESC, e.announced DESC",
        "adjuup": "e.adjust, e.announced DESC",
        "ratiup": "ratio, e.announced DESC",
        "ratidn": "ratio DESC, e.announced DESC",
        "codeup": "sl.stockcode, e.exdate DESC",
        "codedn": "sl.stockcode DESC, e.exdate DESC",
        "annddn": "e.announced DESC, e.exdate DESC, o.name1",
    }
    order_by = order_by_map.get(sort_param, order_by_map["annddn"])
    if sort_param not in order_by_map:
        sort_param = "annddn"

    # Event type filter: 2=Rights issue shares, 8=Open offer shares
    type_filter_map = {"r": "= 2", "o": "= 8"}
    type_sql = type_filter_map.get(t, "IN (2, 8)")
    if t not in ("r", "o"):
        t = "b"

    # Market filter: 1=Main Board, 20=GEM
    market_filter_map = {"m": "= 1", "g": "= 20"}
    market_sql = market_filter_map.get(e, "IN (1, 20)")
    if e not in ("m", "g"):
        e = "b"

    sql = f"""
        SELECT e.eventid, ct.change, e.announced, e.exdate, o.name1,
               st.typeshort, e.issueid,
               CASE WHEN e.old <> 0 THEN e.new::numeric / e.old ELSE NULL END AS ratio,
               e.adjust, e.acceptdate, sl.stockcode
        FROM enigma.events e
        JOIN enigma.issue i ON e.issueid = i.id1
        JOIN enigma.organisations o ON i.issuer = o.personid
        JOIN enigma.capchangetypes ct ON e.eventtype = ct.capchangetype
        JOIN enigma.sectypes st ON i.typeid = st.typeid
        JOIN enigma.stocklistings sl ON i.id1 = sl.issueid
        WHERE e.canceldate IS NULL
          AND sl.stockexid {market_sql}
          AND (sl.firsttradedate IS NULL OR sl.firsttradedate <= e.announced)
          AND (sl.delistdate IS NULL OR sl.delistdate > e.announced)
          AND e.eventtype {type_sql}
        ORDER BY {order_by}
    """

    try:
        results = execute_query(sql)
    except Exception as ex:
        current_app.logger.error(f"Error in rightsoo.asp: {ex}", exc_info=True)
        results = []

    return render_template(
        "dbpub/rightsoo.html", events=results, sort=sort_param, t=t, e=e
    )


# Stock distribution by board lot


@bp.route("/HKstocksByBoardLot.asp")
def hk_stocks_by_board_lot():
    """
    Distribution of HK stocks by board lot size
    Replicates MySQL view hkstocksbyboardlot which aggregates from hkmarketcapperstock.
    The boardlot column is in enigma.hkexdata, not enigma.issue.
    Filters to ordinary shares of HK-listed companies quoted in HK$ only
    (matching currentlistedshareshk view logic).
    """
    sql = """
        SELECT
            h.boardlot,
            COUNT(h.stockcode) AS stocks,
            SUM(h.nomprice * COALESCE(il.outstanding, 0)) / 1000000.0 AS mcapm,
            SUM(COALESCE(il.outstanding, 0)) AS shares
        FROM enigma.hkexdata h
        JOIN enigma.issue i ON h.issueid = i.id1
        JOIN enigma.stocklistings sl ON i.id1 = sl.issueid
        LEFT JOIN enigma.issuedlatest il ON h.issueid = il.issueid
        WHERE sl.stockexid IN (1, 20, 22)
          AND i.typeid NOT IN (1, 2, 5, 40, 41, 46)
          AND (i.sehkcurr IS NULL OR i.sehkcurr = 0)
          AND (sl.firsttradedate IS NULL OR sl.firsttradedate <= CURRENT_DATE)
          AND (sl.delistdate IS NULL OR sl.delistdate > CURRENT_DATE)
          AND h.boardlot IS NOT NULL
        GROUP BY h.boardlot
        ORDER BY h.boardlot
    """

    try:
        results = execute_query(sql)
        total = sum(row["stocks"] for row in results)
    except Exception as ex:
        current_app.logger.error(
            f"Error in HKstocksByBoardLot.asp: {ex}", exc_info=True
        )
        results = []
        total = 0

    return render_template(
        "dbpub/hkstocksbyboardlot.html", board_lots=results, total=total
    )


# HK companies incorporated per year


# 17,000 rows take 340 ms to render on every request; 500 take about 15 ms.
DIRECTORS_PER_PAGE = 500
DIRECTOR_DATES_KEPT = 50  # a dated list is about 1 MB on disk


@bp.route("/dirsHKPerPerson.asp")
def dirs_hk_per_person():
    """
    Directors per person at a snapshot date
    Port of dirsHKPerPerson.asp - shows directors of HK-listed companies
    Query params: d (snapshot date), sort
    """
    from datetime import date
    from webbsite.asp_helpers import get_str, mobile, sl

    # Get snapshot date with validation (1990-01-01 to today)
    d_str = get_str("d", "")
    if d_str:
        try:
            d = date.fromisoformat(d_str)
            # Validate range
            if d < date(1990, 1, 1):
                d = date(1990, 1, 1)
            elif d > date.today():
                d = date.today()
            d_str = d.isoformat()
        except ValueError:
            d = date.today()
            d_str = d.isoformat()
    else:
        d = date.today()
        d_str = d.isoformat()

    snap_year = d.year

    # Get sort parameter
    sort_param = get_str("sort", "cntdn")
    # Sorts mirror the ASP's ORDER BY; text sorts on database ordinals.
    order_by_map = {
        "cntdn": [("numseats", True), ("o_name", False)],
        "cntup": [("numseats", False), ("yob", False), ("o_name", False)],
        "inedn": [("ined", True), ("o_name", False)],
        "ineup": [("ined", False), ("yob", False), ("o_name", False)],
        "namup": [("o_name", False)],
        "namdn": [("o_name", True)],
        "sexno": [("o_sex", False), ("numseats", True), ("o_name", False)],
        "sexna": [("o_sex", False), ("o_name", False)],
        "agedn": [("yob", False), ("numseats", True), ("o_name", False)],
        "ageup": [("yob", True), ("o_name", False)],
    }
    sort_spec = order_by_map.get(sort_param, order_by_map["cntdn"])
    name = "name1 || COALESCE(', ' || name2, '') || COALESCE(' ' || cName, '')"

    # Port of HKdirsPerPerson stored procedure - inline SQL for PostgreSQL
    sql = f"""
        SELECT
            director,
            {name} AS name,
            COUNT(company) AS numSeats,
            SUM(CASE WHEN status = 3 THEN 1 ELSE 0 END) AS INED,
            YOB,
            sex,
            {ordinal(name, "o_name")},
            {ordinal("sex", "o_sex")}
        FROM (
            SELECT DISTINCT issuer
            FROM enigma.issue
            JOIN enigma.stocklistings ON issue.id1 = stocklistings.issueid
            WHERE stockexid IN (1, 20)
              AND typeid NOT IN (1, 2, 40, 41, 46)
              AND (firsttradedate IS NULL OR firsttradedate <= %s)
              AND (delistdate IS NULL OR delistdate > %s)
        ) AS t1
        JOIN enigma.directorships ON t1.issuer = directorships.company
        JOIN enigma.people ON directorships.director = people.personid
        JOIN enigma.positions ON directorships.positionid = positions.positionid
        WHERE positions.rank = 1
          AND (apptdate IS NULL OR apptdate <= %s)
          AND (resdate IS NULL OR resdate > %s)
        GROUP BY director, name1, name2, cName, YOB, sex
    """

    try:
        def compute():
            return execute_query(sql, (d_str,) * 4, timeout_s=30)

        # Each page of a date reads the whole list, so another date is kept too: 35
        # pages must not mean 35 runs of a query taking 400 ms to 3 s.
        directors = sort_rows(
            _today_or_live("dirshkperperson", d, compute) if d == date.today() else
            precomputed("dirshkperpersondated", d_str, ("enigma", "today"), compute,
                        module=__name__, max_entries=DIRECTOR_DATES_KEPT),
            sort_spec)
        page = current_page(directors, DIRECTORS_PER_PAGE)

        # Build sort links using sl() helper
        base_url = f"/dbpub/dirsHKPerPerson.asp?d={d_str}"
        sort_links = {
            "name": sl("Name", "namup", "namdn", sort_param, base_url),
            "count": sl("No.<br>of<br>seats", "cntdn", "cntup", sort_param, base_url),
            "ined": sl("No.<br>INED", "inedn", "ineup", sort_param, base_url),
            "sex": sl("Sex", "sexno", "sexna", sort_param, base_url),
            "age": sl(f"Age in<br>{snap_year}", "agedn", "ageup", sort_param, base_url),
        }

        # Calculate ages
        for director in page.rows:
            if director["yob"]:
                director["age"] = snap_year - director["yob"]
            else:
                director["age"] = None

        return render_template(
            "dbpub/dirs_hk_per_person.html",
            title=f"HK-listed directorships per person at {d_str}",
            page=page,
            d=d_str,
            snap_year=snap_year,
            sort=sort_param,
            sort_links=sort_links,
            mobile_alert=mobile(3),
        )
    except HTTPException:
        raise  # a page past the end is a 404, not a failure
    except Exception as e:
        current_app.logger.error(f"Error in dirs_hk_per_person: {e}")
        abort(500)


# Gem graduates - performance since transfer from GEM to Main Board


@bp.route("/gemgrads.asp")
def gemgrads():
    """
    Performance of companies that graduated from GEM to Main Board
    Shows total returns since transfer date
    """
    # Query companies that transferred from GEM to Main
    sql = """
        SELECT
            o.personid,
            o.name1 as name,
            MIN(mb.firsttradedate) as main_date,
            MAX(gem.finaltradedate) as gem_date,
            (SELECT MIN(sl.stockcode)
             FROM enigma.stocklistings sl
             JOIN enigma.issue i ON sl.issueid = i.id1
             WHERE i.issuer = o.personid
               AND sl.stockexid = 1
               AND sl."2ndCtr" = FALSE
            ) as code
        FROM enigma.organisations o
        JOIN enigma.issue i ON o.personid = i.issuer
        JOIN enigma.stocklistings mb ON i.id1 = mb.issueid AND mb.stockexid = 1
        JOIN enigma.stocklistings gem ON i.id1 = gem.issueid AND gem.stockexid = 20
        WHERE gem.finaltradedate IS NOT NULL
          AND mb.firsttradedate > gem.finaltradedate
        GROUP BY o.personid, o.name1
        ORDER BY main_date DESC
        LIMIT 200
    """

    try:
        results = execute_query(sql)
    except Exception as ex:
        current_app.logger.error(f"Error in gemgrads.asp: {ex}", exc_info=True)
        results = []

    return render_template("dbpub/gemgrads.html", companies=results)


# Reporting speed - time from year-end to results announcement


@bp.route("/reportspeed.asp")
def reportspeed():
    """
    Reporting speed analysis
    Time between financial year-end and results announcement
    Query params: y (year), sort
    """
    from datetime import date
    from webbsite.asp_helpers import get_int, get_str

    y = get_int("y", date.today().year - 1)
    sort_param = get_str("sort", "speedup")

    order_by_map = {
        "speedup": "yearendmonth, o.name1",
        "speeddn": "yearendmonth DESC, o.name1",
        "nameup": "o.name1",
        "namedn": "o.name1 DESC",
        "codeup": "code",
        "codedn": "code DESC",
    }
    order_by = order_by_map.get(sort_param, order_by_map["speedup"])

    # Query reporting speed - lists companies with year-end month info
    sql = f"""
        SELECT
            o.personid,
            o.name1,
            od.yearendmonth,
            (SELECT MIN(sl.stockcode)
             FROM enigma.stocklistings sl
             JOIN enigma.issue i ON sl.issueid = i.id1
             WHERE i.issuer = o.personid
               AND sl."2ndCtr" = FALSE
               AND (sl.delistdate IS NULL OR sl.delistdate > CURRENT_DATE)
            ) as code
        FROM enigma.organisations o
        JOIN enigma.orgdata od ON o.personid = od.personid
        JOIN enigma.listedcoshk lc ON o.personid = lc.personid
        WHERE od.yearendmonth IS NOT NULL
        ORDER BY {order_by}
    """

    results = execute_query(sql)

    return render_template(
        "dbpub/reportspeed.html", companies=results, y=y, sort=sort_param
    )


# HK Companies incorporated by year/month/day and type


@bp.route("/auditorchanges.asp")
def auditorchanges():
    """Changes of auditors for current HK-listed companies"""
    from webbsite.asp_helpers import get_str
    from webbsite.db import execute_query
    from flask import render_template

    sort_param = get_str("sort", "sdatdn")

    # Build order by clause
    order_by_map = {
        "sdatup": "sortdate",
        "sdatdn": "sortdate DESC",
        "anamup": "advname, sortdate DESC",
        "anamdn": "advname DESC, sortdate DESC",
        "cnamup": "coname, sortdate DESC",
        "cnamdn": "coname DESC, sortdate DESC",
    }
    order_by = order_by_map.get(sort_param, "sortdate DESC")

    # Query auditor changes - this uses a view that should exist
    sql = f"""
        SELECT
            "add",
            rem,
            company,
            coname,
            advname,
            sortdate
        FROM enigma.auditorchanges
        ORDER BY {order_by}
    """

    try:
        results = execute_query(sql)
    except Exception as ex:
        current_app.logger.error(f"Error in auditorchanges.asp: {ex}", exc_info=True)
        results = []

    return render_template(
        "dbpub/auditorchanges.html", changes=results, sort=sort_param
    )


# HK monthly incorporations and dissolutions


@bp.route("/hksols.asp")
def hksols():
    """List of HK solicitors in HK law firms - uses Law Society tables"""
    from webbsite.asp_helpers import get_str, get_int
    from webbsite.db import execute_query
    from flask import render_template

    sort_param = get_str("sort", "admup")
    p = get_int("p", 0)  # Role filter: 0=All, 1-5=specific lsroles
    if not 1 <= p <= 5:
        p = 0

    # Sorts mirror the ASP's ORDER BY (orgdn really is "oname, admhk"); text
    # sorts on database ordinals.
    order_by_map = {
        "humup": [("o_p", False), ("o_o", False)],
        "humdn": [("o_p", True), ("o_o", False)],
        "orgup": [("o_o", False), ("o_role", False), ("o_p", False)],
        "orgdn": [("o_o", False), ("o_adm", False), ("o_p", False)],
        "admup": [("o_adm", False), ("o_p", False), ("o_o", False)],
        "admdn": [("o_adm", True), ("o_p", False), ("o_o", False)],
        "ageup": [("age", False), ("o_p", False), ("o_o", False)],
        "agedn": [("age", True), ("o_p", False), ("o_o", False)],
        "rolup": [("o_role", False), ("o_p", False), ("o_o", False)],
        "roldn": [("o_role", True), ("o_o", False), ("o_p", False)],
    }
    sort_spec = order_by_map.get(sort_param, order_by_map["admup"])

    pname = "CASE WHEN p.name2 IS NULL THEN p.name1 ELSE p.name1 || ', ' || p.name2 END"
    sql = f"""
        SELECT enigma.msdateacc(lp.admhk, 2) AS admhk,
               o.personid AS orgid, o.name1 AS oname,
               p.personid AS pid,
               {pname} AS pname,
               lr.lstxt,
               EXTRACT(YEAR FROM CURRENT_DATE)::int - p.yob AS age,
               {ordinal("enigma.msdateacc(lp.admhk, 2)", "o_adm")},
               {ordinal("o.name1", "o_o")},
               {ordinal(pname, "o_p")},
               {ordinal("lr.lstxt", "o_role")}
        FROM enigma.lsposts ps
        JOIN enigma.lsppl lp ON ps.lsppl = lp.lsid
        JOIN enigma.lsorgs lo ON ps.lsorg = lo.lsid
        JOIN enigma.lsroles lr ON ps.post = lr.id
        JOIN enigma.organisations o ON lo.personid = o.personid
        JOIN enigma.people p ON lp.personid = p.personid
        WHERE NOT ps.dead{" AND ps.post = %s" if p else ""}
    """

    # Every live Law Society post (1.3 s): once per data version and year (the
    # age column), sorted per request. The title and dropdown ride along.
    def compute():
        title = "All solicitors"
        if p:
            role = execute_query("SELECT lstxt FROM enigma.lsroles WHERE id = %s", (p,))
            if role:
                title = role[0]["lstxt"] + "s"
        roles = execute_query("SELECT id, lstxt FROM enigma.lsroles WHERE id <> 4 ORDER BY id")
        return {"title": title, "roles": roles,
                "rows": execute_query(sql, (p,) if p else None, timeout_s=30)}

    try:
        data = precomputed("hksols", f"p{p}", ("enigma", "year"), compute, module=__name__)
        title, roles = data["title"], data["roles"]
        results = sort_rows(data["rows"], sort_spec)
    except Exception as ex:
        current_app.logger.error(f"Error in hksols.asp: {ex}", exc_info=True)
        title, roles, results = "All solicitors", [], []

    return render_template(
        "dbpub/hksols.html",
        # This template prints every key of a row: the sort ordinals stay out.
        solicitors=[{k: v for k, v in r.items() if not k.startswith("o_")} for r in results],
        sort=sort_param,
        p=p,
        title=title + " in HK law firms",
        roles=roles,
    )


# HK solicitor firms


@bp.route("/hksolfirms.asp")
def hksolfirms():
    """List of HK solicitor firms - uses Law Society tables"""
    from webbsite.asp_helpers import get_str
    from webbsite.db import execute_query
    from flask import render_template

    sort_param = get_str("sort", "cntdn")

    order_by_map = {
        "namup": "o.name1",
        "namdn": "o.name1 DESC",
        "cntdn": "cnt DESC, o.name1",
        "cntup": "cnt, o.name1",
    }
    order_by = order_by_map.get(sort_param, "cnt DESC, o.name1")

    sql = f"""
        SELECT o.name1, o.personid, COUNT(*) AS cnt
        FROM enigma.lsposts ps
        JOIN enigma.lsorgs lo ON ps.lsorg = lo.lsid
        JOIN enigma.organisations o ON lo.personid = o.personid
        WHERE NOT ps.dead
        GROUP BY o.personid, o.name1
        ORDER BY {order_by}
    """

    try:
        results = execute_query(sql)
    except Exception as ex:
        current_app.logger.error(f"Error in hksolfirms.asp: {ex}", exc_info=True)
        results = []

    return render_template("dbpub/hksolfirms.html", firms=results, sort=sort_param)


# HK solicitors admitted in HK


@bp.route("/hksolsadmhk.asp")
def hksolsadmhk():
    """
    HK solicitors by year of admission to HK with Google Charts

    Shows distribution of solicitors currently in HK law firms by their
    year of admission to Hong Kong. Includes role filter (partner, consultant, etc.)
    """
    from webbsite.asp_helpers import get_int
    from webbsite.db import execute_query
    from flask import render_template, current_app

    # Get role filter parameter (0 = all, 1-5 = specific role)
    p = get_int("p", 0)

    # Build SQL filter for role
    role_filter = ""
    role_name = "All solicitors"
    if p > 0:
        role_filter = " AND post = %s"
        try:
            role_result = execute_query(
                "SELECT lstxt FROM enigma.lsroles WHERE id = %s", (p,)
            )
            if role_result:
                role_name = role_result[0]["lstxt"] + "s"
        except Exception:
            pass

    # Get total count
    try:
        if p > 0:
            total_count = execute_query(
                "SELECT COUNT(DISTINCT lsppl) FROM enigma.lsposts WHERE NOT dead AND post = %s",
                (p,),
            )[0]["count"]
        else:
            total_count = execute_query(
                "SELECT COUNT(DISTINCT lsppl) FROM enigma.lsposts WHERE NOT dead"
            )[0]["count"]
    except Exception:
        total_count = 0

    # Get data grouped by year of admission
    try:
        if p > 0:
            results = execute_query(
                """
                SELECT EXTRACT(YEAR FROM admhk) AS year,
                       COUNT(DISTINCT lsppl) AS count
                FROM enigma.lsposts ps
                JOIN enigma.lsppl p ON ps.lsppl = p.lsid
                WHERE NOT ps.dead AND post = %s
                GROUP BY EXTRACT(YEAR FROM admhk)
                ORDER BY year
            """,
                (p,),
            )
        else:
            results = execute_query(
                """
                SELECT EXTRACT(YEAR FROM admhk) AS year,
                       COUNT(DISTINCT lsppl) AS count
                FROM enigma.lsposts ps
                JOIN enigma.lsppl p ON ps.lsppl = p.lsid
                WHERE NOT ps.dead
                GROUP BY EXTRACT(YEAR FROM admhk)
                ORDER BY year
            """
            )
    except Exception as ex:
        current_app.logger.error(f"Error in hksolsadmhk.asp: {ex}", exc_info=True)
        results = []

    # Get role options for dropdown
    try:
        roles = execute_query(
            "SELECT id, lstxt FROM enigma.lsroles WHERE id <> 4 ORDER BY id"
        )
    except Exception:
        roles = []

    return render_template(
        "dbpub/hksolsadmhk.html",
        results=results,
        p=p,
        role_name=role_name,
        total_count=total_count,
        roles=roles,
    )


# HK solicitors admitted overseas


@bp.route("/hksolsadmos.asp")
def hksolsadmos():
    """
    HK solicitors admitted to overseas jurisdictions

    Shows HK solicitors grouped by overseas jurisdiction where they've also
    been admitted. Displays counts of lawyers admitted before/after HK admission.
    """
    from webbsite.asp_helpers import get_str
    from webbsite.db import execute_query
    from flask import render_template, current_app

    sort_param = get_str("sort", "cntdn")

    # Determine sort order
    sort_orders = {
        "jurup": "jur",
        "jurdn": "jur DESC",
        "cntup": "cnt, jur",
        "cntdn": "cnt DESC, friendly",
        "befdn": "bef DESC, jur",
        "befup": "bef, jur",
        "aftdn": "aft DESC, jur",
        "aftup": "aft, jur",
        "shrdn": "share DESC, jur",
        "shrup": "share, jur",
    }
    ob = sort_orders.get(sort_param, "cnt DESC, friendly")
    if sort_param not in sort_orders:
        sort_param = "cntdn"

    # Query overseas admissions grouped by jurisdiction
    try:
        results = execute_query(
            f"""
            SELECT d.id AS domid,
                   d.friendly AS jur,
                   COUNT(*) AS cnt,
                   SUM(CASE WHEN a.adm < p.admhk THEN 1 ELSE 0 END) AS bef,
                   SUM(CASE WHEN a.adm >= p.admhk THEN 1 ELSE 0 END) AS aft,
                   SUM(CASE WHEN a.adm < p.admhk THEN 1 ELSE 0 END)::FLOAT / COUNT(*) AS share
            FROM enigma.lsppl p
            JOIN enigma.lsadm a ON p.lsid = a.lsid
            JOIN enigma.lsdoms ld ON a.lsdom = ld.lsdom
            JOIN enigma.domiciles d ON ld.domid = d.id
            WHERE NOT p.dead
            GROUP BY d.id, d.friendly
            ORDER BY {ob}
        """
        )
    except Exception as ex:
        current_app.logger.error(f"Error in hksolsadmos.asp: {ex}", exc_info=True)
        results = []

    return render_template("dbpub/hksolsadmos.html", results=results, sort=sort_param)


# HK solicitors by overseas domicile


@bp.route("/hksolsdom.asp")
def hksolsdom():
    """
    HK solicitors admitted to a specific overseas jurisdiction

    Shows list of HK solicitors who have also been admitted to the selected
    overseas jurisdiction, with admission dates for both.
    """
    from webbsite.asp_helpers import get_int, get_str
    from webbsite.db import execute_query
    from flask import render_template, current_app

    dom = get_int("dom", 116)  # Default to England & Wales
    sort_param = get_str("sort", "nameup")

    # Get jurisdiction name
    jurisdiction = "Unknown"
    try:
        result = execute_query(
            "SELECT friendly FROM enigma.domiciles WHERE id = %s", (dom,)
        )
        if result:
            jurisdiction = result[0]["friendly"]
    except Exception:
        pass

    # Determine sort order
    sort_orders = {
        "admoup": "adm, name",
        "admodn": "adm DESC, name",
        "admhup": "admhk, name",
        "admhdn": "admhk DESC, name",
        "namedn": "name DESC, admhk DESC",
        "nameup": "name, admhk",
    }
    ob = sort_orders.get(sort_param, "name, admhk")
    if sort_param not in sort_orders:
        sort_param = "nameup"

    # Get solicitors admitted to this jurisdiction
    try:
        results = execute_query(
            f"""
            SELECT DISTINCT
                p.personid,
                p.admhk,
                a.adm AS admos,
                CASE
                    WHEN p.cname IS NOT NULL AND p.cname <> ''
                    THEN COALESCE(p.name1, '') || COALESCE(', ' || p.name2, '') || ' ' || p.cname
                    ELSE COALESCE(p.name1, '') || COALESCE(', ' || p.name2, '')
                END AS name
            FROM enigma.lsppl p
            JOIN enigma.lsadm a ON p.lsid = a.lsid
            JOIN enigma.lsdoms ld ON a.lsdom = ld.lsdom
            JOIN enigma.domiciles d ON ld.domid = d.id
            WHERE NOT p.dead
              AND d.id = %s
            ORDER BY {ob}
        """,
            (dom,),
        )
    except Exception as ex:
        current_app.logger.error(f"Error in hksolsdom.asp: {ex}", exc_info=True)
        results = []

    # Get list of jurisdictions for dropdown
    try:
        jurisdictions = execute_query(
            """
            SELECT DISTINCT d.id AS domid, d.friendly
            FROM enigma.lsppl p
            JOIN enigma.lsadm a ON p.lsid = a.lsid
            JOIN enigma.lsdoms ld ON a.lsdom = ld.lsdom
            JOIN enigma.domiciles d ON ld.domid = d.id
            WHERE NOT p.dead
            ORDER BY d.friendly
        """
        )
    except Exception:
        jurisdictions = []

    return render_template(
        "dbpub/hksolsdom.html",
        results=results,
        dom=dom,
        jurisdiction=jurisdiction,
        jurisdictions=jurisdictions,
        sort=sort_param,
    )


# HK solicitors employer search


@bp.route("/hksolemps.asp")
def hksolemps():
    """Non-law firm employers of HK solicitors - uses lsjobs/lsemps tables"""
    from webbsite.asp_helpers import get_str
    from webbsite.db import execute_query
    from flask import render_template

    sort_param = get_str("sort", "cntdn")

    order_by_map = {
        "orgup": "o.name1",
        "orgdn": "o.name1 DESC",
        "cntup": "cnt, o.name1",
        "cntdn": "cnt DESC, o.name1",
    }
    order_by = order_by_map.get(sort_param, "cnt DESC, o.name1")

    sql = f"""
        SELECT o.name1, o.personid, COUNT(*) AS cnt
        FROM enigma.lsjobs j
        JOIN enigma.lsemps e ON j.empid = e.id
        JOIN enigma.organisations o ON e.personid = o.personid
        WHERE NOT j.dead
        GROUP BY e.personid, o.personid, o.name1
        ORDER BY {order_by}
    """

    try:
        results = execute_query(sql)
    except Exception as ex:
        current_app.logger.error(f"Error in hksolemps.asp: {ex}", exc_info=True)
        results = []

    return render_template("dbpub/hksolemps.html", employers=results, sort=sort_param)


# Company index by letter


@bp.route("/indexhk.asp")
def indexhk():
    """
    HK company index - companies with articles starting with given letter

    Query params: p=<letter> (or "0" for numeric start)

    Workflow:
    1. Get letter from query param 'p'
    2. Query HK-listed companies with articles starting with that letter
    3. Query HK-delisted companies with articles starting with that letter
    4. Display both lists with links to articles

    Tables used: enigma.listedcoshk, listedcoshkever, enigma.organisations, personstories
    """
    # Single index letter ("A"-"Z") or "0" for numeric starts.
    p = request.args.get("p", "")[:1]
    if p and not p.isalnum():
        p = ""

    title = f"Reports on companies: names starting with: {p}"
    listed_companies = []
    delisted_companies = []

    if not p:
        return render_template(
            "dbpub/indexhk.html",
            title=title,
            p=p,
            listed_companies=listed_companies,
            delisted_companies=delisted_companies,
        )

    # Build WHERE clause based on parameter. Qualify name1 with the organisations
    # alias: the listedcoshk/listedcoshkever views also expose name1, so an
    # unqualified reference is ambiguous.
    if p == "0":
        # Numeric starts
        where_clause = "LEFT(o.name1,1) >= '0' AND LEFT(o.name1,1) <= '9'"
        params = None
    else:
        # Letter starts. p is one alphanumeric char, so no LIKE wildcard to escape.
        where_clause = "o.name1 LIKE %s"
        params = (p + "%",)

    try:
        # HK-listed companies with articles
        listed_query = f"""
            SELECT DISTINCT lc.personid AS issuer, o.name1 AS name
            FROM enigma.listedcoshk lc
            JOIN enigma.organisations o ON lc.personid = o.personid
            JOIN enigma.personstories ps ON lc.personid = ps.personid
            WHERE {where_clause}
            ORDER BY name
        """
        listed_companies = execute_query(listed_query, params)

        # HK-delisted companies (no personstories join - shows all, not just with articles)
        delisted_query = f"""
            SELECT DISTINCT lce.personid AS issuer, o.name1 AS name
            FROM enigma.listedcoshkever lce
            JOIN enigma.organisations o ON lce.personid = o.personid
            WHERE lce.personid NOT IN (SELECT personid FROM enigma.listedcoshk)
              AND {where_clause}
            ORDER BY name
        """
        delisted_companies = execute_query(delisted_query, params)

    except Exception as e:
        # Surface DB errors loudly (global 500/timeout handlers render the page)
        # rather than masking them as an empty result set.
        current_app.logger.error(f"Error in indexhk for p={p}: {e}", exc_info=True)
        raise

    return render_template(
        "dbpub/indexhk.html",
        title=title,
        p=p,
        listed_companies=listed_companies,
        delisted_companies=delisted_companies,
    )


# Government quarantine data


@bp.route("/qt.asp")
def qt():
    """
    Hong Kong Quarantine Centre statistics (COVID-19 related)

    Query params:
    - q: Quarantine centre ID (0 = total across all centres)

    Tables: enigma.qt, enigma.qtcentres, enigma.qtbytype
    """
    from webbsite.asp_helpers import get_int
    from webbsite.db import execute_query
    from flask import render_template

    q = get_int("q", 0)

    # Get latest date in qt table
    max_date_result = execute_query("SELECT MAX(d) AS maxd FROM enigma.qt")
    max_date = max_date_result[0]["maxd"] if max_date_result and max_date_result[0]["maxd"] else None

    # Get list of quarantine centres (with usage flag based on latest date)
    if max_date:
        qtcs = execute_query(
            """
            SELECT * FROM (
                SELECT 0 AS ID, 'Total' AS name, false AS inUse
                UNION
                SELECT qc.id, qc.name,
                       CASE WHEN qt.capUnit IS NOT NULL THEN true ELSE false END AS inUse
                FROM enigma.qtcentres qc
                LEFT JOIN enigma.qt qt ON qc.id = qt.qtID AND qt.d = %s
            ) t
            ORDER BY ID <> 0, name
            """,
            (max_date,)
        )
    else:
        qtcs = execute_query(
            """
            SELECT * FROM (
                SELECT 0 AS ID, 'Total' AS name, false AS inUse
                UNION
                SELECT ID, name, false AS inUse
                FROM enigma.qtcentres
            ) t
            ORDER BY ID <> 0, name
            """
        )

    # Get name of selected centre
    qtc_name_result = execute_query(
        """
        SELECT name FROM (
            SELECT 0 AS ID, 'Total' AS name
            UNION
            SELECT ID, name FROM enigma.qtcentres
        ) t1
        WHERE ID = %s
        """,
        (q,)
    )
    qtc_name = qtc_name_result[0]["name"] if qtc_name_result else "Unknown"

    # Get time series data
    if q == 0:
        # Total across all centres
        data = execute_query(
            """
            SELECT t1.d, t1.capunit, t1.pax, t1.useUnit, t1.availUnit,
                   bt.CC, t1.pax - bt.CC AS other, bt.cumCC
            FROM (
                SELECT d,
                       SUM(capunit) AS capunit,
                       SUM(pax) AS pax,
                       SUM(useUnit) AS useUnit,
                       SUM(availUnit) AS availUnit
                FROM enigma.qt
                GROUP BY d
            ) t1
            JOIN enigma.qtbytype bt ON t1.d = bt.d
            ORDER BY d
            """
        )
    else:
        # Individual centre
        data = execute_query(
            """
            SELECT d, capunit, pax, useUnit, availUnit
            FROM enigma.qt
            WHERE qtID = %s
            ORDER BY d
            """,
            (q,)
        )

    title = f"Quarantine: {qtc_name}"

    return render_template(
        "dbpub/qt.html",
        title=title,
        qtc_name=qtc_name,
        qtcs=qtcs,
        data=data,
        selected_q=q,
        max_date=max_date
    )


# Judgments database


@bp.route("/judgments.asp")
def judgments():
    """
    Legal judgments database browser

    Filters: court (c), case type (t), year (y), month (m), day (d), sort
    Shows judgments from Hong Kong courts
    """
    from webbsite.asp_helpers import get_int
    from webbsite.db import execute_query
    from flask import render_template
    from datetime import datetime

    # Get filter parameters
    y = get_int("y", 0)
    m = get_int("m", 0) if y > 0 else 0
    d = get_int("d", 0) if m > 0 else 0
    c = get_int("c", 0)  # court ID
    t = get_int("t", 0)  # case type ID
    sort_param = request.args.get("sort", "jddn")

    limit = 1000

    # Sort mappings
    sort_mappings = {
        "jddn": "jdate DESC, caseyear, caseseq",
        "jdup": "jdate, caseyear, caseseq",
        "psup": "parties, jdate DESC",
        "psdn": "parties DESC, jdate",
        "cnup": "casenum, jdate DESC",
        "cndn": "casenum DESC, jdate",
        "ncup": "neutcit, jdate DESC",
        "ncdn": "neutcit DESC, jdate",
        "rpdn": "rep DESC, casenum, jdate DESC",
        "rpup": "rep, casenum, jdate",
    }
    ob = sort_mappings.get(sort_param, "jdate DESC, caseyear, caseseq")

    # Get list of courts for dropdown
    courts = execute_query("SELECT id, des FROM enigma.courts ORDER BY des")

    # Get case types for selected court
    case_types = []
    ct_name = ""
    type_name = ""
    if c > 0:
        ct_result = execute_query("SELECT des FROM enigma.courts WHERE id = %s", (c,))
        if ct_result:
            ct_name = ct_result[0]["des"]
        case_types = execute_query(
            "SELECT id, des FROM enigma.casetypes WHERE courtid = %s ORDER BY des", (c,)
        )
        # Validate case type matches court
        if t > 0 and case_types:
            type_result = execute_query(
                "SELECT des FROM enigma.casetypes WHERE id = %s AND courtid = %s",
                (t, c),
            )
            if type_result:
                type_name = type_result[0]["des"]
            else:
                t = 0  # Reset if mismatch

    # Build SQL query
    sql = """
        SELECT j.jdate, j.dis, j.casenum, j.neutcit, j.parties,
               t.des AS tdes, c.des AS cdes, j.rv, j.rs, j.rep,
               j.caseyear, j.caseseq
        FROM enigma.judgments j
        JOIN enigma.casetypes t ON j.casetype = t.id
        JOIN enigma.courts c ON t.courtid = c.id
        WHERE 1=1
    """
    params = []

    # Date filters
    if y > 0:
        sql += " AND EXTRACT(YEAR FROM j.jdate) = %s"
        params.append(y)
        if m > 0:
            sql += " AND EXTRACT(MONTH FROM j.jdate) = %s"
            params.append(m)
            if d > 0:
                sql += " AND EXTRACT(DAY FROM j.jdate) = %s"
                params.append(d)

    # Court and case type filters
    if c > 0:
        sql += " AND t.courtid = %s"
        params.append(c)
        if t > 0:
            sql += " AND j.casetype = %s"
            params.append(t)

    sql += f" ORDER BY {ob} LIMIT {limit}"

    # Execute query
    judgments_data = execute_query(sql, tuple(params)) if params else execute_query(sql)

    # Build title
    title = "Judgments"
    if c > 0:
        title += f" of {ct_name}"
    if y > 0:
        if d > 0:
            title += f" dated on {y:04d}-{m:02d}-{d:02d}"
        elif m > 0:
            title += f" dated in {y:04d}-{m:02d}"
        else:
            title += f" dated in {y:04d}"
    if type_name:
        title += f": {type_name}"

    return render_template(
        "dbpub/judgments.html",
        judgments_data=judgments_data,
        courts=courts,
        case_types=case_types,
        y=y,
        m=m,
        d=d,
        c=c,
        t=t,
        sort_param=sort_param,
        title=title,
        limit=limit,
        current_year=datetime.now().year,
    )


# Vaccination data


@bp.route("/ESStop.asp")
def esstop():
    """
    Employment Support Scheme top 5,000 recipients
    Shows statistics and top recipients by phase or both phases
    """
    p = get_int("p", 0)  # 0=both phases, 1=phase 1, 2=phase 2
    if p < 0 or p > 2:
        p = 0

    sort_param = get_str("sort", "amtdn")

    # Sorts as (field, descending), mirroring the ASP's ORDER BY; the name sorts
    # on its database ordinal (webbsite/precompute.py).
    sort_map = {
        "hdsup": [("hds", False), ("o_name", False)],
        "hdsdn": [("hds", True), ("o_name", False)],
        "namup": [("o_name", False)],
        "namdn": [("o_name", True)],
        "avgup": [("avg", False), ("o_name", False)],
        "avgdn": [("avg", True), ("o_name", False)],
        "amtup": [("amt", False), ("o_name", False)],
        "amtdn": [("amt", True), ("o_name", False)],
    }
    sort_spec = sort_map.get(sort_param, sort_map["amtdn"])

    o_name = ordinal("COALESCE(o.name1, t.name)", "o_name")

    # Every query reads the whole ESS table (7 s cold); it never changes, so
    # each phase is computed once per data version and sorted per request.
    def compute():
        # Statistics queries
        stats_data = []
        matched_stats = None
        claim_analysis = None

        if p == 0:
            # Statistics for both phases
            stats_data = execute_query(
                """
                SELECT phase, COUNT(*) AS cnt, SUM(amt) AS amt, SUM(heads) AS hds,
                       SUM(amt)::numeric / SUM(heads) AS avg
                FROM enigma.ess
                GROUP BY phase
                ORDER BY phase
            """
            )
        else:
            # Statistics for specific phase - matched vs unmatched
            total_stats = execute_query(
                """
                SELECT COUNT(*) AS cnt, SUM(amt) AS amt, SUM(heads) AS hds
                FROM enigma.ess
                WHERE phase = %s
            """,
                (p,),
            )

            matched_data = execute_query(
                """
                SELECT COUNT(*) AS cnt, SUM(amt) AS amt, SUM(heads) AS hds,
                       SUM(amt)::numeric / SUM(heads) AS avg
                FROM enigma.ess
                WHERE orgid IS NOT NULL AND phase = %s
            """,
                (p,),
            )

            if total_stats and matched_data:
                total = total_stats[0]
                matched = matched_data[0]
                matched_stats = {
                    "matched": matched,
                    "total": total,
                    "unmatched": {
                        "cnt": total["cnt"] - matched["cnt"],
                        "amt": total["amt"] - matched["amt"],
                        "hds": total["hds"] - matched["hds"],
                        "avg": (
                            (total["amt"] - matched["amt"])
                            / (total["hds"] - matched["hds"])
                            if (total["hds"] - matched["hds"]) > 0
                            else 0
                        ),
                    },
                }

            # Claim size analysis
            claim_analysis = execute_query(
                """
                SELECT
                    CASE
                        WHEN amt < 100000 THEN '<100k'
                        WHEN amt >= 100000 AND amt < 1000000 THEN '100k to <1m'
                        WHEN amt >= 1000000 AND amt < 10000000 THEN '1m to <10m'
                        WHEN amt >= 10000000 AND amt < 100000000 THEN '10m to <100m'
                        ELSE '>100m'
                    END AS amtrange,
                    MIN(CASE
                        WHEN amt < 100000 THEN 1
                        WHEN amt >= 100000 AND amt < 1000000 THEN 2
                        WHEN amt >= 1000000 AND amt < 10000000 THEN 3
                        WHEN amt >= 10000000 AND amt < 100000000 THEN 4
                        ELSE 5
                    END) AS sort_order,
                    COUNT(*) AS cnt,
                    SUM(amt) AS amt,
                    SUM(heads) AS hds,
                    SUM(amt)::numeric / NULLIF(SUM(heads), 0) AS avg
                FROM enigma.ess
                WHERE phase = %s
                GROUP BY amtrange
                ORDER BY sort_order
            """,
                (p,),
            )

        # Main query for top 5000
        # Build the queries differently to avoid ORDER BY inside UNION
        if p > 0:
            # Specific phase - simplified query
            sql = (
                f"""
                WITH top_ess AS (
                    SELECT orgid, NULL::text AS name, SUM(amt) AS amt, SUM(heads) AS hds
                    FROM enigma.ess
                    WHERE orgid IS NOT NULL AND phase = %s
                    GROUP BY orgid
                    UNION ALL
                    SELECT NULL, COALESCE(ename, cname), SUM(amt) AS amt, SUM(heads) AS hds
                    FROM enigma.ess
                    WHERE orgid IS NULL AND phase = %s
                    GROUP BY ename, cname
                )
                SELECT t.orgid, COALESCE(o.name1, t.name) AS name,
                       {o_name},
                       t.amt, t.hds,
                       (t.amt::numeric / NULLIF(t.hds, 0)) AS avg
                FROM (SELECT * FROM top_ess ORDER BY amt DESC LIMIT 5000) t
                LEFT JOIN enigma.organisations o ON t.orgid = o.personid
                """
            )
            top_data = execute_query(sql, (p, p), timeout_s=30)
        else:
            # Both phases - show p1/p2 indicators
            sql = (
                f"""
                WITH top_ess AS (
                    SELECT orgid, NULL::text AS name,
                           SUM(CASE WHEN phase=1 THEN 1 ELSE 0 END) AS p1,
                           SUM(CASE WHEN phase=2 THEN 1 ELSE 0 END) AS p2,
                           SUM(amt) AS amt,
                           AVG(hds) AS hds_avg
                    FROM (
                        SELECT orgid, phase, SUM(amt) AS amt, SUM(heads) AS hds
                        FROM enigma.ess
                        WHERE orgid IS NOT NULL
                        GROUP BY orgid, phase
                    ) t1
                    GROUP BY orgid
                    UNION ALL
                    SELECT NULL, COALESCE(ename, cname),
                           SUM(CASE WHEN phase=1 THEN 1 ELSE 0 END) AS p1,
                           SUM(CASE WHEN phase=2 THEN 1 ELSE 0 END) AS p2,
                           SUM(amt) AS amt,
                           AVG(hds) AS hds_avg
                    FROM (
                        SELECT ename, cname, phase, SUM(amt) AS amt, SUM(heads) AS hds
                        FROM enigma.ess
                        WHERE orgid IS NULL
                        GROUP BY ename, cname, phase
                    ) t2
                    GROUP BY ename, cname
                )
                SELECT t.orgid, COALESCE(o.name1, t.name) AS name,
                       {o_name},
                       t.amt, ROUND(t.hds_avg, 0) AS hds,
                       ROUND(t.amt::numeric / NULLIF(t.hds_avg, 0), 0) AS avg,
                       t.p1, t.p2
                FROM (SELECT * FROM top_ess ORDER BY amt DESC LIMIT 5000) t
                LEFT JOIN enigma.organisations o ON t.orgid = o.personid
                """
            )
            top_data = execute_query(sql, timeout_s=30)

        return {"stats_data": stats_data, "matched_stats": matched_stats,
                "claim_analysis": claim_analysis, "top_data": top_data}

    data = precomputed("esstop", f"p{p}", ("enigma",), compute, module=__name__)
    stats_data, matched_stats = data["stats_data"], data["matched_stats"]
    claim_analysis = data["claim_analysis"]
    top_data = sort_rows(data["top_data"], sort_spec)

    return render_template(
        "dbpub/esstop.html",
        p=p,
        sort_param=sort_param,
        stats_data=stats_data,
        matched_stats=matched_stats,
        claim_analysis=claim_analysis,
        top_data=top_data,
    )


# ESS search


@bp.route("/searchESS.asp")
def searchess():
    """
    Search Employment Support Scheme recipients
    Search by English name with full-text or left-match
    Aggregates by employer name and phase
    """
    n = get_str("n", "")
    st = get_str("st", "a")  # 'a' for any match, 'l' for left match
    sort_param = get_str("sort", "namup")

    # Define sort order
    sort_map = {
        "amtup": "amt, ename",
        "amtdn": "amt DESC, ename",
        "hdsup": "hds, ename",
        "hdsdn": "hds DESC, ename",
        "namup": "ename",
        "namdn": "ename DESC",
    }
    order_by = sort_map.get(sort_param, "ename, amt DESC")

    results = []
    limit = 500

    if n:
        # Build WHERE clause based on search type
        if st == "a":
            # Full-text search. plainto_tsquery parses arbitrary user text into
            # an AND query (bound param), so punctuation/operators can't break it.
            where_clause = "to_tsvector('simple', ename) @@ plainto_tsquery('simple', %s)"
            params = (n,)
        else:  # st == 'l' for left match
            where_clause = "ename LIKE %s"
            params = (n + "%",)

        # Complex query that aggregates by name and phase
        sql = f"""
            SELECT orgid, ename, cname,
                   SUM(CASE WHEN phase=1 THEN 1 ELSE 0 END) AS p1,
                   SUM(CASE WHEN phase=2 THEN 1 ELSE 0 END) AS p2,
                   SUM(amt) AS amt,
                   ROUND(AVG(hds), 0) AS hds,
                   CASE WHEN AVG(hds) > 0 THEN ROUND(SUM(amt)/AVG(hds), 0) ELSE NULL END AS avg
            FROM (
                SELECT orgid, ename, cname, phase, SUM(amt) AS amt, SUM(heads) AS hds
                FROM enigma.ess
                WHERE {where_clause}
                GROUP BY orgid, ename, cname, phase
            ) t2
            GROUP BY orgid, ename, cname
            ORDER BY {order_by}
            LIMIT %s
        """

        results = execute_query(sql, params + (limit,))

    return render_template(
        "dbpub/searchess.html",
        n=n,
        st=st,
        sort_param=sort_param,
        results=results,
        limit=limit,
    )


# HKID index


@bp.route("/HKIDindex.asp")
def hkidindex():
    """
    HKID (Hong Kong Identity Card) index - SUSPENDED
    Static page explaining why the service was suspended in 2013 due to Privacy Commissioner concerns
    """
    from flask import render_template

    return render_template("dbpub/hkidindex.html")


# Land registry data


@bp.route("/landreg.asp")
def landreg():
    """
    HK Land Registry transaction statistics

    Query params:
    - s: Statistic ID (default: 31)
    - f: Frequency (0=monthly, 1=annual)

    Tables: enigma.landreg, enigma.stats
    """
    from webbsite.asp_helpers import get_int
    from webbsite.db import execute_query
    from flask import render_template

    s = get_int("s", 31)
    f = get_int("f", 0)  # 0=monthly, 1=annual

    # Get statistic name
    stat_result = execute_query(
        "SELECT statName FROM enigma.stats WHERE ID = %s",
        (s,)
    )

    if not stat_result:
        return render_template(
            "dbpub/landreg.html",
            title="HK Land Registry",
            hint="No such statistic",
            data=[],
            stats=[],
            selected_s=s,
            selected_f=f
        )

    stat_name = stat_result[0]["statname"]
    title = f"HK Land Registry: {stat_name}"

    # Get list of available statistics
    stats = execute_query(
        """
        SELECT ID, statName
        FROM enigma.stats
        WHERE ID IN (41, 42, 43, 44)
           OR ID IN (
               SELECT DISTINCT statID
               FROM enigma.landreg
               JOIN enigma.stats ON statID = ID
               WHERE consid IS NOT NULL
           )
        ORDER BY statName
        """
    )

    # Build SQL for data retrieval
    if s > 40:
        # Need consideration from a different statistic
        s2_map = {41: 1, 42: 2, 43: 5, 44: 6}
        s2 = s2_map.get(s)

        if s2:
            if f == 1:
                # Annual
                sql = """
                    SELECT EXTRACT(YEAR FROM l1.d) AS period,
                           SUM(l1.units) AS units,
                           SUM(l2.consid) / NULLIF(SUM(l1.units), 0) AS avg_price,
                           SUM(l2.consid) AS consid
                    FROM enigma.landreg l1
                    JOIN enigma.landreg l2 ON l1.d = l2.d
                    WHERE l1.statID = %s AND l2.statID = %s
                    GROUP BY EXTRACT(YEAR FROM l1.d)
                    ORDER BY period
                """
            else:
                # Monthly
                sql = """
                    SELECT l1.d AS period,
                           SUM(l1.units) AS units,
                           SUM(l2.consid) / NULLIF(SUM(l1.units), 0) AS avg_price,
                           SUM(l2.consid) AS consid
                    FROM enigma.landreg l1
                    JOIN enigma.landreg l2 ON l1.d = l2.d
                    WHERE l1.statID = %s AND l2.statID = %s
                    GROUP BY l1.d
                    ORDER BY l1.d
                """
            data = execute_query(sql, (s, s2))
        else:
            data = []
    else:
        if f == 1:
            # Annual
            sql = """
                SELECT EXTRACT(YEAR FROM d) AS period,
                       SUM(units) AS units,
                       SUM(consid) / NULLIF(SUM(units), 0) AS avg_price,
                       SUM(consid) AS consid
                FROM enigma.landreg
                WHERE statID = %s
                GROUP BY EXTRACT(YEAR FROM d)
                ORDER BY period
            """
        else:
            # Monthly
            sql = """
                SELECT d AS period,
                       SUM(units) AS units,
                       SUM(consid) / NULLIF(SUM(units), 0) AS avg_price,
                       SUM(consid) AS consid
                FROM enigma.landreg
                WHERE statID = %s
                GROUP BY d
                ORDER BY d
            """
        data = execute_query(sql, (s,))

    hint = "No data found" if not data else ""

    return render_template(
        "dbpub/landreg.html",
        title=title,
        stat_name=stat_name,
        hint=hint,
        data=data,
        stats=stats,
        selected_s=s,
        selected_f=f
    )


# Land registry value categories


@bp.route("/lrvaluecats.asp")
def lrvaluecats():
    """
    HK Land Registry residential transactions by value category

    Query params:
    - g: Group by $5m bands (boolean, default: False)
    - f: Frequency (0=monthly, 1=annual, default: 0)
    - p: Show as percentage (boolean, default: False)

    Tables: enigma.landreg, enigma.stats
    """
    from webbsite.asp_helpers import get_int, get_bool
    from webbsite.db import execute_query
    from flask import render_template

    g = get_bool("g")  # Group by $5m bands
    f = get_int("f", 0)  # 0=monthly, 1=annual
    p = get_bool("p")  # Show as percentage

    title = "HK Land Registry residential transactions by value"

    # Get maximum date from landreg
    max_date_result = execute_query("SELECT MAX(d) AS maxd FROM enigma.landreg")
    max_date = max_date_result[0]["maxd"] if max_date_result and max_date_result[0]["maxd"] else None

    if not max_date:
        return render_template(
            "dbpub/lrvaluecats.html",
            title=title,
            rows=[],
            categories=[],
            selected_g=g,
            selected_f=f,
            selected_p=p
        )

    # Define value categories
    if g:
        # Grouped by $5m bands
        categories = [
            {"name": "<$5m", "stat_ids": [35, 36, 37, 38, 47, 48]},
            {"name": "<$10m", "stat_ids": [39, 49, 50, 51, 52, 53]},
            {"name": ">$10m", "stat_ids": [40]},
            {"name": "<$15m", "stat_ids": [54, 55, 56, 57, 58]},
            {"name": "<$20m", "stat_ids": [59, 60, 61, 62, 63]},
            {"name": ">$20m", "stat_ids": [64]},
        ]
    else:
        # Individual value bands - get from stats table
        cat_results = execute_query(
            """
            SELECT ID,
                   RIGHT(statName, LENGTH(statName) - 31) AS short_name
            FROM enigma.stats
            WHERE ID BETWEEN 35 AND 64
              AND ID NOT BETWEEN 41 AND 46  -- not value bands; the ASP skips them too
            ORDER BY ID
            """
        )
        categories = [{"name": c["short_name"], "stat_ids": [c["id"]]} for c in cat_results]

    # Get time series data for each category
    data = []
    for cat in categories:
        stat_ids_str = ",".join(str(sid) for sid in cat["stat_ids"])

        if f == 1:
            # Annual
            sql = f"""
                SELECT EXTRACT(YEAR FROM d) AS period,
                       SUM(units) AS units
                FROM enigma.landreg
                WHERE statID IN ({stat_ids_str})
                GROUP BY EXTRACT(YEAR FROM d)
                ORDER BY period
            """
        else:
            # Monthly
            sql = f"""
                SELECT d AS period,
                       SUM(units) AS units
                FROM enigma.landreg
                WHERE statID IN ({stat_ids_str})
                GROUP BY d
                ORDER BY d
            """

        cat_data = execute_query(sql)
        data.append({row["period"]: int(row["units"] or 0) for row in cat_data})

    return render_template(
        "dbpub/lrvaluecats.html",
        title=title,
        rows=lrvaluecats_rows(data, p),
        series=lrvaluecats_series([c["name"] for c in categories], data),
        categories=[c["name"] for c in categories],
        selected_g=g,
        selected_f=f,
        selected_p=p,
        max_date=max_date
    )


def lrvaluecats_rows(data, pct):
    """Pivot per-band {period: units} into (period, cells, total) rows over
    every period any band has; cells are percentages of the row when pct."""
    periods = sorted({period for band in data for period in band})

    def row(period):
        units = [band.get(period, 0) for band in data]
        total = sum(units)
        cells = [100 * u / total if total else 0 for u in units] if pct else units
        return period, cells, total

    return [row(period) for period in periods]


def lrvaluecats_series(names, data):
    """Highstock series per band: [epoch ms, units] points. An annual period is
    a year number, plotted at 1 January of that year."""
    from datetime import date, datetime, timezone

    def ms(period):
        d = period if isinstance(period, date) else date(int(period), 1, 1)
        return int(datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp() * 1000)

    return [
        {"name": name, "data": [[ms(period), units] for period, units in sorted(band.items())]}
        for name, band in zip(names, data)
    ]


# Public rental housing districts


@bp.route("/prhdistricts.asp")
def prhdistricts():
    """
    Public rental housing by district - Port of dbpub/prhdistricts.asp
    Shows HK Housing Authority's public rental units by district

    Query params:
    - sort: sorting column

    Tables: enigma.prhflat, enigma.prhblock, enigma.prhestate, enigma.hkdistrict, enigma.hkregion
    """
    sort_param = request.args.get("sort", "r")

    # Sorts mirror the ASP's ORDER BY; text sorts on database ordinals.
    sort_map = {
        "en": [("o_en", False)],
        "end": [("o_en", True)],
        "cn": [("o_cn", False)],
        "cnd": [("o_cn", True)],
        "tota": [("tota", False)],
        "totad": [("tota", True)],
        "a": [("a", False)],
        "ad": [("a", True)],
        "c": [("c", False), ("o_en", False)],
        "cd": [("c", True), ("o_en", False)],
        "r": [("o_region", False), ("o_en", False)],
        "rd": [("o_region", True), ("o_en", False)],
    }
    sort_spec = sort_map.get(sort_param, sort_map["r"])

    # Every flat seen in the latest crawl, grouped by district: once per data
    # version, sorted per request.
    sql = f"""
        SELECT
            d.ID,
            d.en,
            d.cn,
            COUNT(*) AS c,
            SUM(f.area) AS tota,
            SUM(f.area) / COUNT(*) AS a,
            r.en || ' ' || r.cn AS region,
            SUM(CASE WHEN f.elevator THEN 1 ELSE 0 END) AS elev,
            {ordinal("d.en", "o_en")},
            {ordinal("d.cn", "o_cn")},
            {ordinal("r.en || ' ' || r.cn", "o_region")}
        FROM enigma.prhflat f
        JOIN enigma.prhblock b ON f.blockID = b.id
        JOIN enigma.prhestate e ON b.estateID = e.id
        JOIN enigma.hkdistrict d ON e.district = d.id
        JOIN enigma.hkregion r ON d.regionID = r.id
        WHERE f.lastseen >= (SELECT DATE(MAX(lastSeen)) FROM enigma.prhflat)
        GROUP BY d.ID, d.en, d.cn, r.en, r.cn
    """
    districts = sort_rows(
        precomputed("prhdistricts", "all", ("enigma",),
                    lambda: execute_query(sql, timeout_s=30), module=__name__),
        sort_spec)

    # Calculate totals
    total_units = sum(d["c"] for d in districts) if districts else 0
    total_area = sum(d["tota"] for d in districts) if districts else 0
    total_elev = sum(d["elev"] for d in districts) if districts else 0
    avg_area = total_area / total_units if total_units > 0 else 0

    # Adjust sort for URL (if sorting by region, show by en for drill-down)
    url_sort = "en" if sort_param == "r" else sort_param

    return render_template(
        "dbpub/prhdistricts.html",
        districts=districts,
        sort=sort_param,
        url_sort=url_sort,
        total_units=total_units,
        total_area=total_area,
        total_elev=total_elev,
        avg_area=avg_area,
    )


# HK flights data


@bp.route("/HKflights.asp")
def hkflights():
    """Hong Kong flight statistics - full implementation matching ASP"""
    from webbsite.asp_helpers import get_str
    from datetime import datetime, date as dt_date

    # Get parameters
    ad = get_str("ad", "a")  # a=arrivals, d=departures
    if ad not in ("a", "d"):
        ad = "a"
    arrival = (ad == "a")

    pc = get_str("pc", "p")  # p=passenger, c=cargo
    if pc not in ("p", "c"):
        pc = "p"
    cargo = (pc == "c")

    d = get_str("d", "")
    if d:
        try:
            d = datetime.strptime(d, "%Y-%m-%d").date()
        except:
            d = dt_date.today()
    else:
        # Default to latest date with flight data, or today if no data
        max_data_date = execute_query("SELECT MAX(DATE(sched)) AS maxd FROM enigma.flights")
        if max_data_date and max_data_date[0]["maxd"]:
            d = max_data_date[0]["maxd"]
        else:
            d = dt_date.today()

    # Clamp date range (2021-09-06 to today+14)
    min_date = dt_date(2021, 9, 6)
    max_date = dt_date.today() + timedelta(days=14)
    d = max(min(d, max_date), min_date)
    d_str = d.strftime("%Y-%m-%d")

    # Sorting
    sort = get_str("sort", "scup")
    sort_map = {
        "acdn": "actual DESC, flightNo, seq",
        "acup": "actual, flightNo, seq",
        "lateup": "late, flightNo, seq",
        "latedn": "late DESC, flightNo, seq",
        "alup": "airline, flightNo, seq",
        "aldn": "airline DESC, flightNo DESC, seq",
        "flup": "flightNo, actual, seq",
        "fldn": "flightNo DESC, actual DESC, seq",
        "iasc": "IATA, sched",
        "iaac": "IATA, actual",
        "apsc": "airport, sched",
        "apac": "airport, actual",
        "scdn": "sched DESC, flightNo, seq",
        "gtup": "gate, sched, flightNo",
        "stup": "stand, sched, flightNo",
        "scup": "sched, flightNo, seq"
    }
    ob = sort_map.get(sort, "sched, flightNo, seq")
    if sort not in sort_map:
        sort = "scup"

    # Build title
    title = "HK Airport "
    title += "cargo" if cargo else "passenger"
    title += " arrivals" if arrival else " departures"
    title += f" on {d_str}"

    # Query flights with destinations/origins and airline info
    sql = f"""
        SELECT f.ID, TO_CHAR(sched, 'HH24:MI') as sched,
               flightNo, al.enName as airline, seq, dest.IATA,
               ap.enName as airport,
               CASE WHEN cancelled THEN 'Cancelled'
                    ELSE TO_CHAR(actual, 'MM-DD HH24:MI')
               END as actual,
               TO_CHAR(actual - sched, 'HH24:MI') as late,
               terminal, aisle, gate, stand, baggage, hall
        FROM enigma.flights f
        JOIN enigma.destor dest ON f.ID = dest.flightID
        LEFT JOIN enigma.airlines al ON f.airline = al.icao
        LEFT JOIN enigma.airports ap ON dest.IATA = ap.IATA
        WHERE cargo = %s AND arrival = %s AND DATE(sched) = %s
        ORDER BY {ob}
    """
    data = execute_query(sql, (cargo, arrival, d_str))

    return render_template(
        "dbpub/hkflights.html",
        title=title,
        d=d_str,
        ad=ad,
        pc=pc,
        sort=sort,
        arrival=arrival,
        cargo=cargo,
        data=data
    )


# HK flights cancellations


@bp.route("/HKflightscan.asp")
def hkflightscan():
    """Hong Kong flight cancellations - full implementation matching ASP"""
    from webbsite.asp_helpers import get_str

    # Get parameters
    ad = get_str("ad", "a")  # a=arrivals, d=departures
    if ad not in ("a", "d"):
        ad = "a"
    arrival = (ad == "a")

    title = "HK Airport flight "
    title += "arrivals" if arrival else "departures"
    title += " and cancellations"

    # Sorting: (field, descending), mirroring the ASP's ORDER BY.
    sort = get_str("sort", "ddn")
    sort_map = {
        "pup": [("p", False), ("d", False)],
        "pdn": [("p", True), ("d", True)],
        "cup": [("c", False), ("d", False)],
        "cdn": [("c", True), ("d", True)],
        "tup": [("t", False), ("d", False)],
        "tdn": [("t", True), ("d", True)],
        "xpup": [("xp", False), ("d", False)],
        "xpdn": [("xp", True), ("d", True)],
        "xcup": [("xc", False), ("d", False)],
        "xcdn": [("xc", True), ("d", True)],
        "xtup": [("xt", False), ("d", False)],
        "xtdn": [("xt", True), ("d", True)],
        "npup": [("np", False), ("d", False)],
        "npdn": [("np", True), ("d", True)],
        "ncup": [("nc", False), ("d", False)],
        "ncdn": [("nc", True), ("d", True)],
        "ntup": [("nt", False), ("d", False)],
        "ntdn": [("nt", True), ("d", True)],
        "xpsup": [("xps", False), ("d", False)],
        "xpsdn": [("xps", True), ("d", True)],
        "xcsup": [("xcs", False), ("d", False)],
        "xcsdn": [("xcs", True), ("d", True)],
        "xtsup": [("xts", False), ("d", False)],
        "xtsdn": [("xts", True), ("d", True)],
        "dup": [("d", False)],
        "ddn": [("d", True)],
    }
    if sort not in sort_map:
        sort = "ddn"

    # Every flight ever recorded, grouped by day: once per data version.
    sql = """
        SELECT d, p, c, t, xp, xc, xt,
               p - xp as np, c - xc as nc, t - xt as nt,
               CASE WHEN p > 0 THEN 100.0 * xp / p ELSE NULL END as xps,
               CASE WHEN c > 0 THEN 100.0 * xc / c ELSE NULL END as xcs,
               CASE WHEN t > 0 THEN 100.0 * xt / t ELSE NULL END as xts
        FROM (
            SELECT d, t - c as p, c, t, xt - xc as xp, xc, xt
            FROM (
                SELECT DATE(sched) as d,
                       SUM(CASE WHEN cargo THEN 1 ELSE 0 END) as c,
                       COUNT(*) as t,
                       SUM(CASE WHEN cargo AND cancelled THEN 1 ELSE 0 END) as xc,
                       SUM(CASE WHEN cancelled THEN 1 ELSE 0 END) as xt
                FROM enigma.flights
                WHERE arrival = %s
                GROUP BY DATE(sched)
            ) t1
        ) t2
    """
    data = sort_rows(
        precomputed("hkflightscan", ad, ("enigma",),
                    lambda: execute_query(sql, (arrival,), timeout_s=30), module=__name__),
        sort_map[sort])

    return render_template(
        "dbpub/hkflightscan.html",
        title=title,
        ad=ad,
        sort=sort,
        data=data
    )


# Tenders


@bp.route("/HKDtender.asp")
def hkdtender():
    """
    HKD legal tender (currency) - NOT government tenders!
    Shows HKD notes and coins in circulation from HKMA data

    Query params:
    - t: acItem ID (default: 23 for total banknotes)

    Tables: enigma.acitems, enigma.acdata
    """
    from webbsite.asp_helpers import get_int
    from webbsite.db import execute_query
    from flask import render_template

    t = get_int("t", 23)

    # Get list of currency items (datasource=2)
    items = execute_query(
        """
        SELECT ID, dispName
        FROM enigma.acitems
        WHERE refDate IS NULL
          AND type <> 'string'
          AND datasource = 2
        ORDER BY ID
        """
    )

    # Get selected item name
    name_result = execute_query(
        "SELECT dispName FROM enigma.acItems WHERE ID = %s",
        (t,)
    )
    name = name_result[0]["dispname"] if name_result else "Unknown"

    # Get time series data
    data = execute_query(
        """
        SELECT atDate, acVal
        FROM enigma.acdata
        WHERE acItem = %s
        ORDER BY atDate
        """,
        (t,)
    )

    title = f"HKD legal tender: {name}"

    return render_template(
        "dbpub/hkdtender.html",
        title=title,
        name=name,
        items=items,
        data=data,
        selected_item=t
    )


# EFBS (Exchange Fund Bills and Notes)


@bp.route("/EFBS.asp")
def efbs():
    """
    HKMA Exchange Fund Balance Sheet
    Shows items from the HKMA's Exchange Fund balance sheet

    Query params:
    - t: acItem ID (default: 0 for fiscal reserves + equity)

    Tables: enigma.acitems, enigma.acdata
    """
    from webbsite.asp_helpers import get_int
    from webbsite.db import execute_query
    from flask import render_template

    t = get_int("t", 0)

    # Get list of Exchange Fund items (datasource=1) plus fiscal reserves option
    items = execute_query(
        """
        SELECT 0 AS ID, 'Fiscal reserves+equity' AS dispName
        UNION
        SELECT ID, dispName
        FROM enigma.acitems
        WHERE refDate IS NULL
          AND type <> 'string'
          AND datasource = 1
        ORDER BY ID
        """
    )

    # Get data based on selected item
    if t == 0:
        # Special case: Fiscal reserves + equity (sum of items 10 and 17)
        name = "Fiscal reserves+equity"
        data = execute_query(
            """
            SELECT atDate, SUM(acVal) AS acVal
            FROM enigma.acdata
            WHERE acItem IN (10, 17)
            GROUP BY atDate
            ORDER BY atDate
            """
        )
    else:
        # Get item name
        name_result = execute_query(
            "SELECT dispName FROM enigma.acItems WHERE ID = %s",
            (t,)
        )
        name = name_result[0]["dispname"] if name_result else "Unknown"

        # Get time series data
        data = execute_query(
            """
            SELECT atDate, acVal
            FROM enigma.acdata
            WHERE acItem = %s
            ORDER BY atDate
            """,
            (t,)
        )

    title = f"HKMA Exchange Fund Balance Sheet: {name}"

    return render_template(
        "dbpub/efbs.html",
        title=title,
        name=name,
        items=items,
        data=data,
        selected_item=t
    )


# Female directors distribution per HK-listed company


@bp.route("/FDirsPerListcoHKdstn.asp")
def fdirsperlistcohkdstn():
    """Distribution of female directors per HK-listed company at snapshot date"""
    from webbsite.asp_helpers import get_str
    from webbsite.db import execute_query
    from datetime import date
    from flask import render_template

    d_str = get_str("d", date.today().isoformat())
    try:
        snapshot_date = date.fromisoformat(d_str)
    except ValueError:
        snapshot_date = date.today()

    # Query distribution of female directors
    # Matches HKfdirsDistn stored procedure logic
    sql = """
        WITH listed_companies AS (
            SELECT DISTINCT i.issuer
            FROM enigma.issue i
            JOIN enigma.stocklistings sl ON i.id1 = sl.issueid
            WHERE sl.stockexid IN (1, 20)
              AND i.typeid NOT IN (1, 2, 40, 41, 46)
              AND (sl.firsttradedate IS NULL OR sl.firsttradedate <= %s)
              AND (sl.delistdate IS NULL OR sl.delistdate > %s)
        ),
        board_data AS (
            SELECT
                d.company,
                COUNT(DISTINCT d.director) AS fdirs
            FROM listed_companies lc
            JOIN enigma.directorships d ON lc.issuer = d.company
            JOIN enigma.people p ON d.director = p.personid
            JOIN enigma.positions pos ON d.positionid = pos.positionid
            WHERE pos.rank = 1
              AND p.sex = 'F'
              AND (d.apptdate IS NULL OR d.apptdate <= %s)
              AND (d.resdate IS NULL OR d.resdate > %s)
            GROUP BY d.company
        )
        SELECT
            fdirs,
            COUNT(*) AS number_of_cos
        FROM board_data
        WHERE fdirs > 0
        GROUP BY fdirs
        ORDER BY fdirs DESC
    """

    # Total listed company count at snapshot date (listcoCntAtDate() logic)
    count_sql = """
        SELECT COUNT(DISTINCT i.issuer) AS cnt
        FROM enigma.issue i
        JOIN enigma.stocklistings sl ON i.id1 = sl.issueid
        WHERE sl.stockexid IN (1, 20)
          AND i.typeid NOT IN (1, 2, 40, 41, 46)
          AND (sl.firsttradedate IS NULL OR sl.firsttradedate <= %s)
          AND (sl.delistdate IS NULL OR sl.delistdate > %s)
    """

    # Whole market: ~0.4 s with a warm buffer cache, but it hit the 8 s default
    # once when cold (WEBBSITE-46). Today's distribution (the default) is kept for
    # the day and warmed after a deploy (webbsite/warm.py); other dates are live.
    def compute():
        rows = execute_query(sql, (snapshot_date,) * 4)
        count = execute_query(count_sql, (snapshot_date,) * 2)
        return {"rows": rows, "total_cos": count[0]["cnt"] if count else 0}

    try:
        data = _today_or_live("fdirsperlistcohkdstn", snapshot_date, compute)
        results, total_cos = data["rows"], data["total_cos"]
    except Exception as ex:
        current_app.logger.error(
            f"Error in FDirsPerListcoHKdstn.asp: {ex}", exc_info=True
        )
        results = []
        total_cos = 0

    return render_template(
        "dbpub/fdirsperlistcohkdstn.html",
        distribution=results,
        d=snapshot_date.isoformat(),
        total_cos=total_cos,
    )


# INED distribution per HK-listed company


@bp.route("/INEDHKDistnCos.asp")
def inedhkdstncos():
    """Distribution of INEDs per HK-listed company at snapshot date"""
    from webbsite.asp_helpers import get_str
    from webbsite.db import execute_query
    from datetime import date
    from flask import render_template

    d_str = get_str("d", date.today().isoformat())
    try:
        snapshot_date = date.fromisoformat(d_str)
    except ValueError:
        snapshot_date = date.today()
    snapshot_date = min(max(snapshot_date, date(1990, 1, 1)), date.today())

    # Query distribution of INEDs
    # Replicates MySQL stored procedure HKinedDistnCos
    # positions.status=3 means INED (numeric, not string 'INED')
    # Uses date-aware listed company filtering (not the current-state listedcoshk view)
    sql = """
        SELECT numseats AS num_seats, COUNT(issuer) AS num_cos FROM (
            SELECT COUNT(director) AS numseats, issuer FROM (
                SELECT DISTINCT issuer
                FROM enigma.issue
                JOIN enigma.stocklistings ON issue.id1 = stocklistings.issueid
                WHERE stockexid IN (1, 20)
                  AND typeid NOT IN (1, 2, 40, 41, 46)
                  AND (firsttradedate IS NULL OR firsttradedate <= %s)
                  AND (delistdate IS NULL OR delistdate > %s)
            ) AS listed_cos
            JOIN enigma.directorships ON listed_cos.issuer = directorships.company
            JOIN enigma.people ON directorships.director = people.personid
            JOIN enigma.positions ON directorships.positionid = positions.positionid
            WHERE positions.rank = 1
              AND positions.status = 3
              AND (apptdate IS NULL OR apptdate <= %s)
              AND (resdate IS NULL OR resdate > %s)
            GROUP BY issuer
        ) AS ined_counts
        GROUP BY numseats
        ORDER BY numseats DESC
    """

    def compute():
        rows = execute_query(sql, (snapshot_date, snapshot_date, snapshot_date, snapshot_date))

        # Get total listed company count at the snapshot date
        # Matches listcoCntAtDate() function logic
        count_sql = """
            SELECT COUNT(DISTINCT issuer) AS cnt
            FROM enigma.issue
            JOIN enigma.stocklistings ON issue.id1 = stocklistings.issueid
            WHERE stockexid IN (1, 20)
              AND typeid NOT IN (1, 2, 40, 41, 46)
              AND (firsttradedate IS NULL OR firsttradedate <= %s)
              AND (delistdate IS NULL OR delistdate > %s)
        """
        count_result = execute_query(count_sql, (snapshot_date, snapshot_date))
        return {"rows": rows, "total": count_result[0]["cnt"] if count_result else 0}

    try:
        data = _today_or_live("inedhkdstncos", snapshot_date, compute)
        results, total_cos = data["rows"], data["total"]
    except Exception as ex:
        current_app.logger.error(f"Error in INEDHKDistnCos.asp: {ex}", exc_info=True)
        results = []
        total_cos = 0

    return render_template(
        "dbpub/inedhkdstncos.html",
        distribution=results,
        d=snapshot_date.isoformat(),
        total_cos=total_cos,
    )


# INED distribution per person


@bp.route("/INEDHKDistnPeople.asp")
def inedhkdstnpeople():
    """Distribution of INED seats per person at snapshot date"""
    from webbsite.asp_helpers import get_str
    from webbsite.db import execute_query
    from datetime import date
    from flask import render_template

    d_str = get_str("d", date.today().isoformat())
    try:
        snapshot_date = date.fromisoformat(d_str)
    except ValueError:
        snapshot_date = date.today()

    # Query distribution of INED seats per person
    # Replicates MySQL stored procedure HKinedDistnPpl
    # positions.status=3 means INED (numeric, not string 'INED')
    # Uses date-aware listed company filtering
    sql = """
        SELECT numseats AS num_seats, COUNT(director) AS num_people,
               SUM(CASE WHEN sex = 'F' THEN 1 ELSE 0 END) AS female
        FROM (
            SELECT director, COUNT(issuer) AS numseats, sex FROM (
                SELECT DISTINCT issuer
                FROM enigma.issue
                JOIN enigma.stocklistings ON issue.id1 = stocklistings.issueid
                WHERE stockexid IN (1, 20)
                  AND typeid NOT IN (1, 2, 40, 41, 46)
                  AND (firsttradedate IS NULL OR firsttradedate <= %s)
                  AND (delistdate IS NULL OR delistdate > %s)
            ) AS listed_cos
            JOIN enigma.directorships ON listed_cos.issuer = directorships.company
            JOIN enigma.people ON directorships.director = people.personid
            JOIN enigma.positions ON directorships.positionid = positions.positionid
            WHERE positions.rank = 1
              AND positions.status = 3
              AND (apptdate IS NULL OR apptdate <= %s)
              AND (resdate IS NULL OR resdate > %s)
            GROUP BY director, sex
        ) AS person_seats
        GROUP BY numseats
        ORDER BY numseats DESC
    """

    try:
        results = execute_query(sql, (snapshot_date, snapshot_date, snapshot_date, snapshot_date))
    except Exception as ex:
        current_app.logger.error(f"Error in INEDHKDistnPeople.asp: {ex}", exc_info=True)
        results = []

    return render_template(
        "dbpub/inedhkdstnpeople.html", distribution=results, d=snapshot_date.isoformat()
    )


# Listing teams (SEHK regulatory teams)


@bp.route("/lirteams.asp")
def lirteams():
    """Issuers regulated by SEHK Listing team"""
    from webbsite.asp_helpers import get_int, get_str
    from webbsite.db import execute_query
    from flask import render_template

    t = get_int("t", 1)  # Team ID
    sort_param = get_str("sort", "namup")

    order_by_map = {
        "codup": "sc",
        "coddn": "sc DESC",
        "namup": "name",
        "namdn": "name DESC",
    }
    order_by = order_by_map.get(sort_param, "name")

    # Get team number
    team_sql = "SELECT teamno FROM enigma.lirteams WHERE id = %s"
    try:
        team_result = execute_query(team_sql, (t,))
        teamno = team_result[0]["teamno"] if team_result else 0
    except:
        teamno = 0

    if teamno > 0:
        # Get current team staff
        staff_sql = """
            SELECT ls.staffid,
                   CASE WHEN ls.firstseen = '2023-12-30' THEN NULL
                        ELSE ls.firstseen END AS firstseen,
                   CASE WHEN s.n2 IS NULL THEN s.n1
                        ELSE s.n1 || ', ' || s.n2
                   END AS name,
                   r.title, s.tel
            FROM enigma.lirteamstaff ls
            JOIN enigma.lirstaff s ON ls.staffid = s.id
            JOIN enigma.lirroles r ON ls.posid = r.id
            WHERE ls.teamid = %s
              AND NOT ls.dead
            ORDER BY r.id DESC
        """

        # Get former team staff
        former_staff_sql = """
            SELECT ls.staffid,
                   CASE WHEN ls.firstseen = '2023-12-30' THEN NULL
                        ELSE ls.firstseen END AS firstseen,
                   ls.lastseen,
                   CASE WHEN s.n2 IS NULL THEN s.n1
                        ELSE s.n1 || ', ' || s.n2
                   END AS name,
                   r.title
            FROM enigma.lirteamstaff ls
            JOIN enigma.lirstaff s ON ls.staffid = s.id
            JOIN enigma.lirroles r ON ls.posid = r.id
            WHERE ls.teamid = %s
              AND ls.dead
            ORDER BY r.id DESC, ls.lastseen DESC
        """

        # Get current issuers
        issuers_sql = f"""
            SELECT
                t.orgid,
                o.name1 AS name,
                CASE WHEN t.firstseen = '2023-12-30' THEN NULL
                     ELSE t.firstseen END AS firstseen,
                (SELECT MIN(sl.stockcode)
                 FROM enigma.stocklistings sl
                 JOIN enigma.issue i ON sl.issueid = i.id1
                 WHERE i.issuer = t.orgid
                   AND NOT sl."2ndCtr"
                   AND (sl.delistdate IS NULL OR sl.delistdate > CURRENT_DATE)
                ) AS sc
            FROM enigma.lirorgteam t
            JOIN enigma.organisations o ON t.orgid = o.personid
            WHERE t.teamid = %s
              AND NOT t.dead
            ORDER BY {order_by}
        """

        # Get former issuers
        former_issuers_sql = f"""
            SELECT
                t.orgid,
                o.name1 AS name,
                CASE WHEN t.firstseen = '2023-12-30' THEN NULL
                     ELSE t.firstseen END AS firstseen,
                t.lastseen,
                (SELECT MIN(sl.stockcode)
                 FROM enigma.stocklistings sl
                 JOIN enigma.issue i ON sl.issueid = i.id1
                 WHERE i.issuer = t.orgid
                   AND NOT sl."2ndCtr"
                ) AS sc
            FROM enigma.lirorgteam t
            JOIN enigma.organisations o ON t.orgid = o.personid
            WHERE t.teamid = %s
              AND t.dead
            ORDER BY {order_by}
        """

        try:
            staff = execute_query(staff_sql, (t,))
            former_staff = execute_query(former_staff_sql, (t,))
            issuers = execute_query(issuers_sql, (t,))
            former_issuers = execute_query(former_issuers_sql, (t,))
        except Exception as ex:
            current_app.logger.error(f"Error in lirteams.asp: {ex}", exc_info=True)
            staff = []
            former_staff = []
            issuers = []
            former_issuers = []
    else:
        staff = []
        former_staff = []
        issuers = []
        former_issuers = []

    # Get all teams for dropdown
    teams_sql = """
        SELECT DISTINCT l.id, l.teamno
        FROM enigma.lirteams l
        JOIN enigma.lirteamstaff s ON l.id = s.teamid
        WHERE NOT s.dead
        ORDER BY l.teamno
    """
    try:
        teams = execute_query(teams_sql)
    except:
        teams = []

    return render_template(
        "dbpub/lirteams.html",
        t=t,
        teamno=teamno,
        staff=staff,
        former_staff=former_staff,
        issuers=issuers,
        former_issuers=former_issuers,
        teams=teams,
        sort=sort_param,
    )


# SEHK Listing-division regulatory staff (lirstaff.asp / lirstaffhist.asp).
# fnameppl() isn't in PG, so format the name inline.
_LIR_NAME = "(s.n1 || COALESCE(', ' || s.n2, '') || COALESCE(' ' || s.cn, ''))"


@bp.route("/lirstaff.asp")
def lirstaff():
    """SEHK listed-issuer regulatory staff - port of lirstaff.asp."""
    sort = get_str("sort", "titdn")
    order_map = {
        "namup": "name, teamno",
        "namdn": "name DESC, teamno",
        "titup": "posid, name, teamno",
        "telup": "tel",
        "teldn": "tel DESC",
        "titdn": "posid DESC, teamno, name",
    }
    if sort not in order_map:
        sort = "titdn"

    rows = execute_query(
        f"""
        SELECT ls.teamid, ls.staffid, t.teamno, {_LIR_NAME} AS name,
               s.tel, r.title, ls.posid
        FROM enigma.lirteamstaff ls
        JOIN enigma.lirteams t ON ls.teamid = t.id
        JOIN enigma.lirstaff s ON ls.staffid = s.id
        JOIN enigma.lirroles r ON ls.posid = r.id
        WHERE NOT ls.dead
        ORDER BY {order_map[sort]}
        """
    )
    # Collapse consecutive rows for the same staff member, collecting their teams
    # (faithful to the original's consecutive-grouping).
    staff = []
    for row in rows:
        if staff and staff[-1]["staffid"] == row["staffid"]:
            staff[-1]["teams"].append({"teamid": row["teamid"], "teamno": row["teamno"]})
        else:
            tel = "" if row["tel"] is None else str(row["tel"])
            staff.append({
                "staffid": row["staffid"], "name": row["name"], "title": row["title"],
                "tel": (tel[:4] + "-" + tel[4:]) if len(tel) == 8 else tel,
                "teams": [{"teamid": row["teamid"], "teamno": row["teamno"]}],
            })

    # Former members: staff with no live (non-dead) team rows.
    former_order = {
        "namup": "name", "namdn": "name DESC",
        "titup": "posid, name", "titdn": "posid DESC, name",
    }.get(sort, "name")
    former = execute_query(
        f"""
        SELECT t.id, t.name, t.posid, r.title, t.seen
        FROM (
            SELECT l.id,
                   (l.n1 || COALESCE(', ' || l.n2, '') || COALESCE(' ' || l.cn, '')) AS name,
                   SUM(CASE WHEN NOT s.dead THEN 1 ELSE 0 END) AS c,
                   MAX(s.posid) AS posid, MAX(s.lastseen) AS seen
            FROM enigma.lirstaff l
            JOIN enigma.lirteamstaff s ON l.id = s.staffid
            GROUP BY l.id, name
        ) t
        JOIN enigma.lirroles r ON t.posid = r.id
        WHERE t.c = 0
        ORDER BY {former_order}
        """
    )
    return render_template(
        "dbpub/lirstaff.html", staff=staff, former=former, sort=sort
    )


@bp.route("/lirstaffhist.asp")
def lirstaffhist():
    """History of one SEHK Listing-division staff member - port of lirstaffhist.asp."""
    s = get_int("s", 0)
    sort = get_str("sort", "fsnup")
    name_rows = execute_query(
        "SELECT (n1 || COALESCE(', ' || n2, '') || COALESCE(' ' || cn, '')) AS name "
        "FROM enigma.lirstaff WHERE id = %s",
        (s,),
    )
    if not name_rows:
        return render_template(
            "dbpub/lirstaffhist.html", rows=[], name="Staff member not found.",
            title="History of SEHK Listing staff member", sort=sort, s=0,
        )
    name = name_rows[0]["name"]
    order_map = {
        "teamup": "teamno, posid", "teamdn": "teamno DESC, posid",
        "titup": "posid, teamno", "titdn": "posid DESC, teamno",
        "fsndn": "firstseen DESC, teamno, posid DESC", "fsnup": "firstseen, teamno, posid",
    }
    if sort not in order_map:
        sort = "fsnup"
    rows = execute_query(
        f"""
        SELECT t.teamno, r.title,
               CASE WHEN s.firstseen = DATE '2023-12-30' THEN NULL ELSE s.firstseen END AS firstseen,
               s.lastseen, s.posid, s.dead
        FROM enigma.lirteamstaff s
        JOIN enigma.lirteams t ON s.teamid = t.id
        JOIN enigma.lirroles r ON s.posid = r.id
        WHERE s.staffid = %s
        ORDER BY {order_map[sort]}
        """,
        (s,),
    )
    return render_template(
        "dbpub/lirstaffhist.html", rows=rows, name=name,
        title=f"History of SEHK Listing staff member: {name}", sort=sort, s=s,
    )


# Single stock total returns (STR)


@bp.route("/str.asp")
def str_route():
    """Webb-site Single stock Total Return chart - port of str.asp"""
    from webbsite.asp_helpers import get_int, get_bool
    from webbsite.db import execute_query
    from flask import render_template

    i = get_int("i", 0)  # Issue ID
    sc = get_int("sc", 0)  # Stock code (alternative lookup)
    show_deals = get_bool("f")  # Show directors' dealings
    show_bb = get_bool("b")  # Show buybacks

    stock_name = ""
    stock_type = ""
    stock_exp = ""

    # Find enigma.issue ID from stock code if needed (ASP: Call findStock).
    # stockcode is a zero-padded varchar ('0700'), so normalise both sides with
    # LPAD, as _resolve_stock does -- `stockcode = 700` is a type error, not a
    # miss, and the bare except below turned it into a blank chart.
    if sc > 0 and i == 0:
        issue_sql = """
            SELECT i.id1, o.name1, st.typeshort,
                   COALESCE(enigma.msdateacc(i.expmat, i.expacc), '') as exp
            FROM enigma.issue i
            JOIN enigma.stocklistings sl ON i.id1 = sl.issueid
            JOIN enigma.organisations o ON i.issuer = o.personid
            JOIN enigma.sectypes st ON i.typeid = st.typeid
            WHERE LPAD(sl.stockcode, 8, '0') = LPAD(%s, 8, '0')
              AND NOT sl."2ndCtr"
            ORDER BY sl.firsttradedate DESC
            LIMIT 1
        """
        try:
            issue_result = execute_query(issue_sql, (str(sc),))
            if issue_result:
                i = issue_result[0]["id1"]
                stock_name = issue_result[0]["name1"]
                stock_type = issue_result[0]["typeshort"]
                stock_exp = issue_result[0]["exp"]
        except:
            pass

    # Initialize data structures
    quotes = []
    sdi_flags = []
    bb_flags = []
    stock_listings = []
    nav_flags = {}
    org_nav = {}
    person_id = None

    if i > 0:
        # Get stock details if not already loaded
        if not stock_name:
            name_sql = """
                SELECT o.name1, o.personid, st.typeshort,
                       COALESCE(enigma.msdateacc(i.expmat, i.expacc), '') as exp,
                       i.floating, i.coupon,
                       COALESCE(c.currency, 'HKD') as curr
                FROM enigma.issue i
                JOIN enigma.organisations o ON i.issuer = o.personid
                JOIN enigma.sectypes st ON i.typeid = st.typeid
                LEFT JOIN enigma.currencies c ON i.SEHKcurr = c.id
                WHERE i.id1 = %s
            """
            try:
                name_result = execute_query(name_sql, (i,))
                if name_result:
                    stock_name = name_result[0]["name1"]
                    stock_type = name_result[0]["typeshort"]
                    stock_exp = name_result[0]["exp"]
                    person_id = name_result[0]["personid"]
                    floating = name_result[0]["floating"]
                    coupon = name_result[0]["coupon"]
                    currency = name_result[0]["curr"]
            except:
                pass
        else:
            # Get personid if we have stock name but not person_id
            try:
                person_result = execute_query(
                    """
                    SELECT o.personid
                    FROM enigma.issue i
                    JOIN enigma.organisations o ON i.issuer = o.personid
                    WHERE i.id1 = %s
                """,
                    (i,),
                )
                if person_result:
                    person_id = person_result[0]["personid"]
            except:
                pass

        # Build full stock display name (matching ASP issueName function)
        # Format: Name: [Floating] typeShort currency [coupon%] [due exp]
        stock_display = f"{stock_name}: "
        if "floating" in locals() and floating:
            stock_display += "Floating "
        stock_display += f"{stock_type}"
        if "currency" in locals() and currency:
            stock_display += f" {currency}"
        if "coupon" in locals() and coupon:
            stock_display += f" {coupon}%"
        if stock_exp:
            stock_display += f" due {stock_exp}"
        stock_display = stock_display.strip()

        # Get stock listings (matching HKlistings from navbars.asp)
        try:
            stock_listings = execute_query(
                """
                SELECT sl.*, l.shortname as exchange_name
                FROM enigma.stocklistings sl
                JOIN enigma.listings l ON sl.stockExID = l.stockExID
                WHERE sl.stockExID IN (1, 20, 22, 23, 38, 71)
                  AND sl.issueid = %s
                ORDER BY sl.firstTradeDate
            """,
                (i,),
            )

            # Format stock codes (5 digits, zero-padded)
            from datetime import date as date_type

            today = date_type.today()
            for listing in stock_listings:
                if listing["stockcode"]:
                    listing["stockcode_formatted"] = str(listing["stockcode"]).zfill(5)
                else:
                    listing["stockcode_formatted"] = ""
        except:
            stock_listings = []
            today = None

        # Get security type for navigation logic
        try:
            sec_type_result = execute_query(
                """
                SELECT typeID FROM enigma.issue WHERE ID1 = %s
            """,
                (i,),
            )
            sec_type = sec_type_result[0]["typeid"] if sec_type_result else None
        except:
            sec_type = None

        # Build navigation flags (matching stockBar from navbars.asp)
        has_hk_listed = len(stock_listings) > 0
        latest_listing = stock_listings[-1] if stock_listings else None
        delist_date = latest_listing["delistdate"] if latest_listing else None
        stock_ex_id = latest_listing["stockexid"] if latest_listing else None

        # Check for buybacks (not for rights/convertible bonds)
        has_buybacks = has_hk_listed and sec_type not in (2, 41)

        # Check for outstanding shares data
        try:
            outstanding_result = execute_query(
                """
                SELECT EXISTS(SELECT 1 FROM enigma.issuedshares WHERE issueid = %s) as has_data
            """,
                (i,),
            )
            has_outstanding = (
                outstanding_result[0]["has_data"] if outstanding_result else False
            )
        except:
            has_outstanding = False

        # Check for short selling data
        try:
            short_result = execute_query(
                """
                SELECT EXISTS(SELECT 1 FROM enigma.sfcshort WHERE issueid = %s) as has_data
            """,
                (i,),
            )
            has_short = short_result[0]["has_data"] if short_result else False
        except:
            has_short = False

        # Check for CCASS (after Jun 26 2007, not rights/convertible/notes)
        ccass_on = False
        if has_hk_listed and sec_type not in (2, 40, 41):
            if delist_date is None or delist_date >= date_type(2007, 6, 26):
                ccass_on = True

        # Check for SDI dealings
        try:
            sdi_result = execute_query(
                """
                SELECT EXISTS(SELECT 1 FROM enigma.sdi WHERE issueid = %s) as has_data
            """,
                (i,),
            )
            has_sdi = sdi_result[0]["has_data"] if sdi_result else False
        except:
            has_sdi = False

        nav_flags = {
            "has_buybacks": has_buybacks,
            "has_outstanding": has_outstanding,
            "has_short": has_short,
            "ccass_on": ccass_on,
            "has_sdi": has_sdi,
            "has_hk_listed": has_hk_listed,
            "stock_ex_id": stock_ex_id,
            "delist_date": delist_date,
            "sec_type": sec_type,
        }

        # Organization navigation flags (matching orgBar from navbars.asp)
        if person_id:
            try:
                # Check for officers/directorships
                officers_result = execute_query(
                    """
                    SELECT EXISTS(SELECT 1 FROM enigma.directorships WHERE Company = %s) as has_data
                """,
                    (person_id,),
                )
                org_nav["has_officers"] = (
                    officers_result[0]["has_data"] if officers_result else False
                )

                # Check for pay data
                pay_result = execute_query(
                    """
                    SELECT EXISTS(SELECT 1 FROM enigma.documents WHERE docTypeID = 0 AND pay AND orgid = %s) as has_data
                """,
                    (person_id,),
                )
                org_nav["has_pay"] = pay_result[0]["has_data"] if pay_result else False

                # Check for advisers (when company is the client)
                advisers_result = execute_query(
                    """
                    SELECT EXISTS(SELECT 1 FROM enigma.adviserships WHERE Company = %s) as has_data
                """,
                    (person_id,),
                )
                org_nav["has_advisers"] = (
                    advisers_result[0]["has_data"] if advisers_result else False
                )

                # Check for adviserships (when company is the adviser)
                adviserships_result = execute_query(
                    """
                    SELECT EXISTS(SELECT 1 FROM enigma.adviserships WHERE Adviser = %s) as has_data
                """,
                    (person_id,),
                )
                org_nav["has_adviserships"] = (
                    adviserships_result[0]["has_data"] if adviserships_result else False
                )

                # Check for SFC licenses
                sfc_lic_result = execute_query(
                    """
                    SELECT EXISTS(SELECT 1 FROM enigma.olicrec WHERE orgid = %s) as has_data
                """,
                    (person_id,),
                )
                org_nav["has_sfc_licenses"] = (
                    sfc_lic_result[0]["has_data"] if sfc_lic_result else False
                )

                # Check for CCASS participant
                ccass_part_result = execute_query(
                    """
                    SELECT partID FROM ccass.participants WHERE personid = %s LIMIT 1
                """,
                    (person_id,),
                )
                org_nav["ccass_part_id"] = (
                    ccass_part_result[0]["partid"] if ccass_part_result else None
                )

                # Check for financial documents
                financials_result = execute_query(
                    """
                    SELECT EXISTS(SELECT 1 FROM enigma.documents WHERE orgid = %s) as has_data
                """,
                    (person_id,),
                )
                org_nav["has_financials"] = (
                    financials_result[0]["has_data"] if financials_result else False
                )

                # Check for ESS data
                ess_result = execute_query(
                    """
                    SELECT EXISTS(SELECT 1 FROM enigma.ess WHERE orgid = %s) as has_data
                """,
                    (person_id,),
                )
                org_nav["has_ess"] = ess_result[0]["has_data"] if ess_result else False

                # Check for Webb-site articles
                articles_result = execute_query(
                    """
                    SELECT EXISTS(SELECT 1 FROM enigma.personstories WHERE personid = %s) as has_data
                """,
                    (person_id,),
                )
                org_nav["has_articles"] = (
                    articles_result[0]["has_data"] if articles_result else False
                )

                # Check for complain page (HKEX or has lirorgteam)
                complain_result = execute_query(
                    """
                    SELECT EXISTS(SELECT 1 FROM enigma.lirorgteam WHERE orgid = %s) as has_data
                """,
                    (person_id,),
                )
                org_nav["has_complain"] = (
                    complain_result[0]["has_data"] or person_id == 9643
                )  # 9643 = HKEX
            except Exception as ex:
                current_app.logger.error(f"Error building org_nav: {ex}", exc_info=True)

        # Get adjusted quotes using getadjust() function (ASP lines 19-36)
        quotes_sql = f"""
            SELECT
                EXTRACT(EPOCH FROM atDate) * 1000 AS timestamp,
                ROUND((vol / cum)::numeric) AS adj_vol,
                ROUND((closing * cum)::numeric, 5) AS adj_close
            FROM (
                SELECT q.atDate, q.vol, q.closing, {cum_adjust("%s", "q.atDate")} AS cum
                FROM ccass.quotes q
                WHERE q.issueid = %s
                OFFSET 0
            ) t
            ORDER BY atDate
        """

        # Get SDI (directors' dealings) data (ASP lines 38-46)
        sdi_sql = """
            SELECT
                relDate,
                CASE WHEN probReason IN(21,1101,1113) THEN 'Bought' ELSE 'Sold' END AS action,
                shsInv,
                CONCAT(p.name1, ', ', p.name2) AS person_name,
                dir AS person_id,
                s.id AS sdi_id,
                COALESCE(avPrice, hiPrice) AS price,
                c.currency
            FROM enigma.sdi s
            JOIN enigma.sdievent ON s.id = sdiID
            JOIN enigma.people p ON dir = personid
            JOIN enigma.currencies c ON curr = c.id
            WHERE serNoSuper IS NULL
              AND probReason IN(21,22,23,1101,1113,1201,1213,1302)
              AND (hiPrice IS NOT NULL OR avPrice IS NOT NULL)
              AND issueid = %s
            ORDER BY relDate
        """

        # Get buyback data (ASP lines 48-54)
        buyback_sql = """
            SELECT
                effDate,
                -shares AS shares,
                value
            FROM enigma.capchanges
            WHERE capChangeType IN(1,6)
              AND issueid = %s
        """

        try:
            quotes = execute_query(quotes_sql, (i, i))

            # Fill in gaps in closing prices with previous close (ASP lines 24-28)
            if quotes:
                last_close = None
                for quote in quotes:
                    if quote["adj_close"] and quote["adj_close"] > 0:
                        last_close = quote["adj_close"]
                    elif last_close is not None:
                        quote["adj_close"] = last_close

            sdi_flags = execute_query(sdi_sql, (i,))
            bb_flags = execute_query(buyback_sql, (i,))

        except Exception as ex:
            current_app.logger.error(f"Error in str.asp: {ex}", exc_info=True)
    else:
        stock_display = "Stock not found."

    return render_template(
        "dbpub/str.html",
        i=i,
        sc=sc,
        stock_name=stock_display,
        quotes=quotes,
        sdi_flags=sdi_flags,
        bb_flags=bb_flags,
        show_deals=show_deals,
        show_bb=show_bb,
        stock_listings=stock_listings,
        nav_flags=nav_flags,
        org_nav=org_nav,
        person_id=person_id,
        today=today if "today" in locals() else None,
    )


def ctr_series(adj_data, n_issues, show_rel):
    """The Dygraph CSV rows and the table rows of ctr.html, formatted here.

    A full-history ctr.asp is ~7k trading days, rendered twice (chart and
    table); as per-cell Jinja calls that was ~75% of the page's CPU, and under
    the GIL a few concurrent ctr.asp requests starved the whole worker
    (2026-09-26 crawl). Output matches the template loops it replaces --
    tests/test_ctr_render.py renders both.

    Returns (csv_rows, table_html): CSV lines without the legend, joined by
    newlines, and the <tr> rows newest-first as Markup.
    """
    from markupsafe import Markup

    def rel(row, i):
        return 100 * ((row[i] + 100) / (row[1] + 100) - 1)

    def csv_line(row):
        if not show_rel:
            vals = ["%.2f" % row[i] for i in range(1, n_issues + 1)]
        elif row[1] != -100:
            vals = ["%.2f" % rel(row, i) for i in range(2, n_issues + 1)]
        else:
            vals = []
        return ",".join([row[0].isoformat(), *vals])

    abs_open = ['<td class="colHide3">' if i > 4 else "<td>" for i in range(1, n_issues + 1)]
    rel_open = '<td class="colHide3">' if n_issues > 2 else "<td>"

    def table_row(row):
        cells = [f"{abs_open[i - 1]}{'%.2f' % row[i]}</td>" for i in range(1, n_issues + 1)]
        if show_rel:
            cells += [f"{rel_open}{'%.2f' % rel(row, i)}</td>" for i in range(2, n_issues + 1)]
        return f"<tr><td>{row[0].isoformat()}</td>{''.join(cells)}</tr>"

    csv_rows = "\n".join(map(csv_line, adj_data))
    table_html = Markup("\n".join(map(table_row, reversed(adj_data))))
    return csv_rows, table_html


@bp.route("/ctr.asp")
def ctr():
    """Compare Webb-site Total Returns - up to 5 stocks"""
    from webbsite.asp_helpers import get_int, get_str, get_bool
    from webbsite.db import execute_query
    from flask import render_template, request
    from datetime import datetime, date

    # Helper function to resolve stock code or issue ID to full issue info
    def get_issue(issue_id_param, stock_code_param, d1):
        """Resolve stock code or issue ID to issue details"""
        issue_id = None
        stock_code = stock_code_param

        # Try to resolve from stock code. stockcode is a zero-padded varchar
        # ('0700'), so compare padded text, as _resolve_stock does.
        if stock_code and stock_code.isdigit():
            if d1:
                # Look for listing existing on that date
                sql = """
                    SELECT issueid FROM enigma.stocklistings
                    WHERE stockExID IN (1,20,22,23,38)
                    AND (firstTradeDate IS NULL OR firstTradeDate <= %s)
                    AND (deListDate IS NULL OR deListDate > %s)
                    AND LPAD(stockCode, 8, '0') = LPAD(%s, 8, '0')
                """
                result = execute_query(sql, (d1, d1, stock_code))
                if result:
                    issue_id = result[0]["issueid"]
                else:
                    # No listing, look for first listing after that date
                    sql = """
                        SELECT MIN(firstTradeDate) AS minDate
                        FROM enigma.stocklistings
                        WHERE stockExID IN (1,20,22,23,38)
                        AND firstTradeDate >= %s
                        AND LPAD(stockCode, 8, '0') = LPAD(%s, 8, '0')
                    """
                    result = execute_query(sql, (d1, stock_code))
                    if result and result[0]["mindate"]:
                        sql = """
                            SELECT issueid FROM enigma.stocklistings
                            WHERE stockExID IN (1,20,22,23,38)
                            AND firstTradeDate = %s
                            AND LPAD(stockCode, 8, '0') = LPAD(%s, 8, '0')
                        """
                        result = execute_query(
                            sql, (result[0]["mindate"], stock_code)
                        )
                        if result:
                            issue_id = result[0]["issueid"]
            else:
                # No date specified, look for current stock
                sql = """
                    SELECT issueid FROM enigma.stocklistings
                    WHERE stockExID IN (1,20,22,23,38)
                    AND deListDate IS NULL
                    AND LPAD(stockCode, 8, '0') = LPAD(%s, 8, '0')
                """
                result = execute_query(sql, (stock_code,))
                if result:
                    issue_id = result[0]["issueid"]
                else:
                    # No current listing, get latest
                    sql = """
                        SELECT MAX(deListDate) AS maxDate
                        FROM enigma.stocklistings
                        WHERE stockExID IN (1,20,22,23,38)
                        AND LPAD(stockCode, 8, '0') = LPAD(%s, 8, '0')
                    """
                    result = execute_query(sql, (stock_code,))
                    if result and result[0]["maxdate"]:
                        sql = """
                            SELECT issueid FROM enigma.stocklistings
                            WHERE stockExID IN (1,20,22,23,38)
                            AND deListDate = %s
                            AND LPAD(stockCode, 8, '0') = LPAD(%s, 8, '0')
                        """
                        result = execute_query(
                            sql, (result[0]["maxdate"], stock_code)
                        )
                        if result:
                            issue_id = result[0]["issueid"]

        # If no issue_id from stock code, try issue_id parameter
        if not issue_id and issue_id_param:
            issue_id = issue_id_param

        # Get issue details
        if issue_id:
            sql = """
                SELECT i.id1 as issueid, o.personid, o.name1,
                       enigma.lastcode(i.id1) as lastCode,
                       st.typeShort,
                       CASE WHEN i.expmat IS NOT NULL THEN
                           TO_CHAR(i.expmat, 'YYYY-MM-DD')
                       ELSE '' END as exp
                FROM enigma.issue i
                JOIN enigma.organisations o ON i.issuer = o.personid
                JOIN enigma.secTypes st ON i.typeID = st.typeID
                WHERE i.id1 = %s
            """
            result = execute_query(sql, (issue_id,))
            if result:
                return {
                    "issueID": result[0]["issueid"],
                    "lastCode": result[0]["lastcode"],
                    "personid": result[0]["personid"],
                    "name": f"{result[0]['name1']}: {result[0]['typeshort']} {result[0]['exp']}",
                }

        return None

    # Check for reset
    if request.args.get("r"):
        rel = False
        d1 = None
        issues = []
    else:
        rel = get_bool("rel")
        d1_str = get_str("d1", "")
        d1 = None
        if d1_str:
            try:
                d1 = datetime.strptime(d1_str, "%Y-%m-%d").date()
                # Don't allow future dates
                if d1 > date.today():
                    d1 = date(
                        date.today().year - 1, date.today().month, date.today().day
                    )
            except:
                pass

        # Get up to 5 issues
        issues = []
        for i in range(1, 6):
            issue_id = get_int(f"i{i}", None)
            stock_code = get_str(f"s{i}", "")
            issue_info = get_issue(issue_id, stock_code, d1)
            if issue_info:
                issues.append(issue_info)

    # Get stock listings and navigation data for the first issue (if any)
    stock_listings = []
    nav_flags = {}
    if issues:
        first_issue_id = issues[0]["issueID"]

        # Get stock listings (equivalent to HKlistings)
        stock_listings = execute_query(
            """
            SELECT sl.*, l.shortname as exchange_name
            FROM enigma.stocklistings sl
            JOIN enigma.listings l ON sl.stockExID = l.stockExID
            WHERE sl.stockExID IN (1, 20, 22, 23, 38, 71)
              AND sl.issueid = %s
            ORDER BY sl.firstTradeDate
        """,
            (first_issue_id,),
        )

        # Format stock codes (5 digits, zero-padded)
        for listing in stock_listings:
            if listing["stockcode"]:
                listing["stockcode_formatted"] = str(listing["stockcode"]).zfill(5)
            else:
                listing["stockcode_formatted"] = ""

        # Get security type for navigation logic
        sec_type_result = execute_query(
            """
            SELECT typeID FROM enigma.issue WHERE ID1 = %s
        """,
            (first_issue_id,),
        )
        sec_type = sec_type_result[0]["typeid"] if sec_type_result else None

        # Determine navigation flags
        has_hk_listed = len(stock_listings) > 0
        latest_listing = (
            stock_listings[-1] if stock_listings else None
        )  # Get latest (last in chronological order)
        delist_date = latest_listing["delistdate"] if latest_listing else None
        stock_ex_id = latest_listing["stockexid"] if latest_listing else None

        # Check for buybacks (not for rights/convertible bonds)
        # ASP code doesn't query buybacklog, just checks conditions
        has_buybacks = has_hk_listed and sec_type not in (2, 41)

        # Check for outstanding shares data
        outstanding_result = execute_query(
            """
            SELECT EXISTS(SELECT 1 FROM enigma.issuedshares WHERE issueid = %s) as has_data
        """,
            (first_issue_id,),
        )
        has_outstanding = (
            outstanding_result[0]["has_data"] if outstanding_result else False
        )

        # Check for short selling data
        short_result = execute_query(
            """
            SELECT EXISTS(SELECT 1 FROM enigma.sfcshort WHERE issueid = %s) as has_data
        """,
            (first_issue_id,),
        )
        has_short = short_result[0]["has_data"] if short_result else False

        # Check for CCASS (after Jun 26 2007, not rights/convertible/notes)
        from datetime import date as date_type

        ccass_on = False
        if has_hk_listed and sec_type not in (2, 40, 41):
            if delist_date is None or delist_date >= date_type(2007, 6, 26):
                ccass_on = True

        # Check for SDI dealings
        sdi_result = execute_query(
            """
            SELECT EXISTS(SELECT 1 FROM enigma.sdi WHERE issueid = %s) as has_data
        """,
            (first_issue_id,),
        )
        has_sdi = sdi_result[0]["has_data"] if sdi_result else False

        nav_flags = {
            "has_buybacks": has_buybacks,
            "has_outstanding": has_outstanding,
            "has_short": has_short,
            "ccass_on": ccass_on,
            "has_sdi": has_sdi,
            "has_hk_listed": has_hk_listed,
            "stock_ex_id": stock_ex_id,
            "delist_date": delist_date,
            "sec_type": sec_type,
        }

        # Organization navigation flags (matching orgBar from navbars.asp)
        person_id = issues[0]["personid"]
        org_nav = {}

        # Check for officers/directorships
        officers_result = execute_query(
            """
            SELECT EXISTS(SELECT 1 FROM enigma.directorships WHERE Company = %s) as has_data
        """,
            (person_id,),
        )
        org_nav["has_officers"] = (
            officers_result[0]["has_data"] if officers_result else False
        )

        # Check for pay data
        pay_result = execute_query(
            """
            SELECT EXISTS(SELECT 1 FROM enigma.documents WHERE docTypeID = 0 AND pay AND orgid = %s) as has_data
        """,
            (person_id,),
        )
        org_nav["has_pay"] = pay_result[0]["has_data"] if pay_result else False

        # Check for advisers (when company is the client)
        advisers_result = execute_query(
            """
            SELECT EXISTS(SELECT 1 FROM enigma.adviserships WHERE Company = %s) as has_data
        """,
            (person_id,),
        )
        org_nav["has_advisers"] = (
            advisers_result[0]["has_data"] if advisers_result else False
        )

        # Check for adviserships (when company is the adviser)
        adviserships_result = execute_query(
            """
            SELECT EXISTS(SELECT 1 FROM enigma.adviserships WHERE Adviser = %s) as has_data
        """,
            (person_id,),
        )
        org_nav["has_adviserships"] = (
            adviserships_result[0]["has_data"] if adviserships_result else False
        )

        # Check for SFC licenses
        sfc_lic_result = execute_query(
            """
            SELECT EXISTS(SELECT 1 FROM enigma.olicrec WHERE orgid = %s) as has_data
        """,
            (person_id,),
        )
        org_nav["has_sfc_licenses"] = (
            sfc_lic_result[0]["has_data"] if sfc_lic_result else False
        )

        # Check for CCASS participant
        ccass_part_result = execute_query(
            """
            SELECT partID FROM ccass.participants WHERE personid = %s LIMIT 1
        """,
            (person_id,),
        )
        org_nav["ccass_part_id"] = (
            ccass_part_result[0]["partid"] if ccass_part_result else None
        )

        # Check for financial documents
        financials_result = execute_query(
            """
            SELECT EXISTS(SELECT 1 FROM enigma.documents WHERE orgid = %s) as has_data
        """,
            (person_id,),
        )
        org_nav["has_financials"] = (
            financials_result[0]["has_data"] if financials_result else False
        )

        # Check for ESS data
        ess_result = execute_query(
            """
            SELECT EXISTS(SELECT 1 FROM enigma.ess WHERE orgid = %s) as has_data
        """,
            (person_id,),
        )
        org_nav["has_ess"] = ess_result[0]["has_data"] if ess_result else False

        # Check for Webb-site articles
        articles_result = execute_query(
            """
            SELECT EXISTS(SELECT 1 FROM enigma.personstories WHERE personid = %s) as has_data
        """,
            (person_id,),
        )
        org_nav["has_articles"] = (
            articles_result[0]["has_data"] if articles_result else False
        )

        # Check for complain page (HKEX or has lirorgteam)
        complain_result = execute_query(
            """
            SELECT EXISTS(SELECT 1 FROM enigma.lirorgteam WHERE orgid = %s) as has_data
        """,
            (person_id,),
        )
        org_nav["has_complain"] = (
            complain_result[0]["has_data"] or person_id == 9643
        )  # 9643 = HKEX
    else:
        org_nav = {}

    # Build the data if we have issues
    adj_data = []
    colors = ["blue", "green", "red", "black", "olive"]
    start_date_str = ""

    if issues:
        # Default start date
        if not d1:
            d1 = date(1994, 1, 1)

        # Find earliest common date where all stocks have quotes
        for issue in issues:
            sql = """
                SELECT MIN(atDate) AS d1
                FROM ccass.quotes
                WHERE issueid = %s
                AND atDate >= %s
            """
            result = execute_query(sql, (issue["issueID"], d1))
            if result and result[0]["d1"] and result[0]["d1"] > d1:
                d1 = result[0]["d1"]

        start_date_str = d1.strftime("%Y-%m-%d")

        # Get list of dates where any stock has a quote
        issue_list = ",".join(str(issue["issueID"]) for issue in issues)
        sql = f"""
            SELECT DISTINCT atDate
            FROM ccass.quotes
            WHERE issueid IN ({issue_list})
            AND atDate >= %s
            ORDER BY atDate
        """
        date_rows = execute_query(sql, (d1,))
        dates = [row["atdate"] for row in date_rows]

        if dates:
            # Initialize adj_data array: [date, stock1_return, stock2_return, ...]
            adj_data = [[d] + [0.0] * len(issues) for d in dates]

            # Calculate adjusted returns for each stock
            for stock_idx, issue in enumerate(issues):
                issue_id = issue["issueID"]

                # Find last exDate on or before first day with a price
                sql = """
                    SELECT MAX(exDate) AS maxDate
                    FROM enigma.adjustments
                    WHERE issueid = %s
                    AND exDate <= enigma.firstquotedate(%s, %s)
                """
                result = execute_query(sql, (issue_id, issue_id, start_date_str))
                last_ex_date = (
                    result[0]["maxdate"] if result and result[0]["maxdate"] else None
                )

                base_adj = 1.0
                next_ex_date = None
                adjustments = []

                if last_ex_date is None:
                    # No ex-dates prior to first quote
                    last_ex_date = d1
                    base_adj = 1.0
                    sql = """
                        SELECT exDate, cumAdjust
                        FROM enigma.adjustments
                        WHERE issueid = %s
                        ORDER BY exDate
                    """
                    adj_rows = execute_query(sql, (issue_id,))
                    if adj_rows:
                        adjustments = [
                            (row["exdate"], float(row["cumadjust"])) for row in adj_rows
                        ]
                        next_ex_date = adjustments[0][0]
                else:
                    sql = """
                        SELECT exDate, cumAdjust
                        FROM enigma.adjustments
                        WHERE issueid = %s
                        AND exDate >= %s
                        ORDER BY exDate
                    """
                    adj_rows = execute_query(sql, (issue_id, last_ex_date))
                    adjustments = [
                        (row["exdate"], float(row["cumadjust"])) for row in adj_rows
                    ]

                    # Get base adjustment and move to next adjustment
                    adj_idx = 0
                    next_ex_date = last_ex_date
                    while (
                        adj_idx < len(adjustments)
                        and adjustments[adj_idx][0] <= last_ex_date
                    ):
                        base_adj = adjustments[adj_idx][1]
                        adj_idx += 1
                        if adj_idx < len(adjustments):
                            next_ex_date = adjustments[adj_idx][0]
                    adjustments = adjustments[adj_idx:]
                    if adjustments:
                        next_ex_date = adjustments[0][0]

                # Get quotes
                sql = """
                    SELECT atDate, closing
                    FROM ccass.quotes
                    WHERE issueid = %s
                    AND atDate >= %s
                    ORDER BY atDate
                """
                quote_rows = execute_query(sql, (issue_id, start_date_str))
                quotes = {row["atdate"]: float(row["closing"]) for row in quote_rows}

                # Find first non-zero price as base
                base_price = None
                for d in dates:
                    if d in quotes and quotes[d] != 0:
                        base_price = quotes[d]
                        break

                if base_price is None:
                    base_price = 1.0  # Avoid division by zero

                # Calculate adjusted returns
                factor = 1.0
                adj_idx = 0
                closing_return = 0.0

                for date_idx, at_date in enumerate(dates):
                    # Update factor if we've reached next adjustment date
                    while (
                        adj_idx < len(adjustments)
                        and at_date >= adjustments[adj_idx][0]
                    ):
                        factor = base_adj / adjustments[adj_idx][1]
                        adj_idx += 1

                    # Calculate return for this date
                    if at_date in quotes and quotes[at_date] != 0:
                        closing_return = (
                            quotes[at_date] * factor / base_price - 1
                        ) * 100

                    # Store return (carry forward last value for missing dates)
                    adj_data[date_idx][stock_idx + 1] = closing_return

    show_rel = bool(rel) and len(issues) > 1
    csv_rows, table_rows = ctr_series(adj_data, len(issues), show_rel)

    return render_template(
        "dbpub/ctr.html",
        issues=issues,
        adj_data=adj_data,
        show_rel=show_rel,
        csv_rows=csv_rows,
        table_rows=table_rows,
        rel=rel,
        start_date_str=start_date_str,
        colors=colors,
        stock_listings=stock_listings,
        nav_flags=nav_flags,
        org_nav=org_nav,
        today=date.today(),
    )


@bp.route("/hksolsmoves.asp")
def hksolsmoves_lowercase():
    """Lowercase alias for HKsolsmoves.asp - redirect to uppercase version"""
    from flask import redirect, url_for, request
    # Preserve query parameters when redirecting
    return redirect(url_for('dbpub_solicitors.hk_sols_moves', **request.args), code=301)


@bp.route("/hkpax.asp")
def hkpax():
    """
    HK Immigration Department passenger statistics
    Port of dbpub/hkpax.asp

    Query params:
    - t: passenger type ID (0=all passengers, default=0)
    - p: port ID (0=all ports, -1=all except airport, default=0)
    - f: frequency (0=daily, 1=weekly Sun-Sat, 2=weekly Mon-Sun, 3=monthly, 4=annual, default=4)

    Tables used: enigma.hkpx, enigma.hkpxtypes, enigma.hkports
    """
    from webbsite.asp_helpers import get_int
    from webbsite.db import execute_query
    from flask import render_template

    t = get_int("t", 0)  # passenger type
    p = get_int("p", 0)  # port
    f = get_int("f", 0)  # frequency (default to daily, matching ASP)

    # Validate frequency parameter
    if f < 0 or f > 4:
        f = 4

    # Get passenger type and port names for display
    pxtypes = execute_query(
        """
        SELECT 0 as id, 'All passengers' as name
        UNION
        SELECT id, name FROM enigma.hkpxtypes ORDER BY id
    """
    )

    ports = execute_query(
        """
        SELECT 0 as id, 'All ports' as name
        UNION
        SELECT -1 as id, 'All ports except airport' as name
        UNION
        SELECT id, name FROM enigma.hkports ORDER BY name
    """
    )

    # Get selected names
    px_name = next((row["name"] for row in pxtypes if row["id"] == t), "All passengers")
    port_name = next((row["name"] for row in ports if row["id"] == p), "All ports")

    # Build WHERE clause
    where_parts = []
    if t > 0:
        where_parts.append(f"pxtype = {t}")
    if p > 0:
        where_parts.append(f"port = {p}")
    elif p == -1:
        where_parts.append("port <> 1")

    where_clause = " AND " + " AND ".join(where_parts) if where_parts else ""

    # Determine grouping based on frequency
    freq_groups = {
        0: "d",  # daily
        1: "TO_CHAR(d, 'IYYY-IW')",  # weekly Sun-Sat (ISO week)
        2: "TO_CHAR(d - INTERVAL '1 day', 'IYYY-IW')",  # weekly Mon-Sun
        3: "EXTRACT(YEAR FROM d), EXTRACT(MONTH FROM d)",  # monthly
        4: "EXTRACT(YEAR FROM d)",  # annual
    }
    fgroup = freq_groups.get(f, freq_groups[4])

    # Query passenger data with aggregation
    pax_data = execute_query(
        f"""
        SELECT
            MIN(d) as d,
            SUM(arrivals) as arrivals,
            -SUM(departures) as departures,
            SUM(arrivals - departures) as net
        FROM enigma.hkpx
        WHERE 1=1 {where_clause}
        GROUP BY {fgroup}
        ORDER BY MIN(d)
    """
    )

    # Format data for Highcharts (convert to list for JSON serialization)
    chart_data = [
        [str(row["d"]), int(row["arrivals"]), int(row["departures"]), int(row["net"])]
        for row in pax_data
    ]

    return render_template(
        "dbpub/hkpax.html",
        t=t,
        p=p,
        f=f,
        px_name=px_name,
        port_name=port_name,
        pxtypes=pxtypes,
        ports=ports,
        pax_data=pax_data,
        chart_data=chart_data,
    )


@bp.route("/jail.asp")
def jail():
    """
    Hong Kong Correctional Services Department custody statistics
    Port of dbpub/jail.asp

    Query params:
    - j: jail/institution ID (0=all institutions, default=0)

    Tables used: enigma.prisoners, enigma.jails, enigma.jailtypes, enigma.prisorigin
    """
    from webbsite.asp_helpers import get_int
    from webbsite.db import execute_query
    from flask import render_template

    j = get_int("j", 0)  # jail ID

    # Get jail/institution details
    jail_name = "all institutions"
    type_txt = "all institutions"
    jail_type = 0

    if j > 0:
        jail_info = execute_query(
            """
            SELECT j.name, j.type, jt.txt
            FROM enigma.jails j
            JOIN enigma.jailtypes jt ON j.type = jt.id
            WHERE j.id = %s
        """,
            (j,),
        )
        if jail_info:
            jail_name = jail_info[0]["name"]
            jail_type = jail_info[0]["type"]
            type_txt = jail_info[0]["txt"] + "s"

    # Build WHERE clause for prisoner queries
    where_clause = f" AND jail = {j}" if j > 0 else ""

    # Query 1: Prisoners by type (convicted, remand, detainee) for selected institution(s)
    prisoners_by_type = execute_query(
        f"""
        SELECT
            d,
            SUM(convict) as c,
            SUM(remand) as r,
            SUM(detain) as dt,
            SUM(convict + remand + detain) as t,
            CASE WHEN SUM(convict + remand + detain) > 0
                 THEN ROUND(100.0 * SUM(convict) / SUM(convict + remand + detain), 2)
                 ELSE 0 END as c_pct,
            CASE WHEN SUM(convict + remand + detain) > 0
                 THEN ROUND(100.0 * SUM(remand) / SUM(convict + remand + detain), 2)
                 ELSE 0 END as r_pct,
            CASE WHEN SUM(convict + remand + detain) > 0
                 THEN ROUND(100.0 * SUM(detain) / SUM(convict + remand + detain), 2)
                 ELSE 0 END as dt_pct
        FROM enigma.prisoners
        WHERE 1=1 {where_clause}
        GROUP BY d
        ORDER BY d
    """
    )

    # Query 2: Breakdown by origin (for all institutions) OR by type (for specific jail type)
    if j == 0:
        # Breakdown by origin for all institutions
        prisoners_breakdown = execute_query(
            """
            SELECT
                d,
                local as val1,
                mtm as val2,
                nonlocal as val3,
                local + mtm + nonlocal as t,
                CASE WHEN local + mtm + nonlocal > 0
                     THEN ROUND(100.0 * local / (local + mtm + nonlocal), 2)
                     ELSE 0 END as val1_pct,
                CASE WHEN local + mtm + nonlocal > 0
                     THEN ROUND(100.0 * mtm / (local + mtm + nonlocal), 2)
                     ELSE 0 END as val2_pct,
                CASE WHEN local + mtm + nonlocal > 0
                     THEN ROUND(100.0 * nonlocal / (local + mtm + nonlocal), 2)
                     ELSE 0 END as val3_pct
            FROM enigma.prisorigin
            GROUP BY d, local, mtm, nonlocal
            ORDER BY d
        """
        )
    else:
        # Breakdown by type for this jail type
        prisoners_breakdown = execute_query(
            f"""
            SELECT
                d,
                SUM(convict) as val1,
                SUM(remand) as val2,
                SUM(detain) as val3,
                SUM(convict + remand + detain) as t,
                CASE WHEN SUM(convict + remand + detain) > 0
                     THEN ROUND(100.0 * SUM(convict) / SUM(convict + remand + detain), 2)
                     ELSE 0 END as val1_pct,
                CASE WHEN SUM(convict + remand + detain) > 0
                     THEN ROUND(100.0 * SUM(remand) / SUM(convict + remand + detain), 2)
                     ELSE 0 END as val2_pct,
                CASE WHEN SUM(convict + remand + detain) > 0
                     THEN ROUND(100.0 * SUM(detain) / SUM(convict + remand + detain), 2)
                     ELSE 0 END as val3_pct
            FROM enigma.prisoners p
            JOIN enigma.jails j ON p.jail = j.id
            WHERE j.type = {jail_type}
            GROUP BY d
            ORDER BY d
        """
        )

    # Get list of jails for dropdown
    jails_list = execute_query(
        """
        SELECT * FROM (
            SELECT 0 as id, 'All institutions' as name
            UNION
            SELECT id, name FROM enigma.jails
        ) t
        ORDER BY id <> 0, name
    """
    )

    # Format data for Highcharts
    chart1_data = [
        [str(row["d"]), int(row["c"]), int(row["r"]), int(row["dt"])]
        for row in prisoners_by_type
    ]
    chart2_data = [
        [str(row["d"]), float(row["c_pct"]), float(row["r_pct"]), float(row["dt_pct"])]
        for row in prisoners_by_type
    ]
    chart3_data = (
        [
            [str(row["d"]), int(row["val1"]), int(row["val2"]), int(row["val3"])]
            for row in prisoners_breakdown
        ]
        if prisoners_breakdown
        else []
    )
    chart4_data = (
        [
            [
                str(row["d"]),
                float(row["val1_pct"]),
                float(row["val2_pct"]),
                float(row["val3_pct"]),
            ]
            for row in prisoners_breakdown
        ]
        if prisoners_breakdown
        else []
    )

    return render_template(
        "dbpub/jail.html",
        j=j,
        jail_name=jail_name,
        type_txt=type_txt,
        jails_list=jails_list,
        prisoners_by_type=prisoners_by_type,
        prisoners_breakdown=prisoners_breakdown,
        chart1_data=chart1_data,
        chart2_data=chart2_data,
        chart3_data=chart3_data,
        chart4_data=chart4_data,
    )


@bp.route("/orgdata.asp")
def orgdata():
    """
    Port of dbpub/orgdata.asp
    Comprehensive organization/company data page showing:
    - Basic info (domicile, incorporation, type, etc.)
    - Foreign registrations
    - ESS COVID-19 subsidy data
    - Name and domicile history
    - Securities (listed equities, debt, preference shares)
    - Governance ratings
    - Reorganization history

    Query params:
    - p: personid (organization ID)
    - code: stock code (converts to personid)
    - s1, s2, s3: sort parameters for holders/holdings/debt tables
    - x: expand parameter

    Tables used: weborgs view, lsorgs, orgdata, freg, oldcrf, ess,
                 nameChanges, domChanges, reorg, stocklistings, issue, etc.
    """
    from webbsite.asp_helpers import get_int, get_str

    # Get query parameters
    person_id = get_int("p", 0)
    code = get_int("code", 0)
    s1 = get_str("s1", "")
    s2 = get_str("s2", "")
    s3 = get_str("s3", "")
    # The holdings view: flat (n) unless expanded (y), which is the ASP's
    # default. "c" left the Simple/Expanded toggle lit on the wrong button.
    expand = get_str("x", "n")
    if expand not in ("n", "y"):
        expand = "n"

    # Convert stock code to personid if provided
    if code > 0:
        # Pad stock code: 4 digits for Main Board (1-9999), 5 digits for GEM (80000+)
        padded_code = str(code).zfill(5) if code >= 8000 else str(code).zfill(4)
        result = execute_query(
            """
            SELECT COALESCE((
                SELECT orgid FROM enigma.WebListings
                WHERE StockCode = %s
                AND (DelistDate IS NULL OR DelistDate >= NOW())
            ), 0) as personid
        """,
            (padded_code,),
        )
        if result:
            person_id = result[0]["personid"]

    # Initialize variables
    name = "No record found"
    org_data = None
    title = name
    lsid = None
    year_end_data = None
    registry_links = {}

    # Registry URL templates by domicile ID
    registry_url_templates = {
        1: "https://www.e-services.cr.gov.hk/ICRIS3EP/system/home.do",
        2: "https://find-and-update.company-information.service.gov.uk/company/{incid}",
        25: "https://www.companiesoffice.govt.nz/companies/app/ui/pages/companies/{incid}",
        16: "http://abr.business.gov.au/SearchByAbn.aspx?SearchText={incid_nospace}",
        23: "https://www.ic.gc.ca/app/scr/cc/CorporationsCanada/fdrlCrpDtls.html?corpId={incid_nodash}",
        46: "https://datacvr.virk.dk/data/visenhed?language=en-gb&enhedstype=virksomhed&id={incid}",
        112: "https://find-and-update.company-information.service.gov.uk/company/{incid}",
        116: "https://find-and-update.company-information.service.gov.uk/company/{incid}",
        288: "http://corp.sec.state.ma.us/CorpWeb/CorpSearch/CorpSummary.aspx?FEIN={incid}",
        311: "https://find-and-update.company-information.service.gov.uk/company/{incid}",
    }

    if person_id > 0:
        # Get main organization data from weborgs view
        org_result = execute_query(
            """
            SELECT * FROM enigma.weborgs WHERE OrgID = %s
        """,
            (person_id,),
        )

        if org_result:
            org_data = org_result[0]
            name = org_data["org"] if org_data["org"] else "No record found"
            title = name
            if org_data["cname"]:
                title = f"{title} {org_data['cname']}"
        else:
            # Check if this person was merged into another
            merged = execute_query(
                """
                SELECT newp FROM enigma.mergedpersons WHERE oldp = %s
            """,
                (person_id,),
            )
            if merged:
                # Redirect to new personid
                from flask import redirect, url_for

                return redirect(url_for("dbpub.orgdata", p=merged[0]["newp"]))

        # Get Law Society ID if applicable
        if org_data:
            lsorg_result = execute_query(
                """
                SELECT lsid FROM enigma.lsorgs
                WHERE NOT dead AND personid = %s
            """,
                (person_id,),
            )
            if lsorg_result:
                lsid = lsorg_result[0]["lsid"]

            # Get year-end data
            yearend_result = execute_query(
                """
                SELECT YearEndDate, YearEndMonth
                FROM enigma.orgdata
                WHERE PersonID = %s AND YearEndDate IS NOT NULL
            """,
                (person_id,),
            )
            if yearend_result:
                year_end_data = yearend_result[0]

    # Foreign registrations
    foreign_regs = []
    if person_id > 0 and org_data:
        foreign_regs = execute_query(
            """
            SELECT f.hostDom, d.A2, f.regID, f.regDate, f.cesDate,
                   d.friendly, o.crn as oldcrn
            FROM enigma.freg f
            JOIN enigma.domiciles d ON f.hostDom = d.id
            LEFT JOIN enigma.oldcrf o ON f.id = o.fregID
            WHERE f.orgid = %s
        """,
            (person_id,),
        )

    # ESS COVID-19 subsidy data
    ess_data = []
    ess_totals = {}
    if person_id > 0 and org_data:
        # Check if ESS data exists
        ess_check = execute_query(
            """
            SELECT EXISTS(SELECT 1 FROM enigma.ess WHERE orgid = %s) as has_ess
        """,
            (person_id,),
        )

        if ess_check and ess_check[0]["has_ess"]:
            # Aggregate ESS data by eName/cName across phases
            ess_data = execute_query(
                """
                SELECT eName, cName,
                       SUM(CASE WHEN phase=1 THEN 1 ELSE 0 END) as p1,
                       SUM(CASE WHEN phase=2 THEN 1 ELSE 0 END) as p2,
                       SUM(amt) as amt,
                       ROUND(AVG(hds), 0) as hds,
                       ROUND(SUM(amt) / NULLIF(AVG(hds), 0), 0) as avg
                FROM (
                    SELECT eName, cName, phase, SUM(amt) as amt, SUM(heads) as hds
                    FROM enigma.ess
                    WHERE orgid = %s
                    GROUP BY eName, cName, phase
                ) t
                GROUP BY eName, cName
                ORDER BY eName, cName
            """,
                (person_id,),
            )

            # Calculate totals if multiple entries
            if len(ess_data) > 1:
                sum_amt = sum(row["amt"] or 0 for row in ess_data)
                sum_hds = sum(row["hds"] or 0 for row in ess_data)
                ess_totals = {
                    "amt": sum_amt,
                    "hds": sum_hds,
                    "avg": round(sum_amt / sum_hds, 0) if sum_hds > 0 else 0,
                }

    # Governance rating data (aggregate only, no user ratings yet)
    # Note: ratings table may not exist yet - feature not implemented
    rating_data = {}

    # Name history
    name_history = []
    if person_id > 0 and org_data:
        name_history = execute_query(
            """
            SELECT OldName, CAST(oldcName AS TEXT) as oldcName,
                   CASE
                       WHEN dateAcc = 3 THEN 'U'
                       WHEN dateAcc IN (1, 4) THEN TO_CHAR(dateChanged, 'YYYY')
                       WHEN dateAcc IN (2, 5) THEN TO_CHAR(dateChanged, 'YYYY-MM')
                       ELSE TO_CHAR(dateChanged, 'YYYY-MM-DD')
                   END as chg
            FROM enigma.nameChanges
            WHERE (OldName IS NOT NULL OR oldCName IS NOT NULL)
              AND personid = %s
            ORDER BY DateChanged DESC
        """,
            (person_id,),
        )

    # Domicile history
    dom_history = []
    if person_id > 0 and org_data:
        dom_history = execute_query(
            """
            SELECT d.fullName,
                   CASE
                       WHEN c.dateAcc = 3 THEN 'U'
                       WHEN c.dateAcc IN (1, 4) THEN TO_CHAR(c.dateChanged, 'YYYY')
                       WHEN c.dateAcc IN (2, 5) THEN TO_CHAR(c.dateChanged, 'YYYY-MM')
                       ELSE TO_CHAR(c.dateChanged, 'YYYY-MM-DD')
                   END as chg
            FROM enigma.domChanges c
            JOIN enigma.domiciles d ON c.oldDom = d.id
            WHERE c.orgid = %s
            ORDER BY c.dateChanged DESC
        """,
            (person_id,),
        )

    # Reorganized from
    reorg_from = []
    if person_id > 0 and org_data:
        reorg_from = execute_query(
            """
            SELECT r.fromOrg, o.Name1 as name, o.cname,
                   CASE
                       WHEN r.effAcc = 3 THEN 'U'
                       WHEN r.effAcc IN (1, 4) THEN TO_CHAR(r.effDate, 'YYYY')
                       WHEN r.effAcc IN (2, 5) THEN TO_CHAR(r.effDate, 'YYYY-MM')
                       ELSE TO_CHAR(r.effDate, 'YYYY-MM-DD')
                   END as chg
            FROM enigma.reorg r
            JOIN enigma.organisations o ON r.fromOrg = o.personid
            WHERE r.toOrg = %s
        """,
            (person_id,),
        )

    # Reorganized to
    reorg_to = []
    if person_id > 0 and org_data:
        reorg_to = execute_query(
            """
            SELECT r.toOrg, o.Name1 as name, o.cname,
                   CASE
                       WHEN r.effAcc = 3 THEN 'U'
                       WHEN r.effAcc IN (1, 4) THEN TO_CHAR(r.effDate, 'YYYY')
                       WHEN r.effAcc IN (2, 5) THEN TO_CHAR(r.effDate, 'YYYY-MM')
                       ELSE TO_CHAR(r.effDate, 'YYYY-MM-DD')
                   END as chg
            FROM enigma.reorg r
            JOIN enigma.organisations o ON r.toOrg = o.personid
            WHERE r.fromOrg = %s
        """,
            (person_id,),
        )

    # HK-listed equities (by type)
    equity_types = []
    if person_id > 0 and org_data:
        equity_types = execute_query(
            """
            SELECT DISTINCT sl.issueid as i, st.typeLong,
                   COALESCE(c.currency, 'HKD') as curr,
                   st.listord, st.typeShort, i.expmat
            FROM enigma.stocklistings sl
            JOIN enigma.issue i ON sl.issueid = i.ID1
            JOIN enigma.sectypes st ON i.typeID = st.typeID
            LEFT JOIN enigma.currencies c ON i.SEHKcurr = c.id
            WHERE i.typeID NOT IN (5, 40, 41, 46)
              AND sl.stockExID IN (1, 20, 22, 23, 38, 71)
              AND i.issuer = %s
            ORDER BY st.listord, st.typeShort, i.expmat
        """,
            (person_id,),
        )

    # For each equity type, get detailed stock listing and navigation data.
    # Two queries for all of them: it was five per issue (Sentry WEBBSITE-2M).
    issue_ids = list(dict.fromkeys(e["i"] for e in equity_types))
    listings_by_issue, flags_by_issue = {}, {}
    if issue_ids:
        # Stock listings per issue (equivalent to HKlistings)
        for row in execute_query(
            """
            SELECT sl.*, l.shortname as exchange_name
            FROM enigma.stocklistings sl
            JOIN enigma.listings l ON sl.stockExID = l.stockExID
            WHERE sl.stockExID IN (1, 20, 22, 23, 38, 71)
              AND sl.issueid = ANY(%s)
            ORDER BY sl.issueid, sl.firstTradeDate
        """,
            (issue_ids,),
        ):
            listings_by_issue.setdefault(row["issueid"], []).append(row)
        # Security type (navigation logic) and which data pages exist
        flags_by_issue = {
            row["id1"]: row
            for row in execute_query(
                """
                SELECT i.ID1, i.typeID,
                       EXISTS(SELECT 1 FROM enigma.issuedshares WHERE issueid = i.ID1) AS has_outstanding,
                       EXISTS(SELECT 1 FROM enigma.sfcshort WHERE issueid = i.ID1) AS has_short,
                       EXISTS(SELECT 1 FROM enigma.sdi WHERE issueid = i.ID1) AS has_sdi
                FROM enigma.issue i
                WHERE i.ID1 = ANY(%s)
            """,
                (issue_ids,),
            )
        }

    equity_details = []
    for equity in equity_types:
        issue_id = equity["i"]
        # A copy per equity row: the stock codes are formatted in place below.
        listings = [dict(r) for r in listings_by_issue.get(issue_id, [])]
        flags = flags_by_issue.get(issue_id, {})
        sec_type = flags.get("typeid")

        # Determine navigation flags
        has_hk_listed = len(listings) > 0
        latest_listing = listings[0] if listings else None
        delist_date = latest_listing["delistdate"] if latest_listing else None
        stock_ex_id = latest_listing["stockexid"] if latest_listing else None

        # Check for buybacks (not for rights/convertible bonds)
        has_buybacks = has_hk_listed and sec_type not in (2, 41)
        has_outstanding = flags.get("has_outstanding", False)
        has_short = flags.get("has_short", False)

        # Check for CCASS (after Jun 26 2007, not rights/convertible/notes)
        from datetime import date as date_type

        ccass_on = False
        if has_hk_listed and sec_type not in (2, 40, 41):
            if delist_date is None or delist_date >= date_type(2007, 6, 26):
                ccass_on = True

        has_sdi = flags.get("has_sdi", False)

        # Format stock codes (5 digits, zero-padded)
        for listing in listings:
            if listing["stockcode"]:
                listing["stockcode_formatted"] = str(listing["stockcode"]).zfill(5)
            else:
                listing["stockcode_formatted"] = ""

        equity_details.append(
            {
                "issue_id": issue_id,
                "typelong": equity["typelong"],
                "curr": equity["curr"],
                "listings": listings,
                "sec_type": sec_type,
                "has_buybacks": has_buybacks,
                "has_outstanding": has_outstanding,
                "has_short": has_short,
                "ccass_on": ccass_on,
                "has_sdi": has_sdi,
                "has_hk_listed": has_hk_listed,
                "stock_ex_id": stock_ex_id,
                "delist_date": delist_date,
            }
        )

    # Listed debt and preference shares
    debt_securities = []
    if person_id > 0 and org_data:
        # Build ORDER BY based on s3 parameter
        order_by_map = {
            "cpndn": "i.coupon DESC, i.expmat DESC",
            "cpnup": "i.coupon, i.expmat",
            "ftddn": "sl.firstTradeDate DESC, i.expmat DESC",
            "ftdup": "sl.firstTradeDate, i.expmat",
            "matup": "i.expmat, sl.firstTradeDate",
            "osdn": "c.currency, os DESC, sl.delistDate DESC",
            "osup": "c.currency, os, sl.delistDate DESC",
            "matdn": "i.expmat DESC, sl.firstTradeDate DESC",  # default
        }
        if not s3:
            s3 = "matdn"
        order_by = order_by_map.get(s3, order_by_map["matdn"])

        # Query debt securities
        # Note: outstanding() function not available, using NULL for now
        debt_securities = execute_query(
            f"""
            SELECT sl.issueid, sl.stockId, sl.stockCode,
                   sl.firstTradeDate, sl.finalTradeDate, sl.delistDate,
                   CASE
                       WHEN i.expAcc = 0 THEN TO_CHAR(i.expmat, 'YYYY-MM-DD')
                       WHEN i.expAcc = 1 THEN TO_CHAR(i.expmat, 'YYYY-MM')
                       ELSE TO_CHAR(i.expmat, 'YYYY')
                   END as exp,
                   st.typeShort, i.coupon, i.floating,
                   c.currency,
                   CASE WHEN sl.delistDate IS NULL OR sl.delistDate > CURRENT_DATE
                        THEN ROUND((enigma.outstanding(sl.issueid, NULL) / 1000000)::numeric, 2)
                   END AS os
            FROM enigma.stocklistings sl
            JOIN enigma.issue i ON sl.issueid = i.ID1
            JOIN enigma.sectypes st ON i.typeID = st.typeID
            LEFT JOIN enigma.currencies c ON i.SEHKcurr = c.id
            WHERE i.typeID IN (5, 40, 41, 46)
              AND i.issuer = %s
            ORDER BY {order_by}
        """,
            (person_id,),
        )

    # Unlisted securities
    unlisted_securities = []
    if person_id > 0 and org_data:
        unlisted_securities = execute_query(
            """
            SELECT i.ID1 as issueid, st.typeLong,
                   EXISTS(
                       SELECT 1 FROM enigma.issuedshares
                       WHERE issueid = i.ID1
                   ) as has_outstanding
            FROM enigma.issue i
            JOIN enigma.secTypes st ON i.typeID = st.typeID
            LEFT JOIN enigma.stocklistings sl ON i.ID1 = sl.issueid
            WHERE sl.issueid IS NULL
              AND i.typeID NOT IN (1, 2, 40, 41)
              AND i.issuer = %s
        """,
            (person_id,),
        )

    # Old SFC IDs
    old_sfc_ids = []
    if person_id > 0 and org_data and org_data.get("sfcid"):
        old_sfc_ids = execute_query(
            """
            SELECT sfcid, SFCri, TO_CHAR(until, 'YYYY-MM-DD') as until
            FROM enigma.oldsfcids
            WHERE orgid = %s
            ORDER BY until DESC
        """,
            (person_id,),
        )

    # Check if ever listed (for holders section), and the navigation menu
    # visibility checks (orgBar equivalent): one query, it was ten in a row
    # (Sentry WEBBSITE-2Q).
    ever_listed = False
    nav_has_directorships = False
    nav_has_pay = False
    nav_has_advisers = False
    nav_has_adviserships = False
    nav_has_sfc_licenses = False
    nav_has_documents = False
    nav_has_stories = False
    nav_has_lir_team = False
    ccass_part_id = None

    if person_id > 0:
        p = person_id
        nav = execute_query(
            """
            SELECT
                CASE WHEN %s THEN enigma.everlistco(%s) END AS ever_listed,
                -- Directorships (shows Officers + Overlaps)
                EXISTS(SELECT 1 FROM enigma.directorships WHERE company = %s) AS has_directorships,
                EXISTS(SELECT 1 FROM enigma.documents WHERE docTypeID = 0 AND pay AND orgid = %s) AS has_pay,
                EXISTS(SELECT 1 FROM enigma.adviserships WHERE company = %s) AS has_advisers,
                -- Acts as adviser
                EXISTS(SELECT 1 FROM enigma.adviserships WHERE adviser = %s) AS has_adviserships,
                EXISTS(SELECT 1 FROM enigma.olicrec WHERE orgid = %s) AS has_sfc_licenses,
                (SELECT partID FROM ccass.participants WHERE personid = %s LIMIT 1) AS partid,
                EXISTS(SELECT 1 FROM enigma.documents WHERE orgid = %s) AS has_documents,
                EXISTS(SELECT 1 FROM enigma.personstories WHERE personid = %s) AS has_stories,
                EXISTS(SELECT 1 FROM enigma.lirorgteam WHERE orgid = %s) AS has_lir_team
        """,
            (bool(org_data), p, p, p, p, p, p, p, p, p, p),
        )[0]
        ever_listed = nav["ever_listed"] if org_data else False
        nav_has_directorships = nav["has_directorships"]
        nav_has_pay = nav["has_pay"]
        nav_has_advisers = nav["has_advisers"]
        nav_has_adviserships = nav["has_adviserships"]
        nav_has_sfc_licenses = nav["has_sfc_licenses"]
        if nav["partid"]:
            ccass_part_id = nav["partid"]
        nav_has_documents = nav["has_documents"]
        nav_has_stories = nav["has_stories"]
        # LIR team, or HKEX (personid 9643), regulated by SFC
        nav_has_lir_team = nav["has_lir_team"] or person_id == 9643

    # Web sites data
    websites = []
    if person_id > 0:
        websites = execute_query(
            """
            SELECT url, dead
            FROM enigma.web
            WHERE personid = %s
            ORDER BY dead, url
        """,
            (person_id,),
        )

    # Generate registry links if we have org data
    if org_data and org_data.get("incid"):
        dom_id = org_data.get("domid")
        inc_id = org_data["incid"]

        if dom_id in registry_url_templates:
            template = registry_url_templates[dom_id]
            registry_links[dom_id] = {
                "url": template.format(
                    incid=inc_id,
                    incid_nospace=inc_id.replace(" ", ""),
                    incid_nodash=inc_id.replace("-", ""),
                ),
                "use_ukuri": org_data.get("ukuri", False)
                and dom_id in [2, 112, 116, 311],
            }

    # crhk.guru registry-profile deep link for the contextual cross-link banner
    # (webbsite/templates/site/banner.html). HK-domicile companies only
    # (domid == 1); prefer the current incorporation number, fall back to the
    # pre-2023 CR number. crhk_company_url() returns None for anything outside its
    # strict [0-9Ff] allowlist, so the banner never emits a guaranteed-404 link.
    crhk_url = None
    if org_data and org_data.get("domid") == 1:
        crhk_url = crhk_company_url(org_data.get("incid")) or crhk_company_url(
            org_data.get("oldcrn")
        )

    # Holdings section - show what this organization holds in other companies
    holdings_data = []
    holdings_tree = []
    has_holdings = False

    if person_id > 0:
        # Check if any holdings exist
        check_result = execute_query(
            """
            SELECT EXISTS(
                SELECT 1 FROM enigma.webholdings3
                WHERE personid = %s
                  AND (shares > 0 OR stake > 0 OR (shares IS NULL AND stake IS NULL))
            ) as has_data
        """,
            (person_id,),
        )
        has_holdings = check_result[0]["has_data"] if check_result else False

        if has_holdings:
            # Sort order mapping (parameter s2 controls holdings sort)
            holdings_sort_mappings = {
                "stakup": "stakecomp, name",
                "stakdn": "stakecomp DESC, name",
                "namedn": "name DESC",
                "namup": "name",
                # The ASP's Issuer header sent nameup, which fell through to its
                # default -- also name order -- so it worked by accident. Named
                # here so it works on purpose.
                "nameup": "name",
                "incdup": "incdate, name",
                "incddn": "incdate DESC, name",
                "domiup": "a2, name",
                "domidn": "a2 DESC, name",
            }
            holdings_sort = holdings_sort_mappings.get(s2, "name")

            if expand == "y":
                # Expanded mode - build recursive tree (helper lives in corporate;
                # deferred import avoids a circular import at module load).
                from webbsite.routes.dbpub.corporate import _build_holdings_tree

                org_tracker = {person_id: 0}
                _build_holdings_tree(
                    person_id, 0, holdings_sort, holdings_tree, org_tracker
                )
            else:
                # Simple mode - flat table
                # Match ASP query pattern: nested subquery with SELECT * inner query
                holdings_data = execute_query(
                    f"""
                    SELECT personid, issue, holdingdate, shares, stake, friendly, a2,
                           name, orgtype, sectype, typeshort, issuer, stakecomp,
                           CASE
                               WHEN incacc = 3 THEN 'U'
                               WHEN incacc IN (1, 4) THEN TO_CHAR(incdate, 'YYYY')
                               WHEN incacc IN (2, 5) THEN TO_CHAR(incdate, 'YYYY-MM')
                               ELSE TO_CHAR(incdate, 'YYYY-MM-DD')
                           END as inc
                    FROM (
                        SELECT *,
                               CASE
                                   WHEN shares IS NULL THEN stake
                                   ELSE shares / NULLIF(
                                       (SELECT outstanding
                                        FROM enigma.issuedshares
                                        WHERE issueid = issue
                                          AND atdate <= CURRENT_DATE
                                        ORDER BY atdate DESC
                                        LIMIT 1), 0)
                               END AS stakecomp
                        FROM enigma.webholdings3
                        WHERE personid = %s
                    ) AS t1
                    WHERE shares > 0 OR stake > 0 OR (shares IS NULL AND stake IS NULL)
                    ORDER BY {holdings_sort}
                """,
                    (person_id,),
                )

    return render_template(
        "dbpub/orgdata.html",
        person_id=person_id,
        name=name,
        title=title,
        org=org_data,
        lsid=lsid,
        year_end_data=year_end_data,
        foreign_regs=foreign_regs,
        ess_data=ess_data,
        ess_totals=ess_totals,
        rating_data=rating_data,
        name_history=name_history,
        dom_history=dom_history,
        reorg_from=reorg_from,
        reorg_to=reorg_to,
        equity_details=equity_details,
        debt_securities=debt_securities,
        unlisted_securities=unlisted_securities,
        old_sfc_ids=old_sfc_ids,
        ever_listed=ever_listed,
        registry_links=registry_links,
        crhk_url=crhk_url,
        websites=websites,
        nav_has_directorships=nav_has_directorships,
        nav_has_pay=nav_has_pay,
        nav_has_advisers=nav_has_advisers,
        nav_has_adviserships=nav_has_adviserships,
        nav_has_sfc_licenses=nav_has_sfc_licenses,
        nav_has_documents=nav_has_documents,
        nav_has_stories=nav_has_stories,
        nav_has_lir_team=nav_has_lir_team,
        ccass_part_id=ccass_part_id,
        has_holdings=has_holdings,
        holdings_data=holdings_data,
        holdings_tree=holdings_tree,
        today=date.today(),
        s1=s1,
        s2=s2,
        s3=s3,
        expand=expand,
    )


def _period_quote_query(issue_id, freq, wd, current_adj, order_by):
    """Build the (query, params) for daily/weekly/monthly/yearly adjusted quotes.

    Used by hpw.asp. Replicates the original ccass.weekq/monthq/yearq/dailyq stored
    procs inline (those weren't migrated to PG). `order_by` is a pre-validated
    ORDER BY fragment over the output aliases. Columns (in order): atdate,
    settledate, susp, days, closing, bid, ask, turn, adjclose, adjbid, adjask,
    adjlow, adjhigh, adjvol, adjvwap.
    """
    a, i = current_adj, issue_id
    if freq == "m":
        grp = "DATE_TRUNC('month', q.atDate)"
        extra_params = ()
    elif freq == "y":
        grp = "DATE_TRUNC('year', q.atDate)"
        extra_params = ()
    else:  # weekly, ending on weekday wd
        off = 7 - wd
        grp = ("EXTRACT(YEAR FROM q.atDate + INTERVAL '%s days'), "
               "EXTRACT(WEEK FROM q.atDate + INTERVAL '%s days')")
        extra_params = (off, off)

    # One adjustment lookup per day, where three function calls per day and three per
    # period took most of a long-listed stock's time (sqlfrag). A CTE used twice is
    # materialised, so it is not repeated.
    query = f"""
        WITH days AS (
            SELECT q.atDate, q.low, q.high, q.vol, q.turn, q.susp, q.closing, q.bid, q.ask,
                   {cum_adjust("%s", "q.atDate")} AS cum
            FROM ccass.quotes q
            WHERE q.issueid = %s
        ),
        agg AS (
            SELECT MAX(q.atDate) AS atdate,
                   MIN(CASE WHEN q.low > 0 THEN q.low * (%s / q.cum) END) AS adjlow,
                   MAX(q.high * (%s / q.cum)) AS adjhigh,
                   SUM(q.vol / (%s / q.cum)) AS adjvol,
                   SUM(q.turn) AS turn,
                   SUM(CAST(q.susp AS INTEGER)) AS susp,
                   COUNT(*) AS days
            FROM days q
            GROUP BY {grp}
        )
        SELECT agg.atdate, c.settleDate AS settledate, agg.susp, agg.days,
               q.closing, q.bid, q.ask, agg.turn,
               q.closing * (%s / q.cum) AS adjclose,
               q.bid * (%s / q.cum) AS adjbid,
               q.ask * (%s / q.cum) AS adjask,
               agg.adjlow, agg.adjhigh, agg.adjvol,
               CASE WHEN agg.adjvol <> 0 THEN agg.turn / agg.adjvol ELSE 0 END AS adjvwap
        FROM agg
        JOIN days q ON agg.atdate = q.atDate
        JOIN ccass.calendar c ON agg.atdate = c.tradeDate
        ORDER BY {order_by}
    """
    params = (i, i, a, a, a, *extra_params, a, a, a)
    return query, params


_HPW_SORT = {
    "acup": "adjclose, atdate", "acdn": "adjclose DESC, atdate",
    "dateup": "atdate", "datedn": "atdate DESC",
    "turndn": "turn DESC, atdate", "turnup": "turn, atdate",
    "voldn": "adjvol DESC, atdate DESC", "volup": "adjvol, atdate",
    "vwdn": "adjvwap DESC, atdate DESC", "vwup": "adjvwap, atdate",
}


@bp.route("/hpw.asp")
def hpw():
    """Historic prices (weekly/monthly/yearly) with Webb-site Total Returns -
    port of hpw.asp. Aggregation inlined via _period_quote_query."""
    i, name, p = _resolve_stock(get_int("i", 0), get_int("sc", 0))

    f = get_str("f", "w")
    if f not in ("w", "m", "y"):
        f = "w"
    wd = get_int("wd", 6)
    if wd < 2 or wd > 6:
        wd = 6
    sort = get_str("sort", "datedn")
    if sort not in _HPW_SORT:
        sort = "datedn"

    rows = []
    if i > 0:
        current_adj = execute_scalar(
            "SELECT enigma.getadjust(%s, CURRENT_DATE)", (i,)
        ) or 1.0
        query, params = _period_quote_query(i, f, wd, current_adj, _HPW_SORT[sort])
        rows = execute_query(query, params, timeout_s=25)
        ac = [row["adjclose"] for row in rows]
        sd = [row["settledate"] for row in rows]
        epoch = date(2007, 6, 25)
        for x, row in enumerate(rows):
            row["tr"] = None
            row["d1"] = None  # period-start settle date, for the CCASS-movement link
            if sort == "datedn":
                if x < len(rows) - 1 and ac[x] and ac[x + 1]:
                    row["tr"] = ac[x] / ac[x + 1] - 1
                row["d1"] = sd[x + 1] if x < len(rows) - 1 else epoch
            elif sort == "dateup":
                if x > 0 and ac[x] and ac[x - 1]:
                    row["tr"] = ac[x] / ac[x - 1] - 1
                row["d1"] = sd[x - 1] if x > 0 else epoch

    return render_template(
        "dbpub/hpw.html", i=i, name=name, p=p, f=f, wd=wd, sort=sort, rows=rows,
        epoch26=date(2007, 6, 25),
    )


def _resolve_stock(i, sc):
    """Resolve (issueID, stock name, issuer personID) from i or stock code sc.
    stockcode is a zero-padded varchar ('0005'), so normalise with LPAD."""
    if sc > 0:
        r = execute_query(
            """SELECT iss.id1 FROM enigma.stocklistings sl
               JOIN enigma.issue iss ON sl.issueid = iss.id1
               WHERE LPAD(sl.stockcode, 8, '0') = LPAD(%s, 8, '0')
               ORDER BY (sl.delistdate IS NULL) DESC, sl.delistdate DESC NULLS LAST LIMIT 1""",
            (str(sc),),
        )
        if r:
            i = r[0]["id1"]
    if i > 0:
        nm = execute_query(
            """SELECT o.name1, o.personid FROM enigma.issue iss
               JOIN enigma.organisations o ON iss.issuer = o.personid WHERE iss.id1 = %s""",
            (i,),
        )
        if nm:
            return i, nm[0]["name1"], nm[0]["personid"]
        return 0, "No such stock", 0
    return i, "", 0


@bp.route("/hpup.asp")
def hpup():
    """Parallel-trading counter quotes - port of hpup.asp."""
    i, name, p = _resolve_stock(get_int("i", 0), get_int("sc", 0))
    sort = get_str("sort", "datedn")
    order_map = {
        "turndn": "turn DESC, atdate", "turnup": "turn, atdate",
        "dateup": "atdate", "datedn": "atdate DESC",
    }
    if sort not in order_map:
        sort = "datedn"
    rows = []
    if i > 0:
        rows = execute_query(
            f"""
            SELECT atdate, susp, closing, bid, ask, high, low, vol, turn,
                   CASE WHEN vol = 0 THEN 0 ELSE turn / vol END AS vwap
            FROM ccass.pquotes WHERE issueid = %s ORDER BY {order_map[sort]}
            """,
            (i,),
        )
    return render_template("dbpub/hpup.html", i=i, name=name, p=p, sort=sort, rows=rows)


@bp.route("/offsum.asp")
def offsum():
    """Main-board officer summary for an org at a snapshot date - port of offsum.asp.

    The MySQL offsum() proc (not migrated) merges each director's consecutive
    main-board tenures, then reports appt/res (accuracy-adjusted via
    enigma.msdateacc) and service years (enigma.service) as of date d. Replicated
    here with window functions (same tenure-merge as leagueDirsHK).
    """
    p = get_int("p", 0)
    sort = get_str("sort", "")
    hide = get_str("hide", "N")
    if hide not in ("Y", "N"):
        hide = "N"
    u = get_bool("u")
    d = get_str("d", "") or date.today().isoformat()
    try:
        date.fromisoformat(d)
    except (ValueError, TypeError):
        d = date.today().isoformat()

    nm = execute_query("SELECT name1, COALESCE(orgtype, 0) AS orgtype FROM enigma.organisations WHERE personid = %s", (p,))
    name = nm[0]["name1"] if nm else ""
    orgtype = nm[0]["orgtype"] if nm else 0
    if not sort:
        sort = "appup" if orgtype == 14 else "namup"

    order_map = {
        "namup": "name, app_date", "namdn": "name DESC, app_date",
        "appup": "app_date, name", "appdn": "app_date DESC, name",
        "resup": "res_date, name", "resdn": "res_date DESC, name",
        "agedn": "yob, name, app_date", "ageup": "yob DESC, app_date",
        "serdn": "service DESC, name", "serup": "service, name",
        "sexup": "sex, name, app_date", "sexdn": "sex DESC, name, app_date",
    }
    if sort not in order_map:
        sort = "namup"

    hide_sql = ""
    if hide == "Y":
        hide_sql += " AND (m.res_date IS NULL OR m.res_date > %s OR m.res_acc = 3)"
    if u:
        hide_sql += " AND (m.res_acc IS NULL OR m.res_acc <> 3)"
    sql = f"""
        WITH ordered AS (
            SELECT d.id1, d.director, d.apptdate, d.apptacc, d.resdate, d.resacc,
                   LAG(d.resdate) OVER (PARTITION BY d.director ORDER BY d.apptdate) AS prev_res
            FROM enigma.directorships d
            JOIN enigma.positions ps ON d.positionid = ps.positionid
            WHERE d.company = %s AND ps.rank = 1
        ),
        grp AS (
            SELECT *,
                   SUM(CASE WHEN apptdate IS NULL OR prev_res IS NULL OR apptdate <> prev_res
                            THEN 1 ELSE 0 END)
                   OVER (PARTITION BY director ORDER BY apptdate) AS tg
            FROM ordered
        ),
        m AS (
            SELECT director,
                   MIN(apptdate) AS app_date,
                   (array_agg(apptacc ORDER BY apptdate))[1] AS app_acc,
                   MAX(resdate) AS res_date,
                   (array_agg(resacc ORDER BY apptdate DESC))[1] AS res_acc
            FROM grp GROUP BY director, tg
        )
        SELECT (pe.name1 || COALESCE(', ' || pe.name2, '') || COALESCE(' ' || pe.cname, '')) AS name,
               enigma.msdateacc(m.app_date, m.app_acc) AS app,
               enigma.msdateacc(m.res_date, m.res_acc) AS res,
               m.app_date, m.res_date, pe.yob, pe.sex, m.director AS dirid,
               enigma.service(m.app_date, m.res_date, %s) AS service
        FROM m JOIN enigma.people pe ON m.director = pe.personid
        WHERE (m.app_date IS NULL OR m.app_date <= %s){hide_sql}
        ORDER BY {order_map[sort]}
    """
    # %s order in SQL text: company(p), service-date, appt<=date, then hide-date
    sql_params = [p, d, d]
    if hide == "Y":
        sql_params.append(d)
    rows = execute_query(sql, tuple(sql_params), timeout_s=25)
    now_year = int(d[:4])
    return render_template(
        "dbpub/offsum.html", name=name, p=p, d=d, sort=sort, hide=hide, u=u,
        rows=rows, now_year=now_year,
    )


@bp.route("/offpay.asp")
def offpay():
    """Officer pay across firms/years, optionally currency-converted - port of offpay.asp."""
    p = get_int("p", 0)
    c = get_int("c", 0)  # display currency id
    o = get_int("o", 2)  # 1 = original currency, 2 = convert to c
    sort = get_str("sort", "yrdn")
    if sort not in ("nam", "yrdn"):
        sort = "yrdn"

    currs = execute_query(
        """SELECT DISTINCT p.curr1 AS id, c.currency FROM enigma.currpair p
           JOIN enigma.currencies c ON p.curr1 = c.id
           UNION SELECT 18, 'MOP' UNION SELECT 0, 'HKD' ORDER BY currency"""
    )
    nm = execute_query(
        "SELECT (name1 || COALESCE(', ' || name2, '') || COALESCE(' ' || cname, '')) AS name "
        "FROM enigma.people WHERE personid = %s", (p,)
    )
    name = nm[0]["name"] if nm else ""

    ob = ("name, currency, p.d DESC" if sort == "nam"
          else "EXTRACT(YEAR FROM p.d) DESC, currency, p.d DESC, name")

    posshort_sub = f"""
        (SELECT d2.posshort FROM enigma.directorships dd
         JOIN enigma.positions d2 ON dd.positionid = d2.positionid
         WHERE dd.director = {p} AND dd.company = p.orgid AND d2.rank = p.prank
           AND (dd.apptdate IS NULL OR dd.apptdate <= p.d)
         ORDER BY dd.apptdate DESC LIMIT 1) AS posshort"""

    if o == 1:
        sql = f"""
            SELECT p.orgid, o.name1 AS name, {posshort_sub}, p.prank, p.d, p.currid, c.currency,
                   p.fees, p.salary, p.bonus, p.retire, p.share, p.total
            FROM enigma.pay p
            JOIN enigma.organisations o ON p.orgid = o.personid
            JOIN enigma.currencies c ON p.currid = c.id
            JOIN enigma.documents doc ON p.orgid = doc.orgid AND p.d = doc.recorddate
            WHERE doc.pay AND p.pplid = {p}
            ORDER BY {ob}
        """
    else:
        sql = f"""
            SELECT p.orgid, o.name1 AS name, {posshort_sub}, p.prank, p.d, {c} AS currid, c.currency,
                   f.f * p.fees AS fees, f.f * p.salary AS salary, f.f * p.bonus AS bonus,
                   f.f * p.retire AS retire, f.f * p.share AS share, f.f * p.total AS total
            FROM enigma.pay p
            JOIN enigma.organisations o ON p.orgid = o.personid
            JOIN enigma.currencies c ON {c} = c.id
            JOIN enigma.documents doc ON p.orgid = doc.orgid AND p.d = doc.recorddate AND doc.doctypeid = 0
            JOIN enigma.payfx f ON p.d = f.d AND p.currid = f.repcurr AND f.dispcurr = {c}
            WHERE doc.pay AND p.pplid = {p}
            ORDER BY {ob}
        """
    rows = execute_query(sql) if p > 0 else []

    # Group by (year-or-name, currency) with running subtotals.
    groups = []
    cur = None
    cols = ["fees", "salary", "bonus", "retire", "share", "total"]
    for r in rows:
        gval = r["d"].year if sort == "yrdn" else r["name"]
        key = (gval, r["currency"])
        if cur is None or cur["key"] != key:
            cur = {"key": key, "val": gval, "curr": r["currency"], "rows": [],
                   "tot": {k: 0 for k in cols}}
            groups.append(cur)
        cur["rows"].append(r)
        for k in cols:
            if r[k] is not None:
                cur["tot"][k] += int(r[k])

    return render_template(
        "dbpub/offpay.html", name=name, p=p, c=c, o=o, sort=sort,
        currs=currs, groups=groups,
    )


@bp.route("/pricesCSV.asp")
def pricescsv():
    """
    Port of dbpub/pricesCSV.asp
    Export historical prices/returns to CSV format

    Query params:
    - i: issueID (required)
    - f: frequency (d=daily, w=weekly, m=monthly, y=yearly, default=daily)
    - wd: weekday for weekly aggregation (2-6, default=6 for Friday)

    Tables used: ccass.quotes, ccass.calendar, enigma.getadjust()
    """
    issue_id = get_int("i", 0)
    freq = request.args.get("f", "d")
    wd = get_int("wd", 6)  # Friday

    if issue_id == 0:
        abort(400, "Missing required parameter: i (issueID)")

    # Validate parameters
    if freq not in ["d", "w", "m", "y"]:
        freq = "d"
    if wd < 2 or wd > 6:
        wd = 6

    # Get current adjustment factor
    with get_db() as conn:
        result = conn.execute(
            text("SELECT enigma.getadjust(:p1, CURRENT_DATE) as adj"), {"p1": issue_id}
        ).fetchone()
        current_adj = result._mapping["adj"] if result else 1.0

        # Build query based on frequency
        if freq == "d":
            # Daily query
            query = """
                SELECT
                    q.atDate,
                    c.settleDate,
                    CAST(q.susp AS INTEGER) AS susp,
                    q.closing,
                    q.bid,
                    q.ask,
                    q.low,
                    q.high,
                    q.vol,
                    q.turn,
                    CASE WHEN q.vol > 0 THEN q.turn / q.vol ELSE 0 END AS vwap,
                    q.closing * (%s / enigma.getadjust(%s, q.atDate)) AS adjClose,
                    q.bid * (%s / enigma.getadjust(%s, q.atDate)) AS adjBid,
                    q.ask * (%s / enigma.getadjust(%s, q.atDate)) AS adjAsk,
                    q.low * (%s / enigma.getadjust(%s, q.atDate)) AS adjLow,
                    q.high * (%s / enigma.getadjust(%s, q.atDate)) AS adjHigh,
                    ROUND((q.vol / (%s / enigma.getadjust(%s, q.atDate)))::numeric, 0) AS adjVol,
                    CASE WHEN q.vol > 0 THEN (q.turn * (%s / enigma.getadjust(%s, q.atDate))) / q.vol ELSE 0 END AS adjVWAP
                FROM ccass.quotes q
                JOIN ccass.calendar c ON q.atDate = c.tradeDate
                WHERE q.issueid = %s
                ORDER BY q.atDate DESC
            """
            params = (
                current_adj,
                issue_id,
                current_adj,
                issue_id,
                current_adj,
                issue_id,
                current_adj,
                issue_id,
                current_adj,
                issue_id,
                current_adj,
                issue_id,
                current_adj,
                issue_id,
                issue_id,
            )

        elif freq == "m":
            # Monthly aggregation
            query = """
                WITH monthly_agg AS (
                    SELECT
                        DATE_TRUNC('month', q.atDate)::date + INTERVAL '1 month' - INTERVAL '1 day' AS month_end,
                        MAX(q.atDate) AS atDate,
                        MIN(CASE WHEN q.low > 0 THEN q.low * (%s / enigma.getadjust(%s, q.atDate)) END) AS adjLow,
                        MAX(q.high * (%s / enigma.getadjust(%s, q.atDate))) AS adjHigh,
                        SUM(q.vol / (%s / enigma.getadjust(%s, q.atDate))) AS adjVol,
                        SUM(q.turn) AS turn,
                        SUM(CAST(q.susp AS INTEGER)) AS susp,
                        COUNT(*) AS days
                    FROM ccass.quotes q
                    WHERE q.issueid = %s
                    GROUP BY DATE_TRUNC('month', q.atDate)
                )
                SELECT
                    ma.atDate,
                    c.settleDate,
                    ma.susp,
                    ma.days,
                    q.closing,
                    q.bid,
                    q.ask,
                    ma.turn,
                    q.closing * (%s / enigma.getadjust(%s, ma.atDate)) AS adjClose,
                    q.bid * (%s / enigma.getadjust(%s, ma.atDate)) AS adjBid,
                    q.ask * (%s / enigma.getadjust(%s, ma.atDate)) AS adjAsk,
                    ma.adjLow,
                    ma.adjHigh,
                    ma.adjVol,
                    CASE WHEN ma.adjVol <> 0 THEN ma.turn / ma.adjVol ELSE 0 END AS adjVWAP
                FROM monthly_agg ma
                JOIN ccass.quotes q ON ma.atDate = q.atDate AND q.issueid = %s
                JOIN ccass.calendar c ON ma.atDate = c.tradeDate
                ORDER BY ma.atDate DESC
            """
            params = (
                current_adj,
                issue_id,
                current_adj,
                issue_id,
                current_adj,
                issue_id,
                issue_id,
                current_adj,
                issue_id,
                current_adj,
                issue_id,
                current_adj,
                issue_id,
                issue_id,
            )

        elif freq == "y":
            # Yearly aggregation
            query = """
                WITH yearly_agg AS (
                    SELECT
                        DATE_TRUNC('year', q.atDate)::date + INTERVAL '1 year' - INTERVAL '1 day' AS year_end,
                        MAX(q.atDate) AS atDate,
                        MIN(CASE WHEN q.low > 0 THEN q.low * (%s / enigma.getadjust(%s, q.atDate)) END) AS adjLow,
                        MAX(q.high * (%s / enigma.getadjust(%s, q.atDate))) AS adjHigh,
                        SUM(q.vol / (%s / enigma.getadjust(%s, q.atDate))) AS adjVol,
                        SUM(q.turn) AS turn,
                        SUM(CAST(q.susp AS INTEGER)) AS susp,
                        COUNT(*) AS days
                    FROM ccass.quotes q
                    WHERE q.issueid = %s
                    GROUP BY DATE_TRUNC('year', q.atDate)
                )
                SELECT
                    ya.atDate,
                    c.settleDate,
                    ya.susp,
                    ya.days,
                    q.closing,
                    q.bid,
                    q.ask,
                    ya.turn,
                    q.closing * (%s / enigma.getadjust(%s, ya.atDate)) AS adjClose,
                    q.bid * (%s / enigma.getadjust(%s, ya.atDate)) AS adjBid,
                    q.ask * (%s / enigma.getadjust(%s, ya.atDate)) AS adjAsk,
                    ya.adjLow,
                    ya.adjHigh,
                    ya.adjVol,
                    CASE WHEN ya.adjVol <> 0 THEN ya.turn / ya.adjVol ELSE 0 END AS adjVWAP
                FROM yearly_agg ya
                JOIN ccass.quotes q ON ya.atDate = q.atDate AND q.issueid = %s
                JOIN ccass.calendar c ON ya.atDate = c.tradeDate
                ORDER BY ya.atDate DESC
            """
            params = (
                current_adj,
                issue_id,
                current_adj,
                issue_id,
                current_adj,
                issue_id,
                issue_id,
                current_adj,
                issue_id,
                current_adj,
                issue_id,
                current_adj,
                issue_id,
                issue_id,
            )

        else:  # freq == 'w'
            # Weekly aggregation (end on specified weekday)
            offset = 7 - wd
            query = """
                WITH weekly_agg AS (
                    SELECT
                        MAX(q.atDate) AS atDate,
                        MIN(CASE WHEN q.low > 0 THEN q.low * (%s / enigma.getadjust(%s, q.atDate)) END) AS adjLow,
                        MAX(q.high * (%s / enigma.getadjust(%s, q.atDate))) AS adjHigh,
                        SUM(q.vol / (%s / enigma.getadjust(%s, q.atDate))) AS adjVol,
                        SUM(q.turn) AS turn,
                        SUM(CAST(q.susp AS INTEGER)) AS susp,
                        COUNT(*) AS days
                    FROM ccass.quotes q
                    WHERE q.issueid = %s
                    GROUP BY EXTRACT(YEAR FROM q.atDate + INTERVAL '%s days'),
                             EXTRACT(WEEK FROM q.atDate + INTERVAL '%s days')
                )
                SELECT
                    wa.atDate,
                    c.settleDate,
                    wa.susp,
                    wa.days,
                    q.closing,
                    q.bid,
                    q.ask,
                    wa.turn,
                    q.closing * (%s / enigma.getadjust(%s, wa.atDate)) AS adjClose,
                    q.bid * (%s / enigma.getadjust(%s, wa.atDate)) AS adjBid,
                    q.ask * (%s / enigma.getadjust(%s, wa.atDate)) AS adjAsk,
                    wa.adjLow,
                    wa.adjHigh,
                    wa.adjVol,
                    CASE WHEN wa.adjVol <> 0 THEN wa.turn / wa.adjVol ELSE 0 END AS adjVWAP
                FROM weekly_agg wa
                JOIN ccass.quotes q ON wa.atDate = q.atDate AND q.issueid = %s
                JOIN ccass.calendar c ON wa.atDate = c.tradeDate
                ORDER BY wa.atDate DESC
            """
            params = (
                current_adj,
                issue_id,
                current_adj,
                issue_id,
                current_adj,
                issue_id,
                issue_id,
                offset,
                offset,
                current_adj,
                issue_id,
                current_adj,
                issue_id,
                current_adj,
                issue_id,
                issue_id,
            )

        # Execute query and get results
        results = execute_query(query, params)

        # Build CSV output
        if not results:
            abort(404, f"No price data found for issueID {issue_id}")

        # Generate CSV
        output = io.StringIO()

        # Write header
        if freq == "d":
            header = [
                "atDate",
                "settleDate",
                "susp",
                "closing",
                "bid",
                "ask",
                "low",
                "high",
                "vol",
                "turn",
                "vwap",
                "adjClose",
                "adjBid",
                "adjAsk",
                "adjLow",
                "adjHigh",
                "adjVol",
                "adjVWAP",
                "totalRet",
            ]
        else:
            header = [
                "atDate",
                "settleDate",
                "susp",
                "days",
                "closing",
                "bid",
                "ask",
                "turn",
                "adjClose",
                "adjBid",
                "adjAsk",
                "adjLow",
                "adjHigh",
                "adjVol",
                "adjVWAP",
                "totalRet",
            ]

        output.write(",".join(header) + "\n")

        # Write data rows with total return calculation
        prev_adj_close = None
        for row in results:
            row_data = []
            for col in header[:-1]:  # All columns except totalRet
                val = row[col.lower()] if col.lower() in row.keys() else None
                if val is None:
                    row_data.append("")
                elif isinstance(val, (int, bool)):
                    row_data.append(str(val))
                elif isinstance(val, float):
                    row_data.append(f"{val:.5f}" if abs(val) < 1000 else f"{val:.2f}")
                else:
                    row_data.append(str(val))

            # Calculate total return
            adj_close = row["adjclose"]

            if prev_adj_close is not None and prev_adj_close != 0 and adj_close != 0:
                total_ret = adj_close / prev_adj_close - 1
                row_data.append(f"{total_ret:.5f}")
            else:
                row_data.append("")

            prev_adj_close = adj_close
            output.write(",".join(row_data) + "\n")

        # Create response
        csv_data = output.getvalue()
        response = Response(csv_data, mimetype="text/csv")
        filename = f"prices{freq}{issue_id}.csv"
        response.headers["Content-Disposition"] = f"attachment;filename={filename}"

        return response


# NULL placement is MySQL's, which the ASP ran on: a client with no return sorts as
# the smallest value, last descending and first ascending.
_ADVISERSHIP_SORTS = {
    "orgup": [("o_org", False), ("adddate", False)],
    "orgdn": [("o_org", True), ("adddate", False)],
    "addup": [("adddate", False), ("o_org", False)],
    "adddn": [("adddate", True), ("o_org", False)],
    "remup": [("remdate", False), ("o_org", False)],
    "remdn": [("remdate", True), ("o_org", False)],
    "totdn": [("totret", True, "last"), ("o_org", False)],
    "totup": [("totret", False, "first"), ("o_org", False)],
    "cagretdn": [("cagret", True, "last"), ("o_org", False)],
    "cagretup": [("cagret", False, "first"), ("o_org", False)],
    "cagreldn": [("cagrel", True, "last"), ("o_org", False)],
    "cagrelup": [("cagrel", False, "first"), ("o_org", False)],
    # advltsnap.asp has always linked here with sort=cagdn, which the ASP never
    # handled, so the click landed on Client order. advbyrole.asp's identical
    # click-through sorts cagreldn; that is what it meant.
    "cagdn": [("cagrel", True, "last"), ("o_org", False)],
}
# 8,400 (adviser, role) pairs exist and about 400 are asked for a day. Eviction takes the
# oldest written, and warming rewrites the long lists daily, so pushing one out would take
# 2,500 other lists in a day.
ADVISERSHIPS_KEPT = 3000
ADVISERSHIPS_WARM_MIN = 50  # clients, below which a cold list is quick enough


def _adviserships_rows(person_id, role_id, one_time, hide, from_date, to_date, years, include_new):
    """An adviser's clients in one role, with returns, in Client order."""
    # The window each return is measured over, as the ASP built it. A one-time
    # role (sponsor, IFA) is judged over the performance period after the
    # appointment; a continuing one (auditor, banker) over its tenure, clipped
    # to the chosen dates. The return functions supply the rest: no start means
    # 3-Jan-1994 (12-Nov-1999 for the Tracker Fund comparison), no end means
    # the last trading date.
    if one_time:
        window = "a.ID1, addDate, addDate + %s"
        window_params = [round(years * 365.25)]
    else:
        start = "GREATEST(COALESCE(addDate, CAST(%s AS date)), CAST(%s AS date))" if from_date else "addDate"
        end = "LEAST(COALESCE(remDate, CAST(%s AS date)), CAST(%s AS date))" if to_date else "remDate"
        window = f"a.ID1, {start}, {end}"
        window_params = [from_date] * 2 * bool(from_date) + [to_date] * 2 * bool(to_date)
    # Relative returns start no earlier than 12-Nov-1999, so a one-time role
    # appointed before then has none to show (the ASP blanked it).
    cagrel = f"enigma.cagrel({window}) - 1"
    if one_time:
        cagrel = f"CASE WHEN addDate >= '1999-11-12' THEN {cagrel} END"

    # Which appointments and which issues count, as the ASP decided. The two
    # stocklistings tests stay separate because a stock can delist from GEM
    # and relist on the Main Board.
    where, where_params = [], []
    delisted_after = first_traded_by = None
    if one_time:
        if from_date:
            delisted_after = from_date
            where.append("addDate >= %s")
            where_params.append(from_date)
        if to_date:
            where.append("addDate <= %s")
            where_params.append(to_date)
    else:
        if from_date:
            delisted_after = from_date
            where.append("(remDate IS NULL OR remDate > %s)")
            where_params.append(from_date)
            if not include_new:
                # nothing appointed, or first traded, after the start date
                first_traded_by = from_date
                where.append("(addDate IS NULL OR addDate <= %s)")
                where_params.append(from_date)
        if to_date and (not from_date or include_new):
            first_traded_by = to_date
            where.append("(addDate IS NULL OR addDate <= %s)")
            where_params.append(to_date)
        if hide and not from_date and not to_date:
            where.append("(remDate IS NULL OR remDate > CURRENT_DATE)")

    listed = "SELECT issueid FROM enigma.stocklistings WHERE stockExID IN (1, 20, 23)"
    issue_tests = [f"a.ID1 IN ({listed}"
                   + (" AND (delistDate IS NULL OR delistDate > %s)" if delisted_after else "")
                   + ")"]
    issue_params = [delisted_after] if delisted_after else []
    if first_traded_by:
        issue_tests.append(
            f"a.ID1 IN ({listed} AND (firstTradeDate IS NULL OR firstTradeDate <= %s))")
        issue_params.append(first_traded_by)

    rows = execute_query(
        f"""
        SELECT t.*, {ordinal("t.org", "o_org")}
        FROM (
            SELECT
                company AS orgid,
                o.name1 AS org,
                a.ID1 AS issueid,
                addDate,
                remDate,
                enigma.totret({window}) - 1 AS totret,
                enigma.cagret({window}) - 1 AS cagret,
                {cagrel} AS cagrel
            FROM enigma.adviserships adv
            JOIN enigma.organisations o ON adv.company = o.personid
            JOIN enigma.issue a ON adv.company = a.issuer
            WHERE a.typeID IN (0, 6, 7, 8, 10, 42)
              AND adv.role = %s
              AND adv.adviser = %s
              AND {" AND ".join(issue_tests + where)}
        ) t
        ORDER BY t.org, t.addDate, t.issueid
    """,
        tuple(window_params * 3 + [role_id, person_id] + issue_params + where_params),
    )
    # The return links open the chart from where the measurement starts.
    for row in rows:
        added = row["adddate"].isoformat() if row["adddate"] else ""
        row["from"] = added if one_time or not from_date or from_date < added else from_date
    return rows


def kept_adviserships(person_id, role_id, one_time, hide):
    """The default list, kept per data version, sorted per request.

    The largest take 2.5 s cold and 0.6 s warm, so the time is disk reads: rewriting
    the return functions does not help, and one compute serves every sort. An open
    tenure's return runs to today, so a kept list lasts a day at most. hide has no
    effect on a one-time role, so those share one list.
    """
    hide = hide and not one_time
    return precomputed(
        "adviserships", f"p{person_id}_r{role_id}_h{int(hide)}", ("market", "enigma", "today"),
        lambda: _adviserships_rows(person_id, role_id, one_time, hide, "", "", 1.0, False),
        module=__name__, max_entries=ADVISERSHIPS_KEPT)


def adviserships_warm_list():
    """(adviser, role, one-time) for lists long enough to be slow when cold."""
    rows = execute_query(
        """
        SELECT a.adviser, a.role, r.onetime
        FROM enigma.adviserships a
        JOIN enigma.roles r ON a.role = r.roleID
        GROUP BY a.adviser, a.role, r.onetime
        HAVING COUNT(*) >= %s
        ORDER BY a.adviser, a.role
    """,
        (ADVISERSHIPS_WARM_MIN,),
    )
    return [(r["adviser"], r["role"], r["onetime"]) for r in rows]


@bp.route("/adviserships.asp")
def adviserships():
    """
    Adviserships - Port of dbpub/adviserships.asp
    Shows organizations where this entity acts as an adviser (auditor, solicitor, sponsor, etc.)

    Query params:
    - p: personid (adviser)
    - r: roleID (specific role, defaults to most popular)
    - sort: sorting column
    - hide: hide history (Y/N)
    - f: from date (optional)
    - t: to date (optional)
    - y: years for performance period (for one-time roles)
    - c: include new appointments after start date (boolean)

    Tables: enigma.adviserships, enigma.roles, enigma.organisations, enigma.issue
    Note: Total returns calculations are complex and require stored functions
    """
    person_id = get_int("p", 0)
    role_id = get_int("r", -1)
    sort_param = request.args.get("sort", "orgup")
    hide = request.args.get("hide", "N")
    # Validated to YYYY-MM-DD so a junk date is a default, not an SQL error.
    from_date = get_date_or_default("f", "")
    to_date = get_date_or_default("t", "")
    if to_date and from_date > to_date:
        from_date, to_date = to_date, from_date
    years = get_dbl("y", 1.0)
    include_new = get_bool("c")

    if not person_id:
        return render_template("error.html", message="Missing person ID"), 400

    # Get organization name
    org_name = execute_query(
        "SELECT name1 FROM enigma.organisations WHERE personid = %s", (person_id,)
    )
    if not org_name:
        return render_template("error.html", message="Organization not found"), 404
    org_name = org_name[0]["name1"]

    # Get list of roles this entity has
    all_roles = execute_query(
        """
        SELECT DISTINCT roleID, roleLong
        FROM enigma.adviserships
        JOIN enigma.roles ON adviserships.role = roles.roleID
        WHERE adviser = %s
        ORDER BY roleLong
    """,
        (person_id,),
    )

    # If no specific role selected, default to most popular
    if role_id == -1 and all_roles:
        default_role = execute_query(
            """
            SELECT roleID, COUNT(DISTINCT company) cnt, roleLong, oneTime
            FROM enigma.adviserships a
            JOIN enigma.roles r ON a.role = r.roleID
            WHERE adviser = %s
            GROUP BY roleID, roleLong, oneTime
            ORDER BY cnt DESC
            LIMIT 1
        """,
            (person_id,),
        )
        if default_role:
            role_id = default_role[0]["roleid"]
            role_name = default_role[0]["rolelong"]
            one_time = default_role[0]["onetime"]
    else:
        role_info = execute_query(
            """
            SELECT roleID, roleLong, oneTime
            FROM enigma.roles
            WHERE roleID = %s
        """,
            (role_id,),
        )
        if role_info:
            role_name = role_info[0]["rolelong"]
            one_time = role_info[0]["onetime"]
        else:
            role_name = None
            one_time = False

    if not role_name:
        return render_template(
            "dbpub/adviserships.html",
            person_id=person_id,
            org_name=org_name,
            all_roles=all_roles,
            adviserships=[],
            role_id=role_id,
            role_name=None,
        )

    if sort_param not in _ADVISERSHIP_SORTS:
        sort_param = "orgup"  # as the ASP did, so the Client grouping applies
    args = (person_id, role_id, one_time, hide == "Y", from_date, to_date, years, include_new)
    # Without dates the list is one per (adviser, role, hide) each day. A period is
    # any two dates a visitor picks, so those stay live.
    # Only a role this adviser has: anyone can ask for any p and r, and those must not
    # write files.
    keep = (not from_date and not to_date and (not one_time or years == 1.0)
            and any(row["roleid"] == role_id for row in all_roles))
    rows = kept_adviserships(person_id, role_id, one_time, hide == "Y") if keep else _adviserships_rows(*args)
    # Sorted per request from one compute; text sorts on database ordinals.
    adviserships = sort_rows(rows, _ADVISERSHIP_SORTS[sort_param])

    cagrets = [row["cagret"] for row in adviserships if row["cagret"] is not None]
    cagrels = [row["cagrel"] for row in adviserships if row["cagrel"] is not None]
    averages = {
        "cagret": sum(cagrets) / len(cagrets) if cagrets else None,
        "cagrel": sum(cagrels) / len(cagrels) if cagrels else None,
    }

    return render_template(
        "dbpub/adviserships.html",
        person_id=person_id,
        org_name=org_name,
        all_roles=all_roles,
        adviserships=adviserships,
        averages=averages,
        role_id=role_id,
        role_name=role_name,
        one_time=one_time,
        sort=sort_param,
        hide=hide,
        from_date=from_date,
        to_date=to_date,
        years=years,
        include_new=include_new,
    )


@bp.route("/ESSraw.asp")
def essraw():
    """
    Employment Support Subsidy raw data - Port of dbpub/ESSraw.asp
    Shows raw ESS filings from HK government COVID scheme for an organization

    Query params:
    - p: personid
    - sort: sorting column

    Tables: enigma.ess
    """
    person_id = get_int("p", 0)
    sort_param = request.args.get("sort", "phaup")

    org_name = ""
    filings = []
    phase_totals = []
    grand_total = None

    if person_id:
        # Get organization name
        org_result = execute_query(
            "SELECT name1 FROM enigma.organisations WHERE personid = %s", (person_id,)
        )
        if not org_result:
            return render_template("error.html", message="Organization not found"), 404
        org_name = org_result[0]["name1"]

        # Determine sort order
        sort_map = {
            "amtup": "amt, eName, phase",
            "amtdn": "amt DESC, eName, phase",
            "hdsup": "heads, eName, phase",
            "hdsdn": "heads DESC, eName",
            "namup": "eName",
            "namdn": "eName DESC",
            "avgup": "amt/NULLIF(heads,0), eName",
            "avgdn": "amt/NULLIF(heads,0) DESC, eName",
            "phaup": "phase, eName",
            "phadn": "phase, amt DESC",
        }
        order_by = sort_map.get(sort_param, "phase, eName")

        # Query ESS filings
        filings = execute_query(
            f"""
            SELECT
                eName,
                cName,
                phase,
                amt,
                heads,
                CASE WHEN heads = 0 THEN NULL ELSE amt::numeric / heads END AS avg
            FROM enigma.ess
            WHERE orgid = %s
            ORDER BY {order_by}
        """,
            (person_id,),
        )

        # Query totals by phase
        if filings:
            phase_totals = execute_query(
                """
                SELECT
                    phase,
                    SUM(amt) AS amt,
                    SUM(heads) AS hds,
                    CASE WHEN SUM(heads) = 0 THEN NULL
                         ELSE SUM(amt)::numeric / SUM(heads)
                    END AS avg
                FROM enigma.ess
                WHERE orgid = %s
                GROUP BY phase
                ORDER BY phase
            """,
                (person_id,),
            )

        # Calculate grand totals if multiple phases
        if len(phase_totals) > 1:
            total_amt = sum(p["amt"] for p in phase_totals)
            total_hds = sum(p["hds"] for p in phase_totals)
            grand_total = {
                "amt": total_amt,
                "hds": total_hds
                / 2,  # Divide by 2 as per ASP logic (same person counted twice)
                "avg": total_amt / total_hds if total_hds > 0 else None,
            }

    return render_template(
        "dbpub/essraw.html",
        person_id=person_id,
        org_name=org_name,
        filings=filings,
        phase_totals=phase_totals,
        grand_total=grand_total,
        sort=sort_param,
    )


@bp.route("/complain.asp")
def complain():
    """
    Complaint information for HK-listed issuers
    Shows SEHK Listing Division team contact details for filing complaints

    Query params:
    - p: personid of organization

    Tables: enigma.lirorgteam, enigma.lirteams, enigma.lirteamstaff, enigma.lirstaff, enigma.lirroles
    """
    person_id = get_int("p", 0)

    org_name = "No organisation was specified"
    stock_code = "00000"
    is_hkex = False
    current_team = None
    former_teams = []

    if person_id:
        # Get organization name
        org_result = execute_query(
            "SELECT name1 FROM enigma.organisations WHERE personid = %s",
            (person_id,)
        )

        if not org_result:
            return render_template("error.html", message="Organization not found"), 404

        org_name = org_result[0]["name1"]

        # Get stock code (last 5 digits of ordCodeLast)
        stock_code_result = execute_query(
            """
            SELECT LPAD(CAST(
                (SELECT sl.stockCode
                 FROM enigma.issue i
                 JOIN enigma.stocklistings sl ON i.id1 = sl.issueid
                 WHERE i.issuer = %s
                   AND sl.stockexid IN (1, 20)
                   AND (sl.delistdate IS NULL OR sl.delistdate > CURRENT_DATE)
                 ORDER BY sl.firsttradedate DESC
                 LIMIT 1) AS VARCHAR), 5, '0') AS stock_code
            """,
            (person_id,)
        )
        stock_code = stock_code_result[0]["stock_code"] if stock_code_result and stock_code_result[0]["stock_code"] else "00000"

        # Check if HKEX (special case)
        is_hkex = (person_id == 9643)

        # Get current SEHK listing team
        if not is_hkex:
            current_team_result = execute_query(
                """
                SELECT o.teamID, t.teamno
                FROM enigma.lirorgteam o
                JOIN enigma.lirteams t ON o.teamID = t.id
                WHERE NOT o.dead AND o.orgid = %s
                """,
                (person_id,)
            )

            if current_team_result:
                team_id = current_team_result[0]["teamid"]
                team_no = current_team_result[0]["teamno"]

                # Get team staff
                staff_result = execute_query(
                    """
                    SELECT
                        CONCAT(s.n1, ' ', COALESCE(s.n2, ''), ' ', COALESCE(s.cn, '')) AS name,
                        r.title,
                        s.tel
                    FROM enigma.lirteamstaff ls
                    JOIN enigma.lirstaff s ON ls.staffid = s.id
                    JOIN enigma.lirroles r ON ls.posID = r.id
                    WHERE NOT ls.dead AND ls.teamID = %s
                    ORDER BY ls.posID DESC
                    """,
                    (team_id,)
                )

                # Format phone numbers
                for staff in staff_result:
                    if staff["tel"]:
                        tel = str(staff["tel"])
                        if len(tel) == 8:
                            staff["tel_formatted"] = f"{tel[:4]}-{tel[4:]}"
                        else:
                            staff["tel_formatted"] = tel

                current_team = {
                    "team_id": team_id,
                    "team_no": team_no,
                    "staff": staff_result
                }

        # Get former SEHK listing teams
        former_teams = execute_query(
            """
            SELECT o.teamID, t.teamno,
                   CASE WHEN o.firstseen = '2023-12-30' THEN NULL ELSE o.firstseen END AS firstseen,
                   o.lastseen
            FROM enigma.lirorgteam o
            JOIN enigma.lirteams t ON o.teamID = t.id
            WHERE o.dead AND o.orgid = %s
            ORDER BY o.lastseen DESC
            """,
            (person_id,)
        )

    return render_template(
        "dbpub/complain.html",
        person_id=person_id,
        org_name=org_name,
        stock_code=stock_code,
        is_hkex=is_hkex,
        current_team=current_team,
        former_teams=former_teams
    )


@bp.route("/hpu.asp")
def hpu():
    """
    Parallel trading quotes - Port of dbpub/hpup.asp
    Shows daily prices from parallel trading counter (archaic HKEX practice during splits)

    Query params:
    - i: issueID
    - sort: sorting column (datedn, dateup, turndn, turnup)

    Tables: ccass.pquotes
    """
    issue_id = get_int("i", 0)
    sort_param = request.args.get("sort", "datedn")

    stock_name = ""
    person_id = 0
    quotes = []

    if not issue_id:
        return render_template(
            "dbpub/hpu.html",
            issue_id=0,
            person_id=0,
            stock_name="",
            quotes=[],
            sort=sort_param,
            not_found=True,
        )

    # Get stock info
    stock_info = execute_query(
        """
        SELECT
            o.name1,
            o.personid
        FROM enigma.issue i
        JOIN enigma.organisations o ON i.issuer = o.personid
        WHERE i.ID1 = %s
    """,
        (issue_id,),
    )

    if not stock_info:
        return render_template(
            "dbpub/hpu.html",
            issue_id=issue_id,
            person_id=0,
            stock_name="",
            quotes=[],
            sort=sort_param,
            not_found=True,
        )

    stock_name = stock_info[0]["name1"]
    person_id = stock_info[0]["personid"]

    # Determine sort order
    sort_map = {
        "turndn": "turn DESC, atDate",
        "turnup": "turn, atDate",
        "dateup": "atDate",
        "datedn": "atDate DESC",
    }
    order_by = sort_map.get(sort_param, "atDate DESC")

    # Query parallel trading quotes
    quotes = execute_query(
        f"""
        SELECT
            atDate,
            susp,
            closing,
            bid,
            ask,
            high,
            low,
            vol,
            turn,
            CASE WHEN vol = 0 THEN 0 ELSE turn::numeric / vol END AS vwap
        FROM ccass.pquotes
        WHERE issueid = %s
        ORDER BY {order_by}
    """,
        (issue_id,),
    )

    return render_template(
        "dbpub/hpu.html",
        issue_id=issue_id,
        person_id=person_id,
        stock_name=stock_name,
        quotes=quotes,
        sort=sort_param,
    )


@bp.route("/webbchips.asp")
def webbchips():
    """Webb-chips: current disclosed holdings of David Webb"""
    sort_param = get_str("sort", "mvdn")
    order_by_map = {
        "datedn": "w.atdate DESC, o.name1",
        "dateup": "w.atdate, o.name1",
        "namedn": "o.name1 DESC",
        "nameup": "o.name1",
        "codeup": "sc",
        "codedn": "sc DESC",
        "stkup": "w.stake, o.name1",
        "stkdn": "w.stake DESC, o.name1 DESC",
        "qddn": "qdate DESC, value DESC",
        "qdup": "qdate, value DESC",
        "mvup": "value, o.name1",
        "mvdn": "value DESC, o.name1",
    }
    order_by = order_by_map.get(sort_param, order_by_map["mvdn"])

    sql = f"""
        SELECT
            enigma.lastcode(i.id1) AS sc,
            i.id1 AS issueid,
            i.issuer,
            enigma.outstanding(i.id1, CURRENT_DATE) AS os,
            o.name1 AS name,
            w.shares,
            w.atdate,
            w.stake,
            ROUND(enigma.lastquote(i.id1, CURRENT_DATE)::numeric, 3) AS price,
            ROUND(enigma.lastquote(i.id1, CURRENT_DATE)::numeric * w.shares / 1000000, 1) AS value,
            enigma.lastquotedate(i.id1, CURRENT_DATE) AS qdate,
            w.filing
        FROM enigma.webbhold w
        JOIN enigma.issue i ON w.issueid = i.id1
        JOIN enigma.organisations o ON i.issuer = o.personid
        ORDER BY {order_by}
    """

    try:
        results = execute_query(sql)
    except Exception as ex:
        current_app.logger.error(f"Error in webbchips.asp: {ex}", exc_info=True)
        results = []

    cum_val = sum(float(r["value"] or 0) for r in results)

    return render_template(
        "dbpub/webbchips.html",
        holdings=results,
        sort=sort_param,
        cum_val=cum_val,
    )
