#!/bin/bash
# Build IBC with kesor/ibc-totp patch and install into gnzsnz IB Gateway layout.
# Usage: build.sh <IBC_VERSION> <IBC_INSTALL_DIR>
set -euo pipefail

IBC_VERSION="${1:?IBC version required, e.g. 3.23.0}"
IBC_DIR="${2:?IBC install dir required, e.g. /home/ibgateway/ibc}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PATCH_URL="https://raw.githubusercontent.com/kesor/ibc-totp/master/ibc-patches/ibc-patch-totp.patch"
GOOGLEAUTH_VERSION="1.5.0"
GOOGLEAUTH_URL="https://repo1.maven.org/maven2/com/warrenstrange/googleauth/${GOOGLEAUTH_VERSION}/googleauth-${GOOGLEAUTH_VERSION}.jar"
IBGW_JTS_ROOT="${IBGW_JTS_ROOT:-/home/ibgateway/Jts}"

_find_gateway_jars() {
  local jars_dir=""
  shopt -s nullglob
  for d in "${IBGW_JTS_ROOT}/ibgateway/"*/jars; do
    if [ -d "$d" ] && compgen -G "$d/*.jar" >/dev/null; then
      jars_dir="$d"
      break
    fi
  done
  shopt -u nullglob
  if [ -z "$jars_dir" ]; then
    echo "ibc-totp: Gateway jars not found under ${IBGW_JTS_ROOT}/ibgateway/*/jars" >&2
    exit 1
  fi
  printf '%s' "$jars_dir"
}

echo "ibc-totp: building IBC ${IBC_VERSION} for ${IBC_DIR}"

export DEBIAN_FRONTEND=noninteractive
apt-get update -y
apt-get install -y --no-install-recommends ant git openjdk-17-jdk-headless curl ca-certificates python3
rm -rf /var/lib/apt/lists/*

WORKDIR="$(mktemp -d)"
trap 'rm -rf "$WORKDIR"' EXIT

cd "$WORKDIR"
if ! git clone --depth 1 --branch "${IBC_VERSION}" https://github.com/IbcAlpha/IBC.git 2>/dev/null; then
  git clone --depth 1 https://github.com/IbcAlpha/IBC.git
  cd IBC
  git checkout "${IBC_VERSION}"
else
  cd IBC
fi

curl -fsSL "${PATCH_URL}" -o /tmp/ibc-patch-totp.patch
git apply --whitespace=nowarn /tmp/ibc-patch-totp.patch
# 仅英文 Gateway UI — 不应用中文标签补丁（apply-zh-labels.py）

mkdir -p lib
curl -fsSL "${GOOGLEAUTH_URL}" -o "lib/googleauth-${GOOGLEAUTH_VERSION}.jar"

export IBC_BIN="$(_find_gateway_jars)"
_jar_count="$(find "${IBC_BIN}" -maxdepth 1 -name '*.jar' | wc -l | tr -d ' ')"
echo "ibc-totp: IBC_BIN=${IBC_BIN}, jars=${_jar_count}"

export JAVA_HOME="${JAVA_HOME:-/usr/lib/jvm/java-17-openjdk-amd64}"
if [ ! -x "${JAVA_HOME}/bin/javac" ] && command -v java >/dev/null 2>&1; then
  _java_bin="$(readlink -f "$(command -v java)")"
  JAVA_HOME="$(dirname "$(dirname "$_java_bin")")"
  export JAVA_HOME
fi

ant -q jar
test -f resources/IBC.jar

mkdir -p "${IBC_DIR}/lib"
cp -f resources/IBC.jar "${IBC_DIR}/IBC.jar"
cp -f "lib/googleauth-${GOOGLEAUTH_VERSION}.jar" "${IBC_DIR}/lib/"

IBCSTART="${IBC_DIR}/scripts/ibcstart.sh"
if [ -f "$IBCSTART" ] && ! grep -q 'googleauth-1.5.0.jar' "$IBCSTART"; then
  sed -i 's|${ibc_path}/IBC.jar"|${ibc_path}/IBC.jar:${ibc_path}/lib/googleauth-1.5.0.jar"|g' "$IBCSTART"
fi

TMPL="${IBC_DIR}/config.ini.tmpl"
if [ -f "$TMPL" ] && ! grep -q '^TwsTotpSecret=' "$TMPL"; then
  sed -i '/^SecondFactorDevice=/a TwsTotpSecret=${TWS_TOTP_SECRET}' "$TMPL"
fi

chown -R ibgateway:ibgateway "${IBC_DIR}/IBC.jar" "${IBC_DIR}/lib" 2>/dev/null || true
echo "ibc-totp: installed patched IBC.jar ($(wc -c < "${IBC_DIR}/IBC.jar") bytes)"
