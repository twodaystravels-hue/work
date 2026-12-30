#!/usr/bin/env python3
"""Turns Excel source files into a finished media optimiser app.

    python builder.py Ocean.xlsm River.xlsx --name "Travel Media Optimiser" --out built
    python builder.py Ocean.xlsm --check                      only check the files
    python builder.py plan.xlsx --rename "Old name=New name"   change a product's name

Reads two kinds of workbook, in any mix:
  1. An Excel optimiser: sheets Response Curves (Last 52), Settings, Media Inflation, Assumptions. One product each.
  2. The source template: sheets Products, Channels, Curves. Any number of products.
"""
import argparse
import datetime as dt
import io
import json
import re
import sys
import types
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import openpyxl
import pandas as pd

import app_files

# The engine and reader come out of the packed app, so the builder and the finished app always agree.
_FILES = app_files.files()


def _module(name):
    mod = types.ModuleType(name)
    mod.__file__ = str(Path(__file__).with_name(name + ".py"))
    sys.modules[name] = mod
    exec(compile(_FILES[name + ".py"], name + ".py", "exec"), mod.__dict__)
    return mod


opt = _module("optimiser")
loader = _module("data_loader")
InputError, Model = opt.InputError, loader.Model
STEP = 10_000.0
PRODUCT_WORDS = {"ocean": "Ocean cruise", "river": "River cruise", "holiday": "Holidays", "tour": "Escorted tours", "stay": "Hotel stays"}


@dataclass
class Product:
    name: str
    model: object
    source: str
    example: bool = False
    fixes: list = field(default_factory=list)   # must be put right before building
    notes: list = field(default_factory=list)   # worth knowing


def money(x):
    a, s = abs(x), "-" if x < 0 else ""
    return f"{s}£{a / 1e6:,.2f}m" if a >= 1e6 else f"{s}£{a / 1e3:,.0f}k"


def product_name(filename):
    stem = re.sub(r"[_\-]+", " ", Path(filename).stem)
    hits = [v for k, v in PRODUCT_WORDS.items() if re.search(rf"\b{k}s?\b", stem, re.I)]
    return hits[0] if len(hits) == 1 else re.sub(r"\s+", " ", stem).strip()[:40] or "Product"


# ---------- Reading ----------
def _sheet(wb, name, columns):
    """A sheet as a table. The heading row is the first one holding every column asked for."""
    real = next((s for s in wb.sheetnames if s.strip().lower() == name.lower()), None)
    if not real:
        raise InputError(f"There is no '{name}' sheet.")
    rows = [list(r) for r in wb[real].iter_rows(values_only=True)]
    norm = lambda v: re.sub(r"\s*\(.*?\)", "", str(v or "")).strip().lower()
    for i, r in enumerate(rows[:15]):
        heads = [norm(v) for v in r]
        if all(c in heads for c in columns):
            names = [str(v).strip() if v not in (None, "") else None for v in r]
            keep = [k for k, n in enumerate(names) if n]
            low = [heads[k] if heads[k] in columns else names[k] for k in keep]
            dup = sorted({n for n in low if [x.lower() for x in low].count(n.lower()) > 1})
            if dup:
                raise InputError(f"The '{name}' sheet has the same heading twice: {', '.join(dup)}.")
            body = [[x[k] for k in keep] for x in rows[i + 1:] if any(x[k] not in (None, "") for k in keep)]
            return pd.DataFrame(body, columns=low)
    raise InputError(f"The '{name}' sheet needs these headings: {', '.join(columns)}.")


def _numbers(df, cols, sheet):
    for c in cols:
        text = df[c].map(lambda v: isinstance(v, str) and v.strip() != "")
        df[c] = pd.to_numeric(df[c].map(lambda v: re.sub(r"[£,\s]", "", v) if isinstance(v, str) else v), errors="coerce")
        if (text & df[c].isna()).any():
            row = df.index[text & df[c].isna()][0]
            raise InputError(f"'{sheet}' has text where a number should be, in the {c} column for {df.iloc[row, 0]}.")
    return df


