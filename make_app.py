#!/usr/bin/env python3
"""Turn a query into a working app.   python make_app.py query.sql my-app

    --kind results|report|planner   choose the app instead of letting the query decide
    --item campaign         for results, the column with one card per value: a campaign, tour, sailing or hotel
    --result bookings       for a planner, the column that says what spend brings in
    --columns a,b,c         output columns, for SELECT * (or --sample with a CSV of a few rows: only its headings are read)
    --dialect snowflake     any sqlglot dialect. The wrapper it writes is Snowflake SQL

The query itself is never rewritten. It is wrapped, so its logic stays exactly as it was, and the wrapper picks the columns
the app needs, leaves out personal data and groups by month. Anything it can't settle is marked TO DO in the app.
"""
import argparse
import csv
import re
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from analyse_sql import DATE, ID, MEASURE, PERSONAL, RATIO, describe, exp, sqlglot, suggest  # noqa: E402

MONEY = re.compile(r"revenue|spend|cost|value|price|sales|gbp|amount|budget|margin|profit|income|fee", re.I)
COUNTS = re.compile(r"count|num|qty|volume|bookings|orders|units", re.I)
LOW_GOOD = re.compile(r"cancel|complain|bounce|unsub|lost|error|churn|refund|delay|cpa|cost_per", re.I)
NEUTRAL = re.compile(r"spend|cost|budget|sends|sent|capacity", re.I)
PEOPLE = re.compile(r"customer|household|visitor|user|person|people|contact|member|email", re.I)
ITEM = re.compile(r"campaign|cell|creative|tour|itinerary|cruise_?name|sailing|voyage|hotel|holiday|package|page|keyword|agent_?name|^name$|title", re.I)
KIND = re.compile(r"product|division|brand|type|category|channel|region", re.I)
FIRST = ["booking", "order", "sale", "revenue", "passenger", "pax", "quote", "lead", "enquir", "click", "visit", "call"]
SHORT = {"ftb": "FTB", "cpa": "CPA", "ctr": "Click rate", "roi": "ROI", "roas": "ROAS", "aov": "Average order value", "pax": "Passengers", "yoy": "YoY", "id": "ID", "uk": "UK", "ppc": "PPC", "tv": "TV", "gbp": ""}


def stop(message):
    sys.exit(f"Not built. {message}")


def words(name):
    text = " ".join(filter(None, (SHORT.get(w, w) for w in name.lower().split("_"))))
    return text[:1].upper() + text[1:] if text else name


def safe(name):
    out = re.sub(r"\W+", "_", name.strip().lower()).strip("_") or "column"
    return f"c_{out}" if out[0].isdigit() else out


# ---------- Reading the file ----------
def statements(sql, dialect):
    """Each statement's own text, untouched."""
    out, start = [], 0
    for t in sqlglot.tokenize(sql, read=dialect):
        if t.token_type.name == "SEMICOLON":
            out.append(sql[start:t.start])
            start = t.end + 1
    out.append(sql[start:])
    return [s.strip() for s in out if re.sub(r"--[^\n]*|/\*.*?\*/", "", s, flags=re.S).strip()]


