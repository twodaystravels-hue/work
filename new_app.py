#!/usr/bin/env python3
"""Start an app from a template.   python new_app.py results|report|planner|forecast|mmm|optimiser <folder>

To go straight from a query to a working app, use make_app.py instead.
"""
import shutil
import sys
from pathlib import Path

KINDS = {
    "results": ("the data is in `queries/rows.sql`, the words and measures in `settings.py`", ""),
    "report": ("the data is in `queries/rows.sql`, the words and measures in `settings.py`", ""),
    "planner": ("the data is in `queries/history.sql`, the words and assumptions in `settings.py`", ""),
    "forecast": ("the inputs are in `data/`. `python refresh.py 2027-02-01` fills them from `queries/`", ""),
    "mmm": ("the model reads `sql/`, set up in `config.yaml`. `python export_for_app.py` runs it and saves the results for the app", "pip install scipy pyyaml matplotlib\n    "),
    "optimiser": ("the curves are in the three CSV files. Real ones can be loaded from an Excel optimiser, inside the app", ""),
}
if len(sys.argv) != 3 or sys.argv[1] not in KINDS:
    sys.exit(__doc__)
kind, folder = sys.argv[1], Path(sys.argv[2])
if folder.exists():
    sys.exit(f"{folder} already exists. Choose another name.")
assets = Path(__file__).resolve().parent.parent / "assets"
if not assets.exists():   # the Copilot version carries the same files inside app_files.py
    import tempfile
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from app_files import unpack
    assets = unpack(tempfile.mkdtemp())
skip = shutil.ignore_patterns("__pycache__")
shutil.copytree(assets / "kit", folder, ignore=skip)
shutil.copytree(assets / kind, folder, ignore=skip, dirs_exist_ok=True)
# Written here, not kept in assets, because folders starting with a dot are often lost when a skill is packed.
(folder / ".streamlit").mkdir(exist_ok=True)
(folder / ".streamlit" / "config.toml").write_text('''[theme]
base = "light"
primaryColor = "#1D3281"
backgroundColor = "#FFFFFF"
secondaryBackgroundColor = "#F6FCFC"
textColor = "#22263A"

[browser]
gatherUsageStats = false
''', encoding="utf-8")
(folder / ".streamlit" / "secrets.toml.example").write_text('''# Copy to secrets.toml, fill in, and never share or commit that copy.
[connections.snowflake]
account = "your_account"
user = "your.name@company.co.uk"
authenticator = "externalbrowser"
role = "your_role"
warehouse = "your_warehouse"
''', encoding="utf-8")
(folder / "README.md").write_text(f"""# {folder.name}

## Try it on sample data

    {KINDS[kind][1]}pip install -r requirements.txt
    SAGA_APP_DEMO=1 streamlit run streamlit_app.py

In PowerShell, run `$env:SAGA_APP_DEMO=1` first, then the streamlit line on its own.

## Run it on live data

Copy `.streamlit/secrets.toml.example` to `.streamlit/secrets.toml`, fill it in, and run
`streamlit run streamlit_app.py`. A failed query shows an error, never sample figures.

## Change it

- Data and settings: {KINDS[kind][0]}.
- `python test_app.py`: checks the sums and tries every main control
""", encoding="utf-8")
print(f"Created {folder} from the {kind} template: {KINDS[kind][0]}.")