def _tidy_curve(table):
    """Any spend steps to even £10k steps from £0. Returns the table and what was done."""
    said, t = [], table.sort_index()
    if t.index.duplicated().any():
        raise InputError("The same spend level appears twice on the curves.")
    if t.index[0] < 0:
        raise InputError("Spend on the curves can't be below £0.")
    if t.index[0] > 0:
        t = pd.concat([pd.DataFrame(0.0, index=[0.0], columns=t.columns), t])
        said.append("The curves had no £0 row, so £0 spend was taken as £0 revenue.")
    gaps = np.diff(t.index.to_numpy(float))
    if len(gaps) and np.allclose(gaps, gaps[0]) and gaps[0] <= STEP:
        return t, said
    top = t.index[-1]
    step = STEP if top >= 20 * STEP else max(top / 100, 1.0)
    x = np.arange(0, top + step * 1e-6, step)
    out = pd.DataFrame({c: np.interp(x, t.index, t[c]) for c in t.columns}, index=x)
    said.append(f"The curves were filled in at £{step:,.0f} steps, using straight lines between your points.")
    return out, said


def read_template(wb, source):
    p = _numbers(_sheet(wb, "Products", ["product", "budget", "revenue target", "non-media revenue"]),
                 ["budget", "revenue target", "non-media revenue"], "Products")
    c = _numbers(_sheet(wb, "Channels", ["product", "channel", "last year spend", "minimum", "maximum", "media inflation"]),
                 ["last year spend", "minimum", "maximum", "media inflation"], "Channels")
    k = _sheet(wb, "Curves", ["product", "spend"])
    _numbers(k, [x for x in k.columns if x != "product"], "Curves")
    for df in (p, c, k):
        df["product"] = df["product"].map(lambda v: str(v).strip() if v not in (None, "") else None)
    p = p[p["product"].notna()]
    if p.empty:
        raise InputError("The 'Products' sheet has no products on it.")
    if p["product"].str.lower().duplicated().any():
        raise InputError("Each product should appear once on the 'Products' sheet.")
    lost = sorted((set(c["product"].dropna()) | set(k["product"].dropna())) - set(p["product"]))
    if lost:
        raise InputError(f"On the Channels or Curves sheet but not on Products: {', '.join(lost)}. Spellings must match.")
    first = next((s for s in wb.sheetnames if s.strip().lower() == "read me"), None)
    example = bool(first) and any(str(v).strip().lower() == "example" for r in wb[first].iter_rows(max_row=8, values_only=True) for v in r if v)
    heads = {str(x).strip().lower(): x for x in k.columns if x not in ("product", "spend")}
    out = []
    for row in p.to_dict("records"):
        name = row["product"]
        mine = c[(c["product"] == name) & c["channel"].notna()].copy()
        mine["channel"] = mine["channel"].map(lambda v: str(v).strip())
        if mine.empty:
            raise InputError(f"{name} has no rows on the 'Channels' sheet.")
        if mine["channel"].str.lower().duplicated().any():
            raise InputError(f"{name} has the same channel twice on the 'Channels' sheet.")
        missing = [x for x in mine["channel"] if x.lower() not in heads]
        if missing:
            raise InputError(f"{name}: no curve column for {', '.join(missing)}. Column headings on 'Curves' must match the channel names.")
        table = k[k["product"] == name]
        if len(table) < 2 or table["spend"].isna().any():
            raise InputError(f"{name} needs at least two rows on 'Curves', each with a spend level.")
        curve = table.set_index("spend")[[heads[x.lower()] for x in mine["channel"]]].astype(float)
        curve.columns = list(mine["channel"])
        if curve.isna().any().any():
            bad = [x for x in curve.columns if curve[x].isna().any()]
            raise InputError(f"{name}: blank revenue on the curve for {', '.join(bad)}. Fill every spend level.")
        spare = [heads[h] for h in heads if h not in set(mine["channel"].str.lower()) and table[heads[h]].notna().any()]
        blank = [x for x in ("budget", "non-media revenue") if pd.isna(row[x])]
        if blank:
            raise InputError(f"{name}: {' and '.join(blank)} is blank on 'Products'.")
        curve, said = _tidy_curve(curve)
        ch = mine.set_index("channel").rename(columns={"last year spend": "last_year", "media inflation": "inflation"})
        ch = ch[["last_year", "minimum", "maximum", "inflation"]].astype(float)
        if ch["last_year"].isna().any():
            raise InputError(f"{name}: last year spend is blank for {', '.join(ch.index[ch['last_year'].isna()])}. Use 0 if there was none.")
        ch["inflation"] = ch["inflation"].fillna(0)
        if (ch["inflation"].abs() > 1).any():   # typed as 5 rather than 5%
            ch["inflation"] /= 100
            said.append("Media inflation was read as whole percentages, so 5 means 5%.")
        target = row["revenue target"]
        if pd.isna(target):
            target = row["non-media revenue"] + opt.revenue_at(curve, ch["last_year"]).sum()
            said.append(f"No revenue target given, so it starts at {money(target)}, the model's figure for last year.")
        if spare:
            said.append(f"Curves with no row on 'Channels' were left out: {', '.join(spare)}.")
        ch.index.name = "channel"
        out.append(Product(name, Model(curves=curve, channels=ch, budget=float(row["budget"]), sales_target=float(target),
                                       non_media=float(row["non-media revenue"])), source, example, notes=said))
    return out