def one_query(sql, dialect):
    """Boils a script down to one SELECT: temp tables become CTEs, SET values become binds. Returns text, params, notes."""
    temp, sets, notes, final = [], {}, [], None
    for part in statements(sql, dialect):
        found = re.match(r"(?:--[^\n]*\n|\s)*SET\s+(\w+)\s*=\s*(.+)$", part, re.I | re.S)
        if found:
            sets[found[1].lower()] = found[2].strip()
            continue
        if re.match(r"(?:--[^\n]*\n|\s)*(USE|ALTER\s+SESSION|SHOW|DESC\w*|GRANT|COMMIT|BEGIN)\b", part, re.I):
            continue
        tree = sqlglot.parse_one(part, dialect=dialect)
        if isinstance(tree, exp.Create) and isinstance(tree.expression, exp.Query):
            name = tree.this.this if isinstance(tree.this, exp.Schema) else tree.this
            body = re.search(r"\bAS\s*(\(?\s*(?:WITH|SELECT)\b.*)$", part, re.I | re.S)[1].strip()
            table = name.sql(dialect=dialect)
            temp.append((table, body))
            final = final if final and final[0] == "query" else ("table", table)
        elif isinstance(tree, exp.Query):
            if final and final[0] == "query":
                notes.append("The file has more than one SELECT. The app uses the last one: make an app for each of the others, or join them.")
            final = ("query", part)
        else:
            inner = tree.find(exp.Query)
            notes.append(f"The {tree.key.upper()} statement was left out, because an app should only read.")
            if inner is not None and final is None and isinstance(tree, exp.Insert):
                final = ("query", inner.sql(dialect=dialect, pretty=True))
    if final is None:
        stop("The file has no SELECT, so there is nothing to show. Give it the query that reads the results.")
    if final[0] == "table":   # the script only builds tables: show the last one
        body = dict(temp)[final[1]]
        temp = [t for t in temp if t[0] != final[1]]
    else:
        body = final[1]
    needed, look = [], body
    for table, text in reversed(temp):
        if re.search(rf"(?<![\w.]){re.escape(table)}(?![\w.])", look, re.I):
            needed.insert(0, (table, text))
            look += text
    if needed:
        ctes = ",\n".join(f"{safe(t.split('.')[-1])} AS (\n{b}\n)" for t, b in needed)
        for t, _ in needed:
            ctes, body = (re.sub(rf"(?<![\w.]){re.escape(t)}(?![\w.])(?!\s+AS\s+\()", safe(t.split(".")[-1]), x, flags=re.I) for x in (ctes, body))
        own = re.match(r"((?:--[^\n]*\n|/\*.*?\*/|\s)*)WITH\s+(RECURSIVE\s+)?", body, re.I | re.S)
        body = f"{own[1]}WITH {own[2] or ''}{ctes},\n{body[own.end():]}" if own else f"WITH {ctes}\n{body}"
        notes.append(f"Temp tables became part of the query: {', '.join(t for t, _ in needed)}.")
    params = {}

    def swap(m):
        name = m[1].lower()
        if name not in sets:
            params[name] = "TO DO: give this a value"
            return f":{name}"
        text = sets[name]
        quoted = re.fullmatch(r"'((?:[^']|'')*)'(?:::\w+)?", text)
        if quoted:
            params[name] = quoted[1].replace("''", "'")
            return f":{name}"
        if re.fullmatch(r"-?\d+(\.\d+)?", text):
            params[name] = float(text) if "." in text else int(text)
            return f":{name}"
        return f"({text})"
    pieces = re.split(r"('(?:[^']|'')*'|--[^\n]*|/\*.*?\*/)", body, flags=re.S)
    body = "".join(p if i % 2 else re.sub(r"(?<![\w$])\$([A-Za-z_]\w*)", swap, p) for i, p in enumerate(pieces))
    return body, params, notes


# ---------- Working out the columns ----------
def bare(node):
    """Drop wrapping that doesn't change what is being divided: NULLIF, COALESCE, casts, rounding, brackets, x 100."""
    while True:
        if isinstance(node, (exp.Paren, exp.Cast, exp.TryCast, exp.Round, exp.Coalesce, exp.Nullif)):
            node = node.this
        elif isinstance(node, exp.Mul) and any(isinstance(x, exp.Literal) for x in (node.this, node.expression)):
            node = node.expression if isinstance(node.this, exp.Literal) else node.this
        else:
            return node


