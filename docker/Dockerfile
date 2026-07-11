# 底镜像：https://github.com/gnzsnz/ib-gateway-docker（内含 IB Gateway + IBC + Xvfb）
# 本系统用 TOTP 全自动登录，不使用 VNC。
# 日常改 Python / YAML 配置：volume 挂载，只需 `docker compose restart`，无需 rebuild。
# 仅当 requirements.txt / 本 Dockerfile 变更时需要：docker compose build
ARG IB_GATEWAY_IMAGE_TAG=latest
FROM --platform=linux/amd64 ghcr.io/gnzsnz/ib-gateway:${IB_GATEWAY_IMAGE_TAG}

USER root

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

# 默认使用 Ubuntu / PyPI 官方源。国内构建可传入：
#   --build-arg APT_MIRROR=http://mirrors.aliyun.com/ubuntu
#   --build-arg PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/
ARG APT_MIRROR=
ARG PIP_INDEX_URL=

# QEMU amd64 模拟在 Apple Silicon 上可能触发 GPG 签名校验失败。
# 允许不安全仓库一次性完成安装，避免中间层占用额外磁盘空间。
RUN rm -rf /var/lib/apt/lists/* && \
    apt-get clean && \
    if [ -n "${APT_MIRROR}" ]; then \
      if [ -f /etc/apt/sources.list ]; then \
        sed -i "s|http://archive.ubuntu.com/ubuntu|${APT_MIRROR}|g" /etc/apt/sources.list && \
        sed -i "s|http://security.ubuntu.com/ubuntu|${APT_MIRROR}|g" /etc/apt/sources.list; \
      fi && \
      if [ -f /etc/apt/sources.list.d/ubuntu.sources ]; then \
        sed -i "s|http://archive.ubuntu.com/ubuntu|${APT_MIRROR}|g" /etc/apt/sources.list.d/ubuntu.sources && \
        sed -i "s|http://security.ubuntu.com/ubuntu|${APT_MIRROR}|g" /etc/apt/sources.list.d/ubuntu.sources; \
      fi; \
    fi && \
    echo 'APT::Get::AllowUnauthenticated "true";' > /etc/apt/apt.conf.d/99-qemu-workaround && \
    echo 'Acquire::AllowInsecureRepositories "true";' >> /etc/apt/apt.conf.d/99-qemu-workaround && \
    echo 'Acquire::AllowDowngradeToInsecureRepositories "true";' >> /etc/apt/apt.conf.d/99-qemu-workaround && \
    echo 'APT::Keep-Downloaded-Packages "false";' >> /etc/apt/apt.conf.d/99-qemu-workaround && \
    apt-get update -o Acquire::Retries=5 -o Acquire::http::Timeout=60 && \
    apt-get install -y --no-install-recommends \
      ca-certificates gnupg \
      python3 python3-pip python3-venv \
      curl tzdata \
      openjdk-17-jdk \
      libx11-6 libxext6 libxrender1 libxtst6 libxi6 libfreetype6 fontconfig \
    && rm /etc/apt/apt.conf.d/99-qemu-workaround \
    && apt-get clean && rm -rf /var/lib/apt/lists/*

# gnzsnz 捆绑 Zulu 在部分 Docker Desktop 层中为 0 字节；用 OpenJDK 17 兜底（Gateway 需 JFXPanel）
RUN _zulu="/usr/local/i4j_jres/Oda-jK0QgTEmVssfllLP/17.0.16.0.101-zulu" && \
    if [ ! -s "${_zulu}/bin/java" ] 2>/dev/null || [ "$(stat -c%s "${_zulu}/bin/java" 2>/dev/null || echo 0)" -lt 1000 ]; then \
      rm -rf "${_zulu}" && \
      mkdir -p /usr/local/i4j_jres/Oda-jK0QgTEmVssfllLP && \
      ln -s /usr/lib/jvm/java-17-openjdk-amd64 "${_zulu}" && \
      touch /opt/.zulu_replaced; \
    fi

# OpenJDK 17 无 JavaFX；Gateway 需 javafx.embed.swing.JFXPanel（Gluon JavaFX SDK）
COPY docker/install-javafx.sh docker/patch-ibcstart-javafx.py /tmp/javafx/
RUN sed -i 's/\r$//' /tmp/javafx/* && chmod +x /tmp/javafx/install-javafx.sh && \
    if [ -f /opt/.zulu_replaced ]; then \
      /tmp/javafx/install-javafx.sh && \
      python3 /tmp/javafx/patch-ibcstart-javafx.py /home/ibgateway/ibc/scripts/ibcstart.sh; \
    else \
      echo "Zulu JDK OK, skip JavaFX patch"; \
    fi

WORKDIR /app

# 安装 ibkr2 Python 依赖（可选 PyPI 镜像源）
COPY requirements.txt .
RUN if [ -n "${PIP_INDEX_URL}" ]; then \
      pip3 install --no-cache-dir --break-system-packages \
        --default-timeout=120 --retries 5 \
        -i "${PIP_INDEX_URL}" -r requirements.txt; \
    else \
      pip3 install --no-cache-dir --break-system-packages \
        --default-timeout=120 --retries 5 \
        -r requirements.txt; \
    fi

# IBC + googleauth TOTP patch (kesor/ibc-totp) 实现免人工 2FA
ARG IBC_VERSION=3.23.0
ARG INSTALL_IBC_TOTP=1
COPY docker/ibc-totp/ /tmp/ibc-totp/
RUN if [ "${INSTALL_IBC_TOTP}" = "1" ]; then \
      sed -i 's/\r$//' /tmp/ibc-totp/*.sh && \
      chmod +x /tmp/ibc-totp/build.sh && \
      /tmp/ibc-totp/build.sh "${IBC_VERSION}" /home/ibgateway/ibc; \
    fi

# entrypoint 归一化 bind-mounted start.sh 的 CRLF（Windows）；start.sh 由 compose 挂载
COPY docker/entrypoint.sh /entrypoint.sh
RUN sed -i 's/\r$//' /entrypoint.sh && chmod +x /entrypoint.sh

# 应用源码与配置（也可由 compose volume 覆盖，改码免 rebuild）
COPY src/ src/
COPY config/ config/

ENTRYPOINT ["/entrypoint.sh"]
