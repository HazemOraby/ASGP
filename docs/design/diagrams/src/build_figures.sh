#!/bin/sh
# Rebuild every figure: PlantUML sources and hand-placed SVG -> SVG, PNG (print resolution) and vector PDF.
# Usage: PLANTUML_JAR=/path/plantuml.jar build_figures.sh <repo_root> [inventory.json]
# <repo_root> is a checkout of AbdulrahmanWOW/ASGP1 at the commit the document names.
# Needs: Java, PlantUML (1.2026.10 was used), Python 3, rsvg-convert, DejaVu Sans fonts.
set -e
HERE0=$(cd "$(dirname "$0")" && pwd)
REPO=${1:?usage: build_figures.sh <repo_root> [inventory.json]}
INV=${2:-$HERE0/../../content/code_inventory_32424fb.json}
JAR=${PLANTUML_JAR:?set PLANTUML_JAR to plantuml.jar}
HERE=$(cd "$(dirname "$0")" && pwd)
cd "$HERE"
mkdir -p ../svg ../png ../pdf
# 1. generated sources
python3 class_figs.py "$INV" . > /dev/null
python3 gen_erd.py "$REPO/backend/app/db/models.py" fig_erd.puml
python3 fig01_use_case.py ../svg/fig01_use_case.svg
python3 fig05_dfd.py ../svg > /dev/null
mv ../svg/dfd_flows.json ../dfd_flows.json
# 2. PlantUML -> SVG and PNG
JAVA_TOOL_OPTIONS= java -Djava.awt.headless=true -DPLANTUML_LIMIT_SIZE=24000 -jar "$JAR" -tsvg -o ../svg *.puml 2>&1 | grep -v "Picked up" || true
JAVA_TOOL_OPTIONS= java -Djava.awt.headless=true -DPLANTUML_LIMIT_SIZE=24000 -jar "$JAR" -tpng -o ../png *.puml 2>&1 | grep -v "Picked up" || true
# 3. hand-placed SVG -> PNG; every SVG -> vector PDF
for f in fig01_use_case fig05_dfd_level0 fig06_dfd_level1_flows fig07_dfd_level1_stores; do
  rsvg-convert -z 2 ../svg/$f.svg -o ../png/$f.png
done
for f in ../svg/*.svg; do
  rsvg-convert -f pdf -o ../pdf/$(basename "$f" .svg).pdf "$f"
done
ls ../pdf | wc -l
