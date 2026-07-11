#!/bin/bash
# OpenJDK 17 无 JavaFX；Gateway 10.46 需要 javafx.embed.swing.JFXPanel。
set -euo pipefail

JFX_HOME="${JFX_HOME:-/opt/javafx-17}"
JFX_VERSION="${JFX_VERSION:-17.0.14}"
JFX_ZIP="openjfx-${JFX_VERSION}_linux-x64_bin-sdk.zip"
JFX_URL="https://download2.gluonhq.com/openjfx/${JFX_VERSION}/${JFX_ZIP}"

if [ -f "${JFX_HOME}/lib/javafx.swing.jar" ]; then
  exit 0
fi

apt-get update -qq
apt-get install -y --no-install-recommends curl unzip ca-certificates
rm -rf /var/lib/apt/lists/*

tmpdir="$(mktemp -d)"
trap 'rm -rf "$tmpdir"' EXIT
curl -fsSL "${JFX_URL}" -o "${tmpdir}/${JFX_ZIP}"
unzip -q "${tmpdir}/${JFX_ZIP}" -d "${tmpdir}"
rm -rf "${JFX_HOME}"
mv "${tmpdir}/javafx-sdk-${JFX_VERSION}" "${JFX_HOME}"
echo "JavaFX SDK installed at ${JFX_HOME}"
