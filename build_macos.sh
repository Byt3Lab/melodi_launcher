#!/bin/bash
# Script de compilation de MELODI Launcher en application native macOS (.app)
set -e

echo "=== Compilation de MELODI Launcher (macOS Desktop PySide6) ==="

if [ -d ".venv" ]; then
    source .venv/bin/activate
elif [ -d "venv" ]; then
    source venv/bin/activate
fi

mkdir -p assets locales
rm -rf build dist

pyinstaller launcher.spec

echo "=== Compilation terminée ! Application disponible dans dist/MELODI Launcher.app ==="
