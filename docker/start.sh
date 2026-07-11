#!/bin/bash
# 1) 启动 IB Gateway（IBC + TOTP 自动登录）  2) 启动 ibkr2 交易应用
# start.sh 通过 compose bind mount：改后 restart 即可，无需 rebuild。
set -e

cd /app
mkdir -p /app/data /app/logs

# ── 加载 .env ──────────────────────────────────────────────────────────────
_ENV_FILE=""
if [ -f /app/.env ]; then
  _ENV_FILE=/app/.env
elif [ -f /app/.env.host ]; then
  _ENV_FILE=/app/.env.host
fi

if [ -n "$_ENV_FILE" ]; then
  # 清除可能被 compose 注入的旧值，让 .env 做唯一来源
  unset IBKR_USER IBKR_PASS IBKR_ACCOUNT IBKR_2FA_DEVICE TWS_TOTP_SECRET 2>/dev/null || true
  unset READ_ONLY_API TWS_ACCEPT_INCOMING EXISTING_SESSION_DETECTED_ACTION 2>/dev/null || true
  unset RELOGIN_AFTER_TWOFA_TIMEOUT TWOFA_TIMEOUT_ACTION 2>/dev/null || true
  unset TWS_USERID TWS_PASSWORD TRADING_MODE 2>/dev/null || true

  _env_runtime_tmp="/tmp/ibkr2.env"
  tr -d '\r' < "$_ENV_FILE" > "$_env_runtime_tmp"
  export _ENV_PARSE_FILE="$_env_runtime_tmp"
  eval "$(python3 - <<'PY'
import os, shlex
from io import StringIO
from dotenv import dotenv_values

p = os.environ["_ENV_PARSE_FILE"]
if not os.path.isfile(p):
    raise SystemExit(0)
raw = open(p, "r", encoding="utf-8-sig").read()
for key, val in dotenv_values(stream=StringIO(raw)).items():
    if val is None:
        continue
    s = str(val).strip()
    if not s:
        continue
    print(f"export {key}={shlex.quote(s)}")
PY
)"
  unset _ENV_PARSE_FILE
fi

# ── 时区 ───────────────────────────────────────────────────────────────────
export TIME_ZONE="${TIME_ZONE:-${TZ:-America/New_York}}"
export TZ="${TZ:-$TIME_ZONE}"

# 更新 IB Gateway jts.ini 时区（避免 Gateway 时间偏差）
_jts="/home/ibgateway/Jts/jts.ini"
if [ -f "$_jts" ] && [ -n "${TIME_ZONE}" ]; then
  if grep -q '^TimeZone=' "$_jts" 2>/dev/null; then
    _cur="$(grep '^TimeZone=' "$_jts" | head -1 | cut -d= -f2-)"
    if [ "$_cur" != "$TIME_ZONE" ]; then
      sed -i.bak "s|^TimeZone=.*|TimeZone=${TIME_ZONE}|" "$_jts" && \
        echo "start.sh: 已更新 jts.ini TimeZone: ${_cur} -> ${TIME_ZONE}"
    fi
  fi
fi

