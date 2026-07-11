#!/usr/bin/env python3
"""Inject JavaFX module-path into ibcstart.sh java invocations."""
from __future__ import annotations

import sys
from pathlib import Path

IBCSTART = Path(sys.argv[1] if len(sys.argv) > 1 else "/home/ibgateway/ibc/scripts/ibcstart.sh")
JFX_HOME = Path(sys.argv[2] if len(sys.argv) > 2 else "/opt/javafx-17")
MARKER = "/opt/javafx-17"

if not IBCSTART.is_file():
    raise SystemExit(0)
if not (JFX_HOME / "lib" / "javafx.swing.jar").is_file():
    print(f"patch-ibcstart-javafx: skip, missing {JFX_HOME}/lib", file=sys.stderr)
    raise SystemExit(0)

text = IBCSTART.read_text(encoding="utf-8")
if MARKER in text:
    print("patch-ibcstart-javafx: already patched")
    raise SystemExit(0)

fxopts = (
    f'--module-path {JFX_HOME}/lib '
    "--add-modules javafx.swing,javafx.controls,javafx.graphics,javafx.web,javafx.media "
)

# echo line and all env DISPLAY ... java launches
text = text.replace(
    '"$java_path/java" $moduleAccess',
    f'"$java_path/java" {fxopts}$moduleAccess',
)
text = text.replace(
    'env DISPLAY="${DISPLAY:-:1}" "$java_path/java" $moduleAccess',
    f'env DISPLAY="${{DISPLAY:-:1}}" "$java_path/java" {fxopts}$moduleAccess',
)

IBCSTART.write_text(text, encoding="utf-8")
print("patch-ibcstart-javafx: patched", IBCSTART)