def sort_columns(tree, columns, dialect, given):
    """Gives each output column a job: date, filter, measure, rate, or left out with the reason."""
    first = tree
    while isinstance(first, (exp.SetOperation, exp.Subquery)):
        first = first.this
    defined = {}
    if not given:
        for e in first.expressions:
            defined[e.alias_or_name.lower()] = e.unalias()
    by_sql = {bare(n).sql(dialect=dialect).lower(): c for c, n in defined.items()}
    jobs, used = [], {}
    for c in columns:
        name, node, how = c["name"], defined.get(c["name"]), c["totals"]
        out = safe(name)
        used[out] = used.get(out, 0) + 1
        if used[out] > 1:
            stop(f"Two output columns are called {name}. Give each its own name in the query.")
        out = "period_name" if out == "period" else out
        written = next((e.output_name for e in ([] if given else first.expressions) if e.alias_or_name.lower() == name), name)
        plain = re.fullmatch(r"[A-Za-z_]\w*", written) and not (node is not None and any(e.args.get("alias") is not None and e.args["alias"].args.get("quoted") for e in first.expressions if e.alias_or_name.lower() == name))
        ref = f"q.{written}" if plain else f'q."{written}"'
        job = dict(name=name, out=out, ref=ref, how=how)
        if PERSONAL.search(name) and not re.search(r"count|_sent|sends|opens|clicks|rate", name):
            job.update(job="skip", why="personal data")
        elif c["role"] == "id" or (ID.search(name) and c["role"] == "dimension"):
            job.update(job="skip", why="an ID, which is no use as a filter")
        elif c["role"] == "date":
            part = node is not None and (isinstance(node, (exp.Month, exp.Year, exp.Week, exp.Quarter, exp.Day, exp.DayOfWeek, exp.Extract)) or bool(re.match(r"(MONTHNAME|DAYNAME|DATE_PART|YEAROFWEEK|WEEKISO|DAYOFWEEK)", node.sql(dialect=dialect), re.I)))
            text = node is not None and node.find(exp.ToChar, exp.TimeToStr) is not None
            if part or re.fullmatch(r"(fiscal_?|financial_?|calendar_?|fy_?)?(year|month_?(name|no|num|number)|week_?(no|num|number)|quarter|day_?(of_?week|name))", name):
                job.update(job="filter")
            elif text:
                shape = re.search(r"'([^']+)'", node.sql(dialect=dialect))
                fmt = shape[1].upper() if shape else ""
                job.update(job="date", ref=f"TO_DATE({ref} || '-01', 'YYYY-MM-DD')" if fmt == "YYYY-MM" else f"TO_DATE({ref}, '{fmt}')" if "DD" in fmt else f"TRY_TO_DATE({ref})", check=fmt != "YYYY-MM" and "DD" not in fmt)
            else:
                job.update(job="date")
        elif c["role"] == "measure":
            top = bare(node) if node is not None else None
            if isinstance(top, (exp.Div, exp.SafeDivide)):
                parts = []
                for side in (top.this, top.expression):
                    side = bare(side)
                    alias = side.name.lower() if isinstance(side, exp.Column) and side.name.lower() in defined else None
                    parts.append(alias or by_sql.get(side.sql(dialect=dialect).lower()) or side.sql(dialect=dialect))
                job.update(job="rate", parts=parts)
            elif how.startswith("distinct"):
                job.update(job="skip", why="it counts different people, and the same person can be in several rows") if PEOPLE.search(name + " " + (node.sql(dialect=dialect) if node is not None else "")) else job.update(job="measure", once=True)
            elif how.startswith(("average", "ratio", "window", "min/max", "name looks like a ratio")):
                job.update(job="skip", why="a running total or rank breaks when someone filters" if how.startswith("window") else "a highest or lowest value can't be added up" if how.startswith("min/max")
                           else "an average or rate can't be added up when someone filters. Return the total and the count instead")
            else:
                job.update(job="measure")
        else:
            job.update(job="filter")
        jobs.append(job)
    kept = {j["name"] for j in jobs if j["job"] == "measure"}
    for j in jobs:   # a rate needs both of its parts in the output
        if j["job"] == "rate" and not all(p in kept for p in j["parts"]):
            missing = [p for p in j["parts"] if p not in kept]
            j.update(job="skip", why=f"a rate can't be added up. To show it, return {' and '.join(missing)} as {'a column' if len(missing) == 1 else 'columns'} too")
    return jobs


# ---------- Writing the app ----------
def pretty(value):
    return repr(value).replace("'", '"') if isinstance(value, str) and '"' not in value else repr(value)


def replace_setting(text, name, value):
    return re.sub(rf"(?m)^{name} = .*$", lambda _: f"{name} = {value}", text, count=1)


def wrap(select, query, group):
    return "SELECT " + ",\n       ".join(select) + f"\nFROM (\n{query}\n) q" + (f"\nGROUP BY {', '.join(str(i + 1) for i in range(group))}" if group else "") + "\n"


def pick_item(jobs, wanted):
    """The column with one card per value, and the one for the tabs along the top."""
    filters = [j for j in jobs if j["job"] == "filter"]
    if wanted:
        item = next((j for j in filters if j["name"] == wanted.lower()), None)
        if item is None:
            stop(f"There is no text column called {wanted} to make cards from. The query has {', '.join(j['name'] for j in filters) or 'none'}.")
    else:
        item = next((j for j in filters if ITEM.search(j["name"]) and not re.search(r"type|category|group|status", j["name"])), None)
        if item is None:
            stop("Results pages need a column with one card per value, such as a campaign or tour. Name it with --item, or use --kind report.")
    return item, next((j for j in filters if j is not item and KIND.search(j["name"])), None)