def read_file(file, filename):
    """file: path or file object. Returns a list of Products, or raises InputError."""
    if not str(filename).lower().endswith((".xlsx", ".xlsm")):
        raise InputError("Only .xlsx and .xlsm files can be read. Save it as .xlsx in Excel first.")
    raw = Path(file).read_bytes() if isinstance(file, (str, Path)) else file.read()
    try:
        wb = openpyxl.load_workbook(io.BytesIO(raw), data_only=True)
    except Exception as e:
        raise InputError("The file couldn't be opened. It may be password protected or damaged.") from e
    names = {s.strip().lower() for s in wb.sheetnames}
    if {"products", "channels", "curves"} <= names:
        return read_template(wb, filename)
    if "settings" in names and any(n.startswith("response curves") for n in names):
        try:
            return [Product(product_name(filename), loader.load_workbook(io.BytesIO(raw)), filename)]
        except InputError as e:
            tail = " If those cells hold formulas, open the file in Excel, save it and try again." if "blank" in str(e) or "isn't a number" in str(e) or "revenue figure" in str(e) else ""
            raise InputError(str(e) + tail) from e
    raise InputError(f"This isn't a layout the builder knows. It has: {', '.join(wb.sheetnames[:8])}. Use an Excel optimiser, or copy the figures into the source template.")


