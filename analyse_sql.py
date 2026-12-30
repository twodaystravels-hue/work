#!/usr/bin/env python3
"""Read a SQL file and describe what an app needs to know about it.

    python analyse_sql.py query.sql [--dialect snowflake] [--json]

Roles are guesses from expressions and names. Confirm them against the SQL before building.
"""
import argparse
import json
import re
import sys
from pathlib import Path

try:
    import sqlglot
    from sqlglot import exp
except ImportError:
    try:   # the Copilot version carries sqlglot with it, because nothing can be installed there
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import sql_reader
        sys.path.insert(0, sql_reader.unpack())
        import sqlglot
        from sqlglot import exp
    except ImportError:
        sys.exit("Needs sqlglot: pip install sqlglot")

PERSONAL = re.compile(r"(e_?mail|surname|last_?name|first_?name|full_?name|customer_?name|phone|mobile|post_?code|"
                      r"address|dob|date_of_birth|passport)", re.I)
RATIO = re.compile(r"(rate|ratio|pct|percent|share|average|avg|per_|_per|cpa|cpc|ctr|roas|roi|yield|margin_p)", re.I)
MEASURE = re.compile(r"(^result$|(^|_)rev($|_)|conversions|price|fare|visits|sessions|sends|opens|orders|leads|enquir|cancellations|count|total|sum|amount|revenue|spend|cost|sales|value|bookings|passengers|pax|quotes|calls|"
                     r"clicks|impressions|nights|gbp|qty|quantity|num_|_num)", re.I)
DATE = re.compile(r"(date|month|week|_dt$|_at$|day$|year|timestamp|period)", re.I)
ID = re.compile(r"(^id$|_id$|_key$|_ref$|number$|_no$)", re.I)


LABEL = re.compile(r"(_band|_group|_type|_tier|_bucket|_category|_segment|_status|_flag|_name|_code|_desc|_description|_label|_reason)$|^(is|has)_", re.I)


def is_text(node):
    """True where the expression can only give text, whatever the column is called."""
    if isinstance(node, exp.Paren):
        return is_text(node.this)
    if isinstance(node, exp.Case):
        ends = [i.args["true"] for i in node.args["ifs"]] + ([node.args["default"]] if node.args.get("default") else [])
        ends = [e for e in ends if not isinstance(e, exp.Null)]
        return bool(ends) and any(is_text(e) for e in ends)
    return isinstance(node, (exp.DPipe, exp.Concat, exp.Upper, exp.Lower, exp.Initcap, exp.Trim, exp.Substring, exp.ToChar, exp.TimeToStr)) or (isinstance(node, exp.Literal) and node.is_string)


def is_date(node):
    """True where the expression gives a date, whatever the column is called."""
    if isinstance(node, (exp.Cast, exp.TryCast)):
        return node.to.is_type("date", "timestamp", "timestampntz", "timestampltz", "timestamptz", "datetime")
    return isinstance(node, (exp.DateTrunc, exp.TimestampTrunc, exp.DateAdd, exp.DateSub, exp.LastDay, exp.TsOrDsToDate, exp.StrToDate, exp.CurrentDate))