def report(app, name, query, params, jobs, tables, notes, item=None, tabs=None):
    if item is not None:   # the card and tab columns always make the cut
        jobs = [j for j in (item, tabs) if j is not None] + [j for j in jobs if j is not item and j is not tabs]
    dates, filters = [j for j in jobs if j["job"] == "date"], [j for j in jobs if j["job"] == "filter"]
    measures, rates = [j for j in jobs if j["job"] == "measure"], [j for j in jobs if j["job"] == "rate"]
    skipped = [f"{j['name']}: {j['why']}" for j in jobs if j["job"] == "skip"]
    skipped += [f"{j['name']}: the app has one date, and uses {dates[0]['name']}" for j in dates[1:]] + [f"{j['name']}: {'five' if tabs is not None else 'four'} is the most the page holds" for j in filters[4 + (tabs is not None):]]
    dates, filters = dates[:1], filters[:4 + (tabs is not None)]
    select, group = [], 0
    if dates:
        select.append(f"DATE_TRUNC('month', {dates[0]['ref']})::DATE AS month")
        if dates[0].get("check"):
            notes.append(f"{dates[0]['name']} is text. Check it turns into a date properly.")
    taken = {"month"} if dates else set()
    for j in filters:
        j["out"] = f"{j['out']}_name" if j["out"] in taken else j["out"]
        select.append(f"{j['ref']}::VARCHAR AS {j['out']}")
    if not filters:
        filters = [dict(name="all_rows", out="all_rows", label="Shown")]
        select.append("'Everything' AS all_rows")
        notes.append("The query has nothing to filter by, so the app has a single 'Everything' option. Add a column such as product or channel to make it useful.")
    group = len(select)
    order = sorted(measures, key=lambda j: next((i for i, w in enumerate(FIRST) if w in j["name"]), 50))
    dropped = order[5:]
    order = order[:5]
    needed = {p for r in rates for p in r["parts"]}
    select += [f"SUM({j['ref']}) AS {j['out']}" for j in measures if j in order or j["name"] in needed]
    if not measures:
        select.append("COUNT(*) AS row_count")
        order = [dict(name="row_count", out="row_count", label="Rows")]
        notes.append("The query has nothing to add up, so the app counts rows.")
    skipped += [f"{j['name']}: five measures is the most the page holds" for j in dropped if j["name"] not in needed]

    def show(j):
        return "money" if MONEY.search(j["name"]) and not COUNTS.search(j["name"]) else "count"
    lines, titles, outs = [], [], {j["name"]: j for j in measures}
    for j in order[:5 - min(len(rates), 2)] if rates else order:
        good = None if NEUTRAL.search(j["name"]) else "down" if LOW_GOOD.search(j["name"]) else "up"
        titles.append(j.get("label") or words(j["out"]))
        lines.append(f'dict(name={pretty(j.get("label") or words(j["out"]))}, add="{j["out"]}", show="{show(j)}", good={pretty(good) if good else None}),')
    for r in rates[:5 - len(lines)]:
        top, bottom = (outs[p] for p in r["parts"])
        kind = "money" if show(top) == "money" else "percent"
        low = LOW_GOOD.search(r["name"]) or (NEUTRAL.search(top["name"]) and show(top) == "money")
        titles.append(words(r["out"]))
        lines.append(f'dict(name={pretty(words(r["out"]))}, add="{top["out"]}", over="{bottom["out"]}", show="{kind}", good="{"down" if low else "up"}"),')
    once = [words(j["out"]) for j in measures if j.get("once")]
    if once:
        notes.append(f"{', '.join(once)} count different things in each row. They only add up if each thing sits in one row.")

    header = ["-- Made from the original query, which is unchanged inside the brackets."] + [f"-- Left out {s}." for s in skipped]
    (app / "queries" / "rows.sql").write_text("\n".join(header) + "\n" + wrap(select, query, group), encoding="utf-8")
    s = (app / "settings.py").read_text(encoding="utf-8")
    s = replace_setting(replace_setting(replace_setting(replace_setting(s, "APP", pretty(name)), "EYEBROW", '"Travel analytics"'), "QUESTION", pretty(f"What is happening with {(order[0].get('label') or words(order[0]['out'])).lower()}?")), "DATE", '"month"' if dates else "None")
    labels = [j.get("label") or words(j["out"]) for j in filters]
    s = replace_setting(s, "SCOPE", pretty(f"{', '.join(titles)} by {', '.join(x.lower() for x in labels)}." if filters[0]["name"] != "all_rows" else "Every row the query returns."))
    s = re.sub(r"FILTERS = \{.*?\n\}", lambda _: "FILTERS = {   # columns people can filter and break down by, most useful first\n" + "".join(f'    "{j["out"]}": {pretty(x)},\n' for j, x in zip(filters, labels)) + "}", s, count=1, flags=re.S)
    s = re.sub(r"MEASURES = \[.*?\n\]", lambda _: "MEASURES = [\n" + "".join(f"    {x}\n" for x in lines) + "]", s, count=1, flags=re.S)
    s = replace_setting(s, "SOURCE", pretty(", ".join(tables) or "TO DO: say which tables the figures come from."))
    s = replace_setting(s, "DEFINITIONS", '["TO DO: say what each figure counts, and what is left out."]')
    s = replace_setting(s, "PARAMS", repr(params) + "   # values for the :name binds in queries/rows.sql")
    if item is not None:
        one = re.sub(r" (name|title)$", "", words(item["out"]))
        many = (one[:-1] + "ies" if re.search(r"[^aeiou]y$", one) else one if one.endswith("s") else one + "s").lower()
        s = replace_setting(s, "ITEM", pretty(item["out"]))
        s = replace_setting(s, "ITEMS", pretty(many))
        s = replace_setting(s, "KIND", pretty(tabs["out"]) if tabs else "None")
        s = replace_setting(s, "QUESTION", pretty(f"Find your best {many}"))
        s = replace_setting(s, "SCOPE", pretty(f"Search every {one.lower()}, see how it did and open one for the detail."))
        s = s.replace(f'"{item["out"]}": {pretty(labels[0])}', f'"{item["out"]}": {pretty(one)}', 1)
    (app / "settings.py").write_text(s, encoding="utf-8")

    parts = [(j["out"], "money" if show(j) == "money" else "count") for j in ([m for m in measures if m in order or m["name"] in needed] or order)]
    pairs = [[outs[p]["out"] for p in r["parts"]] for r in rates]
    (app / "demo_data.py").write_text(DEMO.format(filters={j["out"]: [f"{words(j['out'])} {n}" for n in range(1, 25)] if j is item else options(j["out"])[:4 if item is None else 3] for j in filters}, own=[item["out"], tabs["out"]] if tabs else [], parts=parts, pairs=pairs, date=bool(dates)), encoding="utf-8")
    return skipped


