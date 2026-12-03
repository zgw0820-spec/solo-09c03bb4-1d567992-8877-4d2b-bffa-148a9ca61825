# 本地样例接入交换机（纯标准库 SNMPv2c 代理 + HTTP 故障注入控制面）
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    SNMP_PORT=161 \
    CONTROL_PORT=9090 \
    AGENT_MAX_RESPONSE_BYTES=1400

WORKDIR /app

# 代理只使用 Python 标准库，无需 pip 依赖
COPY sample_switch.py /app/sample_switch.py

EXPOSE 161/udp 9090

# 控制面健康检查
HEALTHCHECK --interval=10s --timeout=5s --start-period=3s --retries=5 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:9090/healthz', timeout=3)" || exit 1

CMD ["python", "/app/sample_switch.py"]
