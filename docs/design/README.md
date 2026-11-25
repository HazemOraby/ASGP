# ASGP Analysis & Design v4 — diagram sources and build

Checked against `AbdulrahmanWOW/ASGP1`, branch `design-v4-alignment`, commit `32424fb` (the branch starts from `new-test-branch-with-newer-sdks-and-proxy` at `ec8cc55`).

## Layout

| Path | Content |
|---|---|
| `diagrams/src/*.puml` | PlantUML sources: 13 class figures, ERD, 2 activity, 6 sequence, 4 state, deployment, backend components |
| `diagrams/src/style.iuml` | Shared PlantUML style |
| `diagrams/src/class_figs.py`, `pumlgen.py` | Generate the class `.puml` files from the code inventory (class boxes come from the code; relationships and notes are written by hand in `class_figs.py`) |
| `diagrams/src/gen_erd.py` | Generates `fig_erd.puml` from `backend/app/db/models.py` |
| `diagrams/src/fig01_use_case.py`, `fig05_dfd.py`, `dfdkit.py`, `svgkit.py` | Hand-placed SVG: use case diagram and the three data flow diagrams (the DFD script also checks balancing and the DFD rules) |
| `diagrams/svg/` | Every figure as SVG (PlantUML output and the hand-placed SVG sources) |
| `diagrams/png/` | Every figure as PNG at print resolution; `arch_level0.png`, `arch_level1.png` are the approved pages at 330 dpi |
| `diagrams/pdf/` | Every figure as vector PDF (what the document embeds) |
| `diagrams/dfd_flows.json` | DFD flow tables (generated) |
| `content/` | Text extracted from the three source PDFs (so unchanged text stays word for word), the approved architecture PDF, and the code inventory at `32424fb` |
| `tools/build_pdf.py` | Builds the document (ReportLab layout, then vector figures stamped with pypdf) |
| `tools/check_pdf.py` | Checks on the built PDF: blank pages, contents numbers, leftovers of old names and IDs |
| `tools/gap_report.py` | Generates `GAP_REPORT.md` and `gap_report_members.csv` |
| `tools/inventory.py` | Makes the code inventory (syntax-tree dump) from a checkout |
| `tools/extract_tables.py` | Extracts tables and paragraphs, with bold / italic / monospace runs, from a ReportLab-built PDF |
| `tools/scenario_check.py` | Runs the §4.3 e-mail scenario against the real backend in-process and prints outcomes and reason codes |

## Rebuild

```sh
# 1. code inventory (only when the code changed)
python3 tools/inventory.py <repo_root> content/ && mv content/inventory.json content/code_inventory_32424fb.json
# 2. figures
PLANTUML_JAR=/path/to/plantuml.jar diagrams/src/build_figures.sh <repo_root>
# 3. document
python3 tools/build_pdf.py . ASGP_Analysis_and_Design_v4.pdf      # needs reportlab, pypdf, DejaVu fonts
python3 tools/check_pdf.py ASGP_Analysis_and_Design_v4.pdf        # needs pdfplumber
# 4. gap report
python3 tools/gap_report.py content/code_inventory_32424fb.json diagrams/src GAP_REPORT.md gap_report_members.csv
# scenario check (from the repo root, in its virtualenv)
PYTHONPATH=<repo_root> python tools/scenario_check.py /tmp/scn
```