def options(name):
    for pattern, values in [("channel|media|source", ["Web", "Phone", "Agent", "Email"]), ("product|brand|division", ["Ocean cruise", "River cruise", "Escorted tours", "Hotel stays"]),
                            ("segment|customer_type|buyer|booker", ["FTB", "STB", "RPT"]), ("region|country|market", ["North", "South", "East", "West"]), ("year", ["2024", "2025", "2026"]), ("all_rows", ["Everything"]),
                            ("status", ["Confirmed", "Cancelled"]), ("gender|sex", ["F", "M"]), ("^is_|flag|_yn$", ["Y", "N"])]:
        if re.search(pattern, name):
            return values
    return [f"{words(name)} {x}" for x in "ABCD"]


DEMO = '''"""Invented figures with the same columns as queries/rows.sql. Never put real figures here."""
from itertools import product

import numpy as np
import pandas as pd

FILTERS = {filters}
PARTS = {parts}
PAIRS = {pairs}   # rates: the first is kept smaller than the second, unless it is money
HAS_DATE = {date}
OWN = {own}   # each value of the first belongs to one value of the second, as a campaign belongs to a product


def rows(**params):
    rng, out = np.random.default_rng(5), []
    months = pd.date_range("2024-02-01", periods=34, freq="MS") if HAS_DATE else [None]
    money, below = dict(PARTS), dict((a, b) for a, b in PAIRS)
    groups = list(product(*FILTERS.values()))
    if OWN:
        keys = list(FILTERS)
        a, b = (keys.index(k) for k in OWN)
        groups = [g for g in groups if FILTERS[OWN[0]].index(g[a]) % len(FILTERS[OWN[1]]) == FILTERS[OWN[1]].index(g[b])]
    size = rng.lognormal(0, .5, len(groups))
    for m in months:
        season = 1 + .25 * np.cos(2 * np.pi * (m.month - 1.5) / 12) if m is not None else 1
        for g, s in zip(groups, size):
            row = {{c: float(rng.poisson(400 * s * season)) for c, _ in PARTS}}
            for c, kind in PARTS:
                if kind == "money":
                    row[c] = round(row[c] * 250, 2)
                elif c in below and money.get(below[c]) == "count":
                    row[c] = round(row[c] * .15)
            out.append(({{"month": m}} if HAS_DATE else {{}}) | dict(zip(FILTERS, g)) | row)
    return pd.DataFrame(out)
'''


