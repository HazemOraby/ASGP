#!/bin/sh
# Render PlantUML sources to PNG. Usage: render.sh <puml files...>   (output goes to ../png)
JAR=${PLANTUML_JAR:?set PLANTUML_JAR to plantuml.jar}
OUT=$(cd "$(dirname "$0")/../png" && pwd)
JAVA_TOOL_OPTIONS= java -Djava.awt.headless=true -DPLANTUML_LIMIT_SIZE=24000 -jar "$JAR" -tpng -o "$OUT" "$@" 2>&1 | grep -v "Picked up" || true