# ── 映射 IBKR_* 到 IBC 期望的环境变量 ─────────────────────────────────────
export TWS_USERID="${IBKR_USER}"
export TWS_PASSWORD="${IBKR_PASS}"
# 兼容别名：IBKR_MODE 等价 TRADING_MODE（旧项目 .env 习惯）
export TRADING_MODE="${TRADING_MODE:-${IBKR_MODE:-paper}}"
export TWS_TOTP_SECRET="${TWS_TOTP_SECRET:-}"
# 常见误操作：激活码粘贴了两遍 → TOTP 永远错误（incorrect security code）
if [ -n "${TWS_TOTP_SECRET}" ]; then
  _totp_len=${#TWS_TOTP_SECRET}
  if [ $((_totp_len % 2)) -eq 0 ] && [ "$_totp_len" -ge 32 ]; then
    _totp_half=$((_totp_len / 2))
    if [ "${TWS_TOTP_SECRET:0:_totp_half}" = "${TWS_TOTP_SECRET:_totp_half}" ]; then
      TWS_TOTP_SECRET="${TWS_TOTP_SECRET:0:_totp_half}"
      echo "WARN: TWS_TOTP_SECRET 疑似重复粘贴，已自动截为单份（长度 ${_totp_half}）"
    fi
  fi
  unset _totp_len _totp_half
fi
# 多 2FA 设备时必须指定名称（与 Gateway 列表完全一致）；TOTP 默认选移动验证器
if [ -n "${TWS_TOTP_SECRET}" ] && [ -z "${IBKR_2FA_DEVICE:-}" ]; then
  IBKR_2FA_DEVICE="Mobile Authenticator app"
  echo "start.sh: 已默认 IBKR_2FA_DEVICE=\"${IBKR_2FA_DEVICE}\"（多设备账户 TOTP 自动选路）"
fi
export IBKR_2FA_DEVICE="${IBKR_2FA_DEVICE:-}"
export TWOFA_DEVICE="${IBKR_2FA_DEVICE}"
export READ_ONLY_API="${READ_ONLY_API:-no}"
export TWS_ACCEPT_INCOMING="${TWS_ACCEPT_INCOMING:-accept}"
export EXISTING_SESSION_DETECTED_ACTION="${EXISTING_SESSION_DETECTED_ACTION:-primaryoverride}"
export RELOGIN_AFTER_TWOFA_TIMEOUT="${RELOGIN_AFTER_TWOFA_TIMEOUT:-yes}"
export TWOFA_TIMEOUT="${TWOFA_TIMEOUT:-180}"
export TWOFA_TIMEOUT_ACTION="${TWOFA_TIMEOUT_ACTION:-restart}"
# 不使用 VNC：TOTP 全自动登录，空密码使 gnzsnz 底镜像不启动 x11vnc
export VNC_SERVER_PASSWORD=""

if [ -z "${TWS_USERID}" ] || [ -z "${TWS_PASSWORD}" ]; then
  echo "WARN: IBKR_USER 或 IBKR_PASS 为空，IBC 无法自动登录。"
fi

# paper=4002 / live=4001
if [ "${TRADING_MODE}" = "paper" ]; then
  _IBKR_API_PORT=4002
else
  _IBKR_API_PORT=4001
fi

# 凭据 + TOTP 齐全时视为全自动登录
_is_auto_ibkr_login() {
  [ -n "${TWS_USERID}" ] && [ -n "${TWS_PASSWORD}" ] && [ -n "${TWS_TOTP_SECRET}" ]
}

# IBKR_GATEWAY_WAIT_SECS：阻塞等待 API 端口的最长秒数
wait_ibkr_port() {
  local port=$1
  local max_secs=${2:-120}
  local interval=${3:-2}
  local elapsed=0

  if [ "$max_secs" -le 0 ]; then
    echo "自动登录已配置：跳过 API 端口阻塞等待（Gateway 后台登录，交易端将自动重连）。"
    return 0
  fi

  echo "等待 IB Gateway API 127.0.0.1:${port}（最长 ${max_secs}s，间隔 ${interval}s）..."
  while ! (echo >/dev/tcp/127.0.0.1/"$port") 2>/dev/null; do
    sleep "$interval"
    elapsed=$((elapsed + interval))
    if [ "$elapsed" -ge "$max_secs" ]; then
      echo "WARN: 端口 ${port} ${max_secs}s 后仍未开放，继续启动应用"
      break
    fi
  done
  if (echo >/dev/tcp/127.0.0.1/"$port") 2>/dev/null; then
    echo "IB Gateway API 端口 ${port} 已就绪。"
  fi
}

_resolve_gateway_wait_secs() {
  if [ -n "${IBKR_GATEWAY_WAIT_SECS+x}" ] && [ -n "${IBKR_GATEWAY_WAIT_SECS}" ]; then
    echo "${IBKR_GATEWAY_WAIT_SECS}"
    return
  fi
  if _is_auto_ibkr_login; then
    echo 180
  elif [ "$_gw_already_running" = true ]; then
    echo 30
  else
    echo 120
  fi
}

# ── 清除 Gateway 缓存（可选）──────────────────────────────────────────────
if [ "${IBKR_CLEAR_GATEWAY_CACHE:-0}" = "1" ] && [ "$(id -u)" = "0" ]; then
  echo "IBKR_CLEAR_GATEWAY_CACHE=1：清除 Gateway 缓存..."
  pkill -f "java.*ibc" 2>/dev/null || true
  pkill -f "java.*ibgateway" 2>/dev/null || true
  sleep 2
  rm -f /home/ibgateway/ibc/config.ini 2>/dev/null || true
  rm -f /home/ibgateway/Jts/jts.ini 2>/dev/null || true
fi

# ── 启动 IB Gateway ────────────────────────────────────────────────────────
_gw_already_running=false
if pgrep -f "java.*ibc" >/dev/null 2>&1 || pgrep -f "java.*ibgateway" >/dev/null 2>&1; then
  echo "IB Gateway 已在运行，跳过启动。"
  _gw_already_running=true
fi

# 捆绑 JRE 为 0 字节时 IBC 无法启动 Gateway（logs 表现为 connection refused）
_bundled_java="/usr/local/i4j_jres/Oda-jK0QgTEmVssfllLP/17.0.16.0.101-zulu/bin/java"
_zulu_dir="/usr/local/i4j_jres/Oda-jK0QgTEmVssfllLP/17.0.16.0.101-zulu"
if { [ ! -e "${_bundled_java}" ] || [ ! -s "${_bundled_java}" ]; } && [ -d /usr/lib/jvm/java-17-openjdk-amd64 ]; then
  rm -rf "${_zulu_dir}"
  mkdir -p /usr/local/i4j_jres/Oda-jK0QgTEmVssfllLP
  ln -s /usr/lib/jvm/java-17-openjdk-amd64 "${_zulu_dir}"
  echo "start.sh: 已用 OpenJDK 17 替换损坏的 Zulu JRE（需配套 JavaFX）"
fi

# inst_jre.cfg 记录了 /tmp/setup/... 路径，容器重启后 /tmp 被清导致 IBC 找不到 Java
_inst_jre_cfg="/home/ibgateway/Jts/ibgateway/10.48.1c/.install4j/inst_jre.cfg"
if [ -f "$_inst_jre_cfg" ]; then
  _cur_jre=$(tr -d '\n' < "$_inst_jre_cfg")
  if [ ! -e "${_cur_jre}/bin/java" ]; then
    echo "${_zulu_dir}" > "$_inst_jre_cfg"
    echo "start.sh: 已修正 inst_jre.cfg: ${_cur_jre} → ${_zulu_dir}"
  fi
fi

# IBC 子进程必须带 DISPLAY（否则 exit 1107）
export DISPLAY="${DISPLAY:-:1}"
_IBCSTART=/home/ibgateway/ibc/scripts/ibcstart.sh
if [ -f "$_IBCSTART" ] && ! grep -q 'export DISPLAY=' "$_IBCSTART"; then
  sed -i '2a export DISPLAY=${DISPLAY:-:1}' "$_IBCSTART"
fi
if [ -f "$_IBCSTART" ] && grep -q '2>/dev/null' "$_IBCSTART"; then
  sed -i 's| 2>/dev/null ||g' "$_IBCSTART"
fi
# OpenJDK 无 JavaFX → Gateway 无法弹出登录框（launcher.log: NoClassDefFoundError JFXPanel）
_JFX_INSTALL="/app/docker/install-javafx.sh"
_JFX_PATCH="/app/docker/patch-ibcstart-javafx.py"
if [ ! -f /opt/javafx-17/lib/javafx.swing.jar ] && [ -f "$_JFX_INSTALL" ]; then
  _jfx_runtime="/tmp/install-javafx-runtime.sh"
  tr -d '\r' < "$_JFX_INSTALL" > "$_jfx_runtime"
  chmod +x "$_jfx_runtime"
  sudo "$_jfx_runtime"
fi
if [ -f /opt/javafx-17/lib/javafx.swing.jar ] && [ -f "$_JFX_PATCH" ]; then
  python3 "$_JFX_PATCH" "$_IBCSTART" /opt/javafx-17
fi
_ibc_ini=/home/ibgateway/ibc/config.ini
if [ -f "$_ibc_ini" ] && grep -q '^LoginDialogDisplayTimeout=60' "$_ibc_ini"; then
  sed -i 's/^LoginDialogDisplayTimeout=60/LoginDialogDisplayTimeout=120/' "$_ibc_ini"
fi
_RUN_SH=/home/ibgateway/scripts/run.sh
if [ -f "$_RUN_SH" ]; then
  python3 - "$_RUN_SH" <<'PY'
import sys
from pathlib import Path
p = Path(sys.argv[1])
t = p.read_text(encoding="utf-8")
new = 'DISPLAY="${DISPLAY:-:1}" "${IBC_PATH}/scripts/ibcstart.sh"'
old_bad = '"DISPLAY=${DISPLAY:-:1} ${IBC_PATH}/scripts/ibcstart.sh"'
if old_bad in t:
    t = t.replace(old_bad, new)
elif new not in t:
    t = t.replace('"${IBC_PATH}/scripts/ibcstart.sh"', new)
p.write_text(t, encoding="utf-8")
PY
fi

if [ "$_gw_already_running" = false ]; then
  echo "启动 IB Gateway（IBC）..."
  echo "  TRADING_MODE=${TRADING_MODE}  TWS_USERID=${TWS_USERID}  TZ=${TIME_ZONE}"
  if [ -n "${TWS_TOTP_SECRET}" ]; then
    echo "  TOTP=enabled  2FA_DEVICE=${TWOFA_DEVICE:-<unset>} (see logs/ibgateway-console.log)"
  fi

  _gw_launch() {
    sudo -E -u ibgateway \
      env \
      HOME=/home/ibgateway \
      DISPLAY=:1 \
      "TWS_USERID=${TWS_USERID}" \
      "TWS_PASSWORD=${TWS_PASSWORD}" \
      "TRADING_MODE=${TRADING_MODE}" \
      "TWOFA_DEVICE=${IBKR_2FA_DEVICE}" \
      "TWS_TOTP_SECRET=${TWS_TOTP_SECRET}" \
      "READ_ONLY_API=${READ_ONLY_API}" \
      "TWS_ACCEPT_INCOMING=${TWS_ACCEPT_INCOMING}" \
      "EXISTING_SESSION_DETECTED_ACTION=${EXISTING_SESSION_DETECTED_ACTION}" \
      "RELOGIN_AFTER_TWOFA_TIMEOUT=${RELOGIN_AFTER_TWOFA_TIMEOUT}" \
      "TWOFA_TIMEOUT=${TWOFA_TIMEOUT}" \
      "TWOFA_TIMEOUT_ACTION=${TWOFA_TIMEOUT_ACTION}" \
      "TIME_ZONE=${TIME_ZONE}" \
      "TZ=${TZ}" \
      "VNC_SERVER_PASSWORD=${VNC_SERVER_PASSWORD}" \
      /home/ibgateway/scripts/run.sh
  }

  # Gateway 守护循环：run.sh 退出后自动重启，每 3 次通知用户（P1-3）
  _gw_restarts=0
  _gw_daemon() {
    while true; do
      _gw_launch
      _gw_restarts=$((_gw_restarts + 1))
      echo "[$(date)] Gateway 已退出 (restart #${_gw_restarts})，10 秒后自动重启..."
      if [ $((_gw_restarts % 3)) -eq 0 ]; then
        curl -s -X POST "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
          -d "chat_id=${TELEGRAM_CHAT_ID}" \
          -d "text=⚠️ IB Gateway 已重启 ${_gw_restarts} 次（最近一次）" 2>/dev/null || true
      fi
      sleep 10
    done
  }

  # IB_GATEWAY_LOG_TO_FILE=1：把 Gateway 冗长日志写入文件，避免 docker logs 刷屏
  if [ "${IB_GATEWAY_LOG_TO_FILE:-1}" = "1" ]; then
    _gw_log=/app/logs/ibgateway-console.log
    mkdir -p /app/logs
    echo "IB Gateway 控制台输出 -> ${_gw_log}"
    (_gw_daemon) >>"${_gw_log}" 2>&1 &
  else
    _gw_daemon &
  fi

  _gw_wait="$(_resolve_gateway_wait_secs)"
  _gw_poll=2
  if _is_auto_ibkr_login; then
    _gw_poll=1
  fi
  wait_ibkr_port "${_IBKR_API_PORT}" "${_gw_wait}" "${_gw_poll}"
  if ! _is_auto_ibkr_login; then
    echo "等待 Gateway GUI 完全加载（15s）..."
    sleep 15
  fi
else
  _gw_wait="$(_resolve_gateway_wait_secs)"
  wait_ibkr_port "${_IBKR_API_PORT}" "${_gw_wait}" 2
fi

# ── 启动 ibkr2 交易应用 ──────────────────────────────────────────────────
echo "启动 ibkr2 交易机器人..."
export PYTHONPATH="/app:${PYTHONPATH}"
exec python3 -u src/main.py