# ---------- Checking ----------
def check(p):
    """Fills in fixes and notes. Notes already there from reading are kept."""
    m, ch, cv = p.model, p.model.channels, p.model.curves
    p.fixes = []
    add = lambda t: p.notes.append(t) if t not in p.notes else None
    try:
        opt.check_curves(cv)
    except InputError as e:
        p.fixes.append(str(e))
        return p
    low = [c.lower() for c in cv.columns]
    if len(set(low)) < len(low):
        p.fixes.append("Two channels have the same name apart from capital letters.")
    if (ch["last_year"].fillna(0) < 0).any() or m.budget <= 0 or m.non_media < 0:
        p.fixes.append("Budget must be above £0, and last year spend and non-media revenue can't be negative.")
    try:
        lo, hi = opt.snap_limits(cv, ch["minimum"], ch["maximum"])
    except InputError as e:
        p.fixes.append(str(e))
        return p
    if m.budget < lo.sum():
        p.fixes.append(f"The minimums add up to {money(lo.sum())}, more than the {money(m.budget)} budget.")
    if p.fixes:
        return p
    top = cv.index[-1]
    falls = [c for c in cv.columns if (np.diff(cv[c]) < -1).any()]
    if falls:
        add(f"Revenue falls as spend rises somewhere on the curve for {', '.join(falls)}. Check those curves.")
    if (cv.iloc[0].abs() > 1).any():
        add("Some curves show revenue at £0 spend. That usually belongs in non-media revenue.")
    bend = [c for c in opt.non_concave(cv) if c not in falls]
    if bend:
        add(f"Returns speed up before they slow down for {', '.join(bend)}. The split may not be the very best for these.")
    past = [c for c in cv.columns if (ch["last_year"][c] or 0) > top]
    if past:
        add(f"Last year's spend is past the end of the curve ({money(top)}) for {', '.join(past)}, so last year's revenue is understated.")
    over = [c for c in cv.columns if ch["maximum"][c] > top]
    if over:
        add(f"The maximum is past the end of the curve for {', '.join(over)}. The app stops at {money(top)}.")
    if m.budget > hi.sum():
        add(f"The budget is more than the maximums allow. Only {money(hi.sum())} of {money(m.budget)} can be spent.")
    best = m.non_media + opt.optimise(cv, lo, hi, budget=m.budget).revenue.sum()
    if m.sales_target > best:
        add(f"The {money(m.sales_target)} revenue target is out of reach within the budget and limits. The most is {money(best)}.")
    if cv.to_numpy().max() < 1000 and ch["last_year"].sum() > 100_000:
        add("Curve revenue looks tiny beside spend. Check it's in pounds, not thousands or bookings.")
    ly = opt.revenue_at(cv, ch["last_year"].fillna(0)).sum() / max(ch["last_year"].sum(), 1)
    if ly > 50:
        add(f"The curves say £{ly:,.0f} back for every £1 last year. Check the curves are revenue in pounds.")
    return p


def plan(m):
    """The app's opening plan, to compare with the Excel optimiser."""
    cv = opt.apply_inflation(m.curves, m.channels["inflation"], opt.COST)
    r = opt.optimise(cv, m.channels["minimum"], m.channels["maximum"], budget=m.budget)
    ly = m.channels["last_year"].fillna(0)
    return pd.DataFrame({"Last year spend": ly, "Plan spend": r.spend, "Change": r.spend - ly,
                         "Last year media revenue": opt.revenue_at(cv, ly), "Plan media revenue": r.revenue}).rename_axis("Channel")


# ---------- Building ----------
README = """# {name}

Built on {day} from: {sources}.

**This folder holds the figures from those files.** Share it only with people allowed to see them, and don't put it on a public site.

## Run it on a laptop

Open a terminal in this folder:

    pip install -r requirements.txt
    streamlit run streamlit_app.py

## Put it in Snowflake

Create a Streamlit app in Snowsight, add every file in this folder, and keep `streamlit_app.py` as the main file. Your role needs
permission to create Streamlit apps. No tables are read, so it needs no other access.

## Check it before sharing

Run `python test_app.py`, then compare The plan tab with the Excel optimiser, using the same budget and limits.
The Excel may treat media inflation differently. Advanced settings has both methods.

## Update the figures

Rebuild it from the new Excel files. Don't edit the CSV files by hand.
"""
THEME = """[theme]
base = "light"
primaryColor = "#1D3281"
backgroundColor = "#FFFFFF"
secondaryBackgroundColor = "#F6FCFC"
textColor = "#22263A"

[browser]
gatherUsageStats = false
"""


def folder_name(name):
    return re.sub(r"[^A-Za-z0-9]+", "-", name).strip("-").lower() or "media-optimiser"


