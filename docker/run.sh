#!/bin/bash
# ibkr2 — Docker 管理脚本
# 用法（任意目录均可执行）：
#   ./docker/run.sh build    # 构建镜像（有缓存）
#   ./docker/run.sh china    # 中国环境构建（aliyun APT/PyPI 镜像）
#   ./docker/run.sh reset    # 无缓存强制重建并启动（down + rmi + build --no-cache + up -d）
#   ./docker/run.sh start    # 启动容器
#   ./docker/run.sh stop     # 停止并移除容器
#   ./docker/run.sh restart  # 重启容器
#   ./docker/run.sh logs     # 跟踪日志输出

set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
PROJECT_ROOT="$(dirname "$SCRIPT_DIR")"
COMPOSE_FILE="$SCRIPT_DIR/docker-compose.yml"
ENV_FILE="$PROJECT_ROOT/.env"
IMAGE_NAME="ibkr2-trader:local"
SERVICE_NAME="trader"

# BOT 变量支持多实例（P1-2）：BOT=bot1 ./docker/run.sh start
# 默认 data/default/ 目录 + 容器名 ibkr2-default
BOT="${BOT:-}"
if [ -n "$BOT" ]; then
    BOT_ENV_FILE="$PROJECT_ROOT/.env.${BOT}"
fi
export BOT

# 统一 compose 调用：显式 --env-file 让 ${VAR} 插值与 env_file 指向同一个 .env
# BOT 变量通过 export 传递给 docker compose（不在 .env 中）
dc() {
    local _env="--env-file $ENV_FILE"
    if [ -n "$BOT" ] && [ -f "$BOT_ENV_FILE" ]; then
        _env="--env-file $BOT_ENV_FILE"
    fi
    docker compose $_env -f "$COMPOSE_FILE" "$@"
}

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m'

_check_compose() {
    if [ ! -f "$COMPOSE_FILE" ]; then
        echo -e "${RED}错误：未找到 $COMPOSE_FILE${NC}"
        exit 1
    fi
    cd "$PROJECT_ROOT"
}

show_help() {
    echo "ibkr2 — Docker 管理脚本"
    echo
    echo "用法: $(basename "$0") <命令>"
    echo
    echo "命令:"
    echo "  build   构建镜像（有缓存）"
    echo "  china   中国环境构建：自动使用 aliyun APT/PyPI 镜像加速"
    echo "  reset   强制重建：停止容器 → 删除旧镜像 → 无缓存重建 → 后台启动"
    echo "  start   启动容器（后台运行）"
    echo "  stop    停止并移除容器"
    echo "  restart 重启容器"
    echo "  logs    跟踪容器日志输出（Ctrl+C 退出）"
    echo
    echo "中国环境也可手动指定（其他命令前 export）："
    echo "  export APT_MIRROR=http://mirrors.aliyun.com/ubuntu"
    echo "  export PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/"
    echo
    echo "登录凭据在 .env 配置：IBKR_USER / IBKR_PASS / TWS_TOTP_SECRET"
}

do_build() {
    echo -e "${BLUE}[build] 构建镜像（有缓存）...${NC}"
    _check_compose
    dc build
    echo -e "${GREEN}[build] 完成。${NC}"
}

do_china() {
    echo -e "${BLUE}[china] 使用 aliyun 镜像源构建（APT + PyPI）...${NC}"
    _check_compose
    export APT_MIRROR=http://mirrors.aliyun.com/ubuntu
    export PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/
    dc build --no-cache --pull
    echo -e "${GREEN}[china] 完成。${NC}"
}

do_reset() {
    echo -e "${YELLOW}[reset] 停止容器、删除旧镜像并无缓存重建...${NC}"
    _check_compose

    echo "  → 停止并移除容器、卷..."
    dc down --remove-orphans --volumes

    echo "  → 删除本地镜像 ${IMAGE_NAME}（若存在）..."
    docker rmi -f "$IMAGE_NAME" 2>/dev/null || true

    echo "  → --no-cache 重建（拉取最新底镜像）..."
    dc build --no-cache --pull

    echo "  → 创建并启动容器（后台）..."
    dc up -d

    echo -e "${GREEN}[reset] 完成。查看日志：$(basename "$0") logs${NC}"
}

do_start() {
    echo -e "${BLUE}[start] 启动容器...${NC}"
    _check_compose
    dc up -d
    echo -e "${GREEN}[start] 容器已在后台运行。查看日志：$(basename "$0") logs${NC}"
}

do_stop() {
    echo -e "${BLUE}[stop] 停止并移除容器...${NC}"
    _check_compose
    dc down
    echo -e "${GREEN}[stop] 完成。${NC}"
}

do_restart() {
    echo -e "${YELLOW}[restart] 重启容器...${NC}"
    _check_compose
    dc down
    dc up -d
    echo -e "${GREEN}[restart] 完成。查看日志：$(basename "$0") logs${NC}"
}

do_logs() {
    _check_compose
    echo -e "${BLUE}[logs] 跟踪 ${SERVICE_NAME} 日志（Ctrl+C 退出）...${NC}"
    dc logs -f "$SERVICE_NAME"
}

case "${1:-}" in
    build)   do_build ;;
    china)   do_china ;;
    reset)   do_reset ;;
    start)   do_start ;;
    stop)    do_stop ;;
    restart) do_restart ;;
    logs)    do_logs ;;
    help|--help|-h) show_help ;;
    *)
        if [ -n "${1:-}" ]; then
            echo -e "${RED}未知命令: $1${NC}"
            echo
        fi
        show_help
        exit 1
        ;;
esac