def role(name, node):
    """Return (role, how it may be totalled in the app)."""
    if PERSONAL.search(name):
        return "personal", "leave out unless the user asks for it"
    if node is not None and is_text(node):
        return ("id", "count it, never chart it") if ID.search(name) and not isinstance(node, exp.Case) else ("date", "") if node.find(exp.ToChar, exp.TimeToStr) and DATE.search(name) else ("dimension", "")
    if node is not None and is_date(node):
        return "date", ""
    aggs = [] if node is None else [a for a in node.find_all(exp.AggFunc)]
    distinct = node is not None and any(a.find(exp.Distinct) for a in aggs)
    approx = node is not None and node.find(exp.ApproxDistinct) is not None
    if node is not None and node.find(exp.Window):
        return "measure", "window function: do not re-total, recompute after filtering"
    if distinct or approx:
        return "measure", "distinct count: rows cannot be added up, query each level separately"
    if any(isinstance(a, (exp.Avg, exp.Median, exp.PercentileCont, exp.PercentileDisc)) for a in aggs):
        return "measure", "average or percentile: rows cannot be added or averaged, return numerator and denominator"
    if node is not None and (node.find(exp.Div) or node.find(exp.SafeDivide)) and not isinstance(node, exp.Sum):
        return "measure", "ratio: return numerator and denominator and divide in the app"
    if any(isinstance(a, (exp.Max, exp.Min)) for a in aggs):
        return ("date", "") if DATE.search(name) else ("measure", "min/max: take the min/max again, never add")
    if aggs:
        return "measure", "safe to add up"
    if ID.search(name):
        return "id", "count it, never chart it"
    if RATIO.search(name):
        return "measure", "name looks like a ratio: check before totalling"
    if LABEL.search(name):
        return "dimension", ""
    if DATE.search(name):
        return "date", ""
    if MEASURE.search(name):
        return "measure", "looks additive: check the grain first"
    return "dimension", ""


def describe(text, dialect):
    report = {"warnings": [], "statements": []}
    trees = [t for t in sqlglot.parse(text, dialect=dialect) if t is not None]
    if len(trees) > 1:
        report["warnings"].append(f"{len(trees)} statements. Each file in queries/ must hold one SELECT: fold temp "
                                  "tables into CTEs, and make each result set its own file.")
    for tree in trees:
        item = {"type": tree.key.upper()}
        report["statements"].append(item)
        if not isinstance(tree, exp.Query):
            report["warnings"].append(f"{tree.key.upper()} statement: the app should only read. Do not run it.")
            inner = tree.find(exp.Query)
            if inner is None:
                continue
            tree = inner
        ctes = {c.alias_or_name.lower() for c in tree.find_all(exp.CTE)}
        item["tables"] = sorted({t.sql(dialect=dialect, comments=False).split(" AS ")[0] for t in tree.find_all(exp.Table)
                                 if t.name.lower() not in ctes})
        item["ctes"] = sorted(ctes)
        first = tree
        while isinstance(first, exp.SetOperation):
            first = first.this
        cols = []
        for e in first.expressions:
            if isinstance(e, exp.Star) or (isinstance(e, exp.Column) and isinstance(e.this, exp.Star)):
                report["warnings"].append("SELECT * in the output: ask for the column list or a few sample rows.")
                continue
            name = e.alias_or_name
            if not name:
                report["warnings"].append(f"Unnamed output column: {e.sql(dialect=dialect)}. Give it an alias.")
                continue
            body = e.unalias()
            # Follow a plain column back to the CTE or inner query that computed it.
            seen = 0
            while isinstance(body, exp.Column) and seen < 8:
                seen += 1
                hit = None
                for c in [*tree.find_all(exp.CTE), *(d for d in tree.find_all(exp.Subquery) if isinstance(d.parent, (exp.From, exp.Join)))]:
                    q = c.this
                    if isinstance(q, exp.Select) and (not body.table or body.table.lower() in _aliases(first, c.alias_or_name)):
                        hit = next((x for x in q.expressions if x.alias_or_name.lower() == body.name.lower()), hit)
                if hit is None or hit.unalias() == body:
                    break
                body = hit.unalias()
            r, how = role(name, body)
            cols.append({"name": name.lower(), "role": r, "totals": how, "expression": e.unalias().sql(dialect=dialect)})
        item["columns"] = cols
        group = first.args.get("group") if isinstance(first, exp.Select) else None
        item["grouped"] = bool(group)
        fixed = []
        for where in tree.find_all(exp.Where):
            for cond in where.this.flatten() if isinstance(where.this, exp.And) else [where.this]:
                if cond.find(exp.Literal) and cond.find(exp.Column):
                    fixed.append(cond.sql(dialect=dialect))
        item["fixed_filters"] = fixed
        item["binds"] = sorted({p.name for p in tree.find_all(exp.Placeholder) if p.name})
        for select in tree.find_all(exp.Select):   # totals from two joined tables: rows on one side repeat for each match on the other
            if not select.args.get("joins"):
                continue
            sources = {}
            for agg in (g for e in select.expressions for g in e.find_all(exp.Sum, exp.Count, exp.Avg)):
                if agg.find(exp.Distinct):
                    continue
                for c in agg.find_all(exp.Column):
                    if c.table:
                        sources.setdefault(c.table, set()).add(c.sql(dialect=dialect))
            everything = {c.table for e in select.expressions if e.find(exp.AggFunc) for c in e.find_all(exp.Column) if c.table}
            if sources and len(everything) > 1:
                totals = sorted(x for v in sources.values() for x in v)
                report["warnings"].append(f"POSSIBLE DOUBLE COUNTING: {', '.join(sorted(everything))} are joined and then totalled together. If one row matches several on the "
                                          f"other side, {', '.join(totals)} will be too big. Group each table on its own before joining.")
        if first.args.get("limit"):
            report["warnings"].append("LIMIT on the output: totals in the app would cover only those rows.")
        if not group and not any(c["totals"] == "safe to add up" for c in cols):
            report["warnings"].append("Row-level output: aggregate in SQL if it returns more than about 100,000 rows.")
        if cols and not any(c["role"] == "date" for c in cols):
            report["warnings"].append("No date column: no trend or prior-period comparison is possible.")
        if any(c["role"] == "personal" for c in cols):
            report["warnings"].append("Output holds personal data. Drop those columns unless the user confirms they are needed.")
    if re.search(r"(?<![\w$])\$[A-Za-z_]\w*", text):
        report["warnings"].append("Session variables ($name): rewrite as :name binds.")
    return report