def planner(app, name, query, params, jobs, tables, notes, wanted):
    date = next((j for j in jobs if j["job"] == "date"), None)
    filters, measures = [j for j in jobs if j["job"] == "filter"], [j for j in jobs if j["job"] == "measure"]
    channel = next((j for p in ("channel", "activity|tactic", "media|source|campaign") for j in filters if re.search(p, j["name"])), None)
    spend = next((j for j in measures if re.search(r"spend|cost|budget|invest", j["name"])), None)
    results = sorted((j for j in measures if j is not spend and any(w in j["name"] for w in FIRST + ["result", "conversion"])), key=lambda j: next((i for i, w in enumerate(FIRST) if w in j["name"]), 50))
    result = next((j for j in measures if j["name"] == wanted.lower()), None) if wanted else (results or [None])[0]
    for what, got in [("date", date), ("channel", channel), ("spend", spend), (wanted or "result (such as bookings)", result)]:
        if got is None:
            stop(f"A planner needs a {what} column, and the query doesn't have one the app can add up. Use --kind report, or add it to the query.")
    group = next((j for p in ("product|brand|division", "region|market|country") for j in filters if j is not channel and re.search(p, j["name"])), None)
    label = words(group["out"]) if group else "Product"
    head = ["-- Made from the original query, which is unchanged inside the brackets.", f"-- Columns used: {date['name']}, {group['name'] + ', ' if group else ''}{channel['name']}, {spend['name']} and {result['name']}."]
    select = [f"DATE_TRUNC('month', {date['ref']})::DATE AS month", f"{group['ref']}::VARCHAR AS product" if group else "'All products' AS product", f"{channel['ref']}::VARCHAR AS channel", f"SUM({spend['ref']}) AS spend", f"SUM({result['ref']}) AS result"]
    (app / "queries" / "history.sql").write_text("\n".join(head) + "\n" + wrap(select, query, 3), encoding="utf-8")
    money = bool(MONEY.search(result["name"]) and not COUNTS.search(result["name"]))
    word = words(result["out"]).lower()
    many = word if money or word.endswith("s") else word + "s"
    s = (app / "settings.py").read_text(encoding="utf-8")
    for k, x in [("APP", pretty(name)), ("RESULT", pretty(many)), ("ONE", pretty("£1 of " + many if money else many[:-1])), ("MONEY", str(money)), ("GROUP, GROUPS", f"{pretty(label)}, {pretty(label if label.endswith('s') else label + 's')}"),
                 ("SCOPE", pretty(f"Splits media spend to bring in the most {many}, based on how each channel has performed.")), ("SOURCE", pretty(", ".join(tables) or "TO DO: say which tables the figures come from.")),
                 ("CREDIT", '"TO DO: say how results are credited to channels."'), ("PARAMS", repr(params))]:
        s = replace_setting(s, k, x)
    (app / "settings.py").write_text(s, encoding="utf-8")
    if money:
        d = (app / "demo_data.py").read_text(encoding="utf-8")
        (app / "demo_data.py").write_text(d.replace("int(round(r))) for m, s, r", "round(r * 2500.0, 2)) for m, s, r"), encoding="utf-8")
    d = (app / "demo_data.py").read_text(encoding="utf-8")
    (app / "demo_data.py").write_text(d.replace("def history(start_date=None):", "def history(start_date=None, **params):"), encoding="utf-8")
    others = [j["name"] for j in results if j is not result]
    if others:
        notes.append(f"The plan is built on {result['name']}. To use {' or '.join(others)} instead, run again with --result.")
    return [f"{j['name']}: the planner doesn't need it" for j in jobs if j not in (date, channel, group, spend, result) and j["job"] != "skip" and j["name"] not in others] + [f"{j['name']}: {j['why']}" for j in jobs if j["job"] == "skip"]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("sql", type=Path)
    ap.add_argument("app", type=Path)
    ap.add_argument("--kind", choices=["results", "report", "planner"])
    ap.add_argument("--result")
    ap.add_argument("--item")
    ap.add_argument("--columns")
    ap.add_argument("--sample", type=Path)
    ap.add_argument("--dialect", default="snowflake")
    a = ap.parse_args()
    if a.app.exists():
        stop(f"{a.app} already exists. Choose another name.")
    raw = a.sql.read_text(encoding="utf-8-sig")
    if "{{" in raw or "{%" in raw:
        stop("This is a dbt or Jinja template. Compile it first (dbt compile) and use the result.")
    try:
        query, params, notes = one_query(raw, a.dialect)
        tree = sqlglot.parse_one(query, dialect=a.dialect)
    except sqlglot.errors.SqlglotError as e:
        stop(f"The SQL couldn't be read as {a.dialect}: {str(e).splitlines()[0]}\nTry --dialect, or start from new_app.py and write the query by hand.")
    given = a.columns.split(",") if a.columns else next(csv.reader(a.sample.open(encoding="utf-8-sig"))) if a.sample else None
    found = describe(query, a.dialect)
    item = found["statements"][0]
    if given:
        def role(n):
            n = n.strip().lower()
            if PERSONAL.search(n):
                return "personal", ""
            if ID.search(n):
                return "id", ""
            if RATIO.search(n):
                return "measure", "name looks like a ratio"
            return ("date", "") if DATE.search(n) else ("measure", "looks additive") if MEASURE.search(n) else ("dimension", "")
        item["columns"] = [dict(name=n.strip(), role=role(n)[0], totals=role(n)[1]) for n in given if n.strip()]
    if not given and (not item.get("columns") or any("SELECT *" in w for w in found["warnings"])):
        stop("The query uses SELECT *, so its columns can't be seen. Add --columns name1,name2,... or --sample with a CSV of a few rows.")
    jobs = sort_columns(tree, item["columns"], a.dialect, bool(given))
    guess = suggest({"statements": [item]})
    kind = a.kind or ("results" if a.item else None) or ("planner" if guess.startswith("planner") else "report")
    item_job, kind_job = pick_item(jobs, a.item) if kind == "results" else (None, None)
    warn = [w for w in found["warnings"] if w.startswith(("POSSIBLE DOUBLE", "LIMIT"))]
    subprocess.run([sys.executable, str(Path(__file__).with_name("new_app.py")), kind, str(a.app)], check=True, stdout=subprocess.DEVNULL)
    title = words(safe(a.app.name.replace("-", "_")))
    tables = item.get("tables", [])
    try:
        skipped = planner(a.app, title, query, params, jobs, tables, notes, a.result) if kind == "planner" else report(a.app, title, query, params, jobs, tables, notes, item_job, kind_job)
    except BaseException:   # never leave a half-made app behind
        shutil.rmtree(a.app)
        raise
    print(f"Built {a.app} as a {kind} {'page' if kind == 'results' else 'app'}.")
    if item_job:
        print(f"  One card per: {item_job['name']}. Tabs: {kind_job['name'] if kind_job else 'none'}")
    elif not a.kind and kind == "report" and any(j["job"] == "filter" and ITEM.search(j["name"]) for j in jobs):
        print(f"NOTE: the query names individual things ({next(j['name'] for j in jobs if j['job'] == 'filter' and ITEM.search(j['name']))}). For a search and results page like the public site, run again with --kind results.")
    for label, job in (("Date", "date"), ("Filters", "filter"), ("Adds up", "measure"), ("Rates", "rate")):
        got = [j["name"] for j in jobs if j["job"] == job]
        if got:
            print(f"  {label}: {', '.join(got)}")
    for w in warn:
        print("FIX FIRST:", w)
    for n in notes:
        print("NOTE:", n)
    for s in skipped:
        print("LEFT OUT", s)
    if any(str(v).startswith("TO DO") for v in params.values()):
        print("TO DO: give a value to", ", ".join(k for k, v in params.items() if str(v).startswith("TO DO")), "in settings.py")
    print("Next: finish the TO DO lines in settings.py, then run check_app.py.")


if __name__ == "__main__":
    main()