def build(products, name="Travel Media Optimiser", today=None):
    """Returns the finished app as {path: bytes}."""
    if not products:
        raise InputError("There are no products to build from.")
    names = [p.name.strip() for p in products]
    if "" in names or len({n.lower() for n in names}) < len(names):
        raise InputError("Every product needs its own name.")
    stuck = [p.name for p in products if check(p).fixes]
    if stuck:
        raise InputError(f"Fix the problems in {', '.join(stuck)} first.")
    day = (today or dt.date.today())
    day = f"{day.day} {day:%B %Y}"
    sources = sorted({p.source for p in products})
    example = [p.name for p in products if p.example]
    notice = (("Example data. " + ("These figures are" if len(example) == len(products) else f"The figures for {', '.join(example)} are")
               + " invented and are only here to show how the app works.") if example else f"Figures from {', '.join(sources)}. Built on {day}.")
    curves, channels, rows = [], [], []
    for p, n in zip(products, names):
        t = p.model.curves.copy()
        t.insert(0, "spend", t.index)
        t.insert(0, "product", n)
        curves.append(t)
        ch = p.model.channels.reset_index(names="channel")[["channel", "last_year", "minimum", "maximum", "inflation"]]
        ch.insert(0, "product", n)
        channels.append(ch)
        rows.append((n, p.model.budget, p.model.sales_target, p.model.non_media))
    csv = lambda df: df.to_csv(index=False).encode("utf-8")
    info = ('"""What this app was built from. Written by the builder."""\n'
            f"APP = {json.dumps(name, ensure_ascii=False)}\nNOTICE = {json.dumps(notice, ensure_ascii=False)}\n"
            f"SOURCES = {json.dumps([f'Figures come from {s}.' for s in sources] + [f'Built on {day}.'], ensure_ascii=False)}\n")
    out = dict(_FILES)
    out |= {"app_info.py": info.encode("utf-8"), "response_curves.csv": csv(pd.concat(curves)), "channels.csv": csv(pd.concat(channels)),
            "products.csv": csv(pd.DataFrame(rows, columns=["product", "budget", "sales_target", "non_media"])),
            "README.md": README.format(name=name, day=day, sources=", ".join(sources)).encode("utf-8"),
            ".streamlit/config.toml": THEME.encode("utf-8")}
    return {f"{folder_name(name)}/{k}": v for k, v in out.items()}


def zipped(files):
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w", zipfile.ZIP_DEFLATED) as z:
        for k, v in files.items():
            z.writestr(k, v)
    return b.getvalue()


def main():
    a = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    a.add_argument("files", nargs="+")
    a.add_argument("--name", default="Travel Media Optimiser")
    a.add_argument("--out", default=".")
    a.add_argument("--rename", action="append", default=[], help='"Old name=New name"')
    a.add_argument("--check", action="store_true", help="check the files without building")
    a = a.parse_args()
    products, failed = [], False
    for f in a.files:
        try:
            products += read_file(f, Path(f).name)
        except (InputError, OSError) as e:
            failed = True
            print(f"FIX {Path(f).name}: {e}")
    swaps = dict(x.split("=", 1) for x in a.rename if "=" in x)
    unknown = [k for k in swaps if k not in [p.name for p in products]]
    if unknown:
        failed = True
        print(f"FIX --rename: no product called {', '.join(unknown)}. Found: {', '.join(p.name for p in products)}")
    for p in products:
        p.name = swaps.get(p.name, p.name)
        check(p)
        m = p.model
        print(f"\n{p.name}  (from {p.source}{', EXAMPLE FIGURES' if p.example else ''})")
        print(f"  {len(m.curves.columns)} channels. Budget {money(m.budget)}, last year {money(m.channels['last_year'].sum())}, "
              f"revenue target {money(m.sales_target)}, non-media {money(m.non_media)}")
        for t in p.fixes:
            print(f"  FIX: {t}")
        for t in p.notes:
            print(f"  NOTE: {t}")
        if not p.fixes:
            t = plan(m)
            print(f"  Opening plan: {money(t['Plan spend'].sum())} spend brings {money(t['Plan media revenue'].sum())} of media revenue, "
                  f"against {money(t['Last year media revenue'].sum())} for last year's spend")
            print("  Compare with the Excel: " + "; ".join(f"{c} {money(v)}" for c, v in t["Plan spend"].items()))
    if a.check:
        sys.exit(1 if failed or any(p.fixes for p in products) else 0)
    if failed:
        sys.exit("\nNothing was built. Put the FIX lines right first.")
    try:
        files = build(products, a.name)
    except InputError as e:
        sys.exit(f"\nNothing was built. {e}")
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    z = out / f"{folder_name(a.name)}.zip"
    z.write_bytes(zipped(files))
    print(f"\nBuilt {z} with {len(files)} files and {len(products)} products. The page itself has not been run.")


if __name__ == "__main__":
    main()
