# Quizify standalone: the quiz without Home Assistant.
# See standalone/README.md.
FROM python:3.13-slim

LABEL org.opencontainers.image.title="Quizify standalone" \
      org.opencontainers.image.description="Quizify party quiz without Home Assistant: TV view, phones as buzzers, auto host" \
      org.opencontainers.image.licenses="MIT"

RUN pip install --no-cache-dir aiohttp voluptuous \
 && groupadd -g 568 quizify \
 && useradd -u 568 -g 568 -M -d /data -s /usr/sbin/nologin quizify \
 && mkdir -p /data && chown 568:568 /data

WORKDIR /app
COPY custom_components ./custom_components
COPY scripts/dev_server.py scripts/dev_hooks.py scripts/signal_lab.py ./scripts/
COPY standalone ./standalone
COPY LICENSE THIRD_PARTY.md ./

ENV QUIZIFY_PORT=8080 \
    QUIZIFY_DATA_DIR=/data \
    QUIZIFY_APP_DIR=/app \
    PYTHONUNBUFFERED=1

USER 568:568
EXPOSE 8080
VOLUME ["/data"]
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s \
  CMD python -c "import urllib.request,os;urllib.request.urlopen('http://127.0.0.1:'+os.environ['QUIZIFY_PORT']+'/quizify/player',timeout=4)" || exit 1
CMD ["python", "/app/standalone/quizify_server.py"]