def suggest(report):
    """Which template fits. The planner needs spend and a result, by month and channel."""
    for item in report["statements"]:
        cols = item.get("columns", [])
        spend = [c["name"] for c in cols if c["role"] == "measure" and re.search(r"spend|cost|budget|invest", c["name"]) and not re.search(r"per|cp[a-z]$|avg|rate", c["name"])]
        result = [c["name"] for c in cols if c["role"] == "measure" and re.search(r"booking|quote|revenue|sales|passenger|pax|enquir|lead|order|conversions|(^|_)rev($|_)|^result$", c["name"])
                  and not re.search(r"per|avg|rate|value", c["name"])]
        channel = [c["name"] for c in cols if c["role"] == "dimension" and re.search(r"channel|activity|media|campaign|source|tactic", c["name"])]
        date = [c["name"] for c in cols if c["role"] == "date"]
        if spend and result and channel and date:
            return (f"planner. Map {date[0]} to month, {channel[0]} to channel, {spend[0]} to spend and one of ({', '.join(result)}) to result. "
                    "Use it only if someone decides the spend; otherwise report")
    return "report. There is no spend and result by month and channel to plan with"


def _aliases(select, cte):
    """Names a CTE goes by in the outer FROM and JOINs."""
    return {(cte or "").lower()} | {t.alias_or_name.lower() for t in select.find_all(exp.Table) if t.name.lower() == cte.lower()}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("sql", type=Path)
    ap.add_argument("--dialect", default="snowflake")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    try:
        rep = describe(a.sql.read_text(encoding="utf-8-sig"), a.dialect)
    except sqlglot.errors.SqlglotError as err:
        sys.exit(f"Could not parse as {a.dialect}: {err}\nRead the SQL by hand instead.")
    if a.json:
        rep["suggested_template"] = suggest(rep)
        print(json.dumps(rep, indent=2))
        return
    for i, s in enumerate(rep["statements"], 1):
        print(f"Statement {i}: {s['type']}")
        for key in ("tables", "ctes", "binds", "fixed_filters"):
            if s.get(key):
                print(f"  {key}: " + "; ".join(s[key]))
        for c in s.get("columns", []):
            print(f"  {c['name']:<28}{c['role']:<11}{c['totals']}")
    for w in dict.fromkeys(rep["warnings"]):
        print("WARNING:", w)
    print("SUGGESTED TEMPLATE:", suggest(rep))


if __name__ == "__main__":
    main()
