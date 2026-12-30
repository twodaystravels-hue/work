#!/usr/bin/env python3
"""Run an app on its sample data: tests, exceptions, leftover placeholders, and a screenshot of every tab.

    python check_app.py <app_folder> [--shots <folder>]

Exit code 1 if anything fails. Placeholders are listed as TO DO and don't fail the run.
"""
import argparse
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ap = argparse.ArgumentParser()
ap.add_argument("app", type=Path)
ap.add_argument("--shots", type=Path, default=Path("shots"))
args = ap.parse_args()
app, shots = args.app.resolve(), args.shots.resolve()
env, failed = {**os.environ, "SAGA_APP_DEMO": "1", "PYTHONDONTWRITEBYTECODE": "1"}, False



def without_streamlit():
    """Where Streamlit can't be installed: check the files, the settings and the sums, and be clear the page was not run."""
    import ast
    bad = []
    for f in sorted(app.rglob("*.py")):
        try:
            ast.parse(f.read_text(encoding="utf-8"))
        except SyntaxError as e:
            bad.append(f"{f.relative_to(app)} line {e.lineno}: {e.msg}")
    for name in ("look.py", "style.css", "figtree.woff2", "data.py", "requirements.txt", ".streamlit/config.toml"):
        if not (app / name).exists():
            bad.append(f"{name} is missing")
    if (app / "figures.py").exists() and not bad:
        import numpy as np
        sys.path.insert(0, str(app))
        sys.dont_write_bytecode = True
        import demo_data
        import figures as fg
        import settings as S
        raw = demo_data.rows(**S.PARAMS)
        raw.columns = [c.lower() for c in raw.columns]
        try:
            rows, _ = fg.tidy(raw)
            for m in S.MEASURES:
                for c in S.FILTERS:
                    if not m.get("over") and not np.isclose(fg.by(rows, c, m).sum(), fg.value(rows, m)):
                        bad.append(f"{m['name']} by {S.FILTERS[c]} doesn't add up to its total")
            for c in filter(None, [getattr(S, "ITEM", None), getattr(S, "KIND", None)]):
                if c not in S.FILTERS:
                    bad.append(f"{c} has to be in FILTERS too")
        except fg.InputError as e:
            bad.append(str(e))
        sql = re.sub(r"--[^\n]*", "", (app / "queries" / "rows.sql").read_text(encoding="utf-8")).lower()
        need = {*S.FILTERS, *(m[k] for m in S.MEASURES for k in ("add", "over") if m.get(k)), *([S.DATE] if S.DATE else [])}
        bad += [f"queries/rows.sql doesn't mention {c}, which settings.py uses" for c in sorted(need) if not re.search(rf"\b{re.escape(c.lower())}\b", sql)]
    for b in bad:
        print("FIX:", b)
    print("Files checked." if not bad else f"{len(bad)} to fix.", "Streamlit isn't available here, so THE PAGE WAS NOT RUN. Run test_app.py on a laptop before sharing the app.")
    return not bad


try:
    import streamlit  # noqa: F401
    have = True
except ImportError:
    have = False
if not have and not without_streamlit():
    sys.exit(1)
run = subprocess.run([sys.executable, "test_app.py"], cwd=app, env=env, capture_output=True, text=True)
if have and run.returncode:
    print("TESTS FAILED\n" + "\n".join(run.stderr.strip().splitlines()[-14:]))
    sys.exit(1)
if have:
    print(run.stdout.strip().splitlines()[-1])

for f in [f for f in [app / "settings.py", *sorted(app.glob("queries/*.sql")), *sorted(app.glob("sql/*.sql"))] if f.exists()]:
    for i, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
        if re.search(r"Say here|YOUR_|TO DO", line):
            print(f"TO DO {f.relative_to(app)} line {i}: {line.strip()[:110]}")

if not have:
    sys.exit(0)
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sys.exit("Playwright is not installed, so there are no screenshots. Look at every tab before delivering the app.")
with socket.socket() as s:
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
server = subprocess.Popen([sys.executable, "-m", "streamlit", "run", "streamlit_app.py", "--server.port", str(port), "--server.address", "127.0.0.1", "--server.headless", "true"],
                          cwd=app, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
try:
    for _ in range(60):
        try:
            urllib.request.build_opener(urllib.request.ProxyHandler({})).open(f"http://127.0.0.1:{port}/_stcore/health")
            break
        except OSError:
            time.sleep(0.5)
    shots.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        chrome = shutil.which("google-chrome") or shutil.which("chromium")
        browser = p.chromium.launch(**({"executable_path": chrome} if chrome else {}), args=["--no-sandbox"])
        for name, w, h in (("desktop", 1440, 1000), ("phone", 390, 844)):
            page = browser.new_page(viewport={"width": w, "height": h})
            page.goto(f"http://127.0.0.1:{port}")
            page.wait_for_selector(".sg-foot", timeout=60000)
            page.wait_for_timeout(2500)
            main = page.locator('[data-testid="stMain"]')
            for i, tab in enumerate(page.get_by_role("tab").all_inner_texts() if name == "desktop" else [None]):
                if tab:
                    page.set_viewport_size({"width": w, "height": h})
                    page.get_by_role("tab", name=tab, exact=True).click()
                    page.wait_for_timeout(900)
                tall, over = main.evaluate("e => [e.scrollHeight, e.scrollWidth - e.clientWidth]")
                page.set_viewport_size({"width": w, "height": min(tall, 6000)})
                page.wait_for_timeout(900)
                page.screenshot(path=shots / (f"{i}-{tab.lower().replace(' ', '-')}.png" if tab else f"{name}.png"))
                if over > 1:
                    print(f"{tab or name}: the page scrolls sideways by {over}px")
                    failed = True
                if page.locator('[data-testid="stException"]').count():
                    print(f"{tab or name}: an exception is showing")
                    failed = True
        browser.close()
    print("Screenshots in", shots)
finally:
    server.terminate()
    server.wait()
sys.exit(1 if failed else 0)
