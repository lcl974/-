# 算法服务镜像（Linux 版二进制）
#
# 前提：algorithm/ 目录里已放入 Linux 编译产物（从 Release 附件 algorithm-linux.tar.gz 解压）：
#   algorithm/solverbox_entry.bin        可执行文件
#   algorithm/solverbox_entry.dist/      运行时依赖目录
#
# 构建：docker build -t omniroute-algorithm:1.0 ./algorithm
#
# ⚠️ 基础镜像必须是 glibc ≥ 2.39（Ubuntu 24.04 / Debian 13+）。
#    Nuitka 产物在 Ubuntu 24.04 上编译，用 Debian 12（glibc 2.36）会报
#    "GLIBC_2.38 not found"。已验证：ubuntu:24.04 ✅ / python:3.11-slim ❌
FROM ubuntu:24.04

ENV TZ=Asia/Shanghai \
    DEBIAN_FRONTEND=noninteractive

# 时区 + 运行时依赖
#   curl    健康检查用
#   libaio1 Oracle thick 模式需要（Oracle 11g 必须 thick）
#   libgomp1 OpenMP（数值库用）
RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates \
        curl \
        tzdata \
        libaio1t64 \
        libgomp1 \
    && ln -sf /usr/share/zoneinfo/$TZ /etc/localtime \
    && echo $TZ > /etc/timezone \
    && ln -sf /usr/lib/x86_64-linux-gnu/libaio.so.1t64 /usr/lib/x86_64-linux-gnu/libaio.so.1 \
    && rm -rf /var/lib/apt/lists/*

# ── Oracle Instant Client（11g 必须 thick 模式）──
ARG IC_HOME=/opt/oracle/instantclient_19_19
ENV OMNIROUTE_OMNI_LIB_DIR=${IC_HOME} \
    SOLVERBOX_ORACLE_LIB_DIR=${IC_HOME}

RUN apt-get update && apt-get install -y --no-install-recommends unzip \
    && curl -fsSL --retry 3 --max-time 300 \
        https://download.oracle.com/otn_software/linux/instantclient/1919000/instantclient-basic-linux.x64-19.19.0.0.0dbru.zip \
        -o /tmp/ic.zip \
    && mkdir -p /opt/oracle \
    && unzip -q /tmp/ic.zip -d /opt/oracle \
    && rm -f /tmp/ic.zip \
    && rm -rf /var/lib/apt/lists/* \
    && echo "${IC_HOME}" > /etc/ld.so.conf.d/oracle-instantclient.conf \
    && ldconfig

WORKDIR /app

# ── 主程序（Linux 二进制 + 依赖目录）──
# ⚠️ 必须把 .bin 留在 dist 目录里：Nuitka standalone 按「可执行文件自身所在目录」
#    查找 .so 和模块，把 .bin 单独 COPY 到 /app 会报
#    "libexpat.so.1: cannot open shared object file"。
COPY solverbox_entry.dist/ /app/solverbox_entry.dist/
RUN chmod +x /app/solverbox_entry.dist/solverbox_entry.bin \
    && chmod +x /app/solverbox_entry.dist/pulp/solverdir/cbc/linux/i64/cbc

# 运行时目录（台账、日志）
RUN mkdir -p /app/runtime
VOLUME ["/app/runtime"]

# ⚠️ JIUYU_CBC_PATH 必须设：Nuitka 编译后 pulp 自动推断的 CBC 路径会失效
#    （文件在、可执行，但 available() 恒 False）。这是 Linux 部署的硬要求。
ENV SOLVERBOX_PORT=8801 \
    SOLVERBOX_HOME=/app/runtime \
    SOLVERBOX_HOST=0.0.0.0 \
    JIUYU_CBC_PATH=/app/solverbox_entry.dist/pulp/solverdir/cbc/linux/i64/cbc

EXPOSE 8801

HEALTHCHECK --interval=15s --timeout=5s --start-period=25s --retries=5 \
    CMD curl -fsS http://127.0.0.1:8801/v1/health || exit 1

ENTRYPOINT ["/app/solverbox_entry.dist/solverbox_entry.bin"]
