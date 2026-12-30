FROM python:3.13-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 CUE_LITE_DATA=/data
WORKDIR /app
COPY pyproject.toml README.md ./
COPY cue_lite ./cue_lite
RUN pip install --no-cache-dir . \
    && useradd --uid 10001 --create-home cuelite \
    && mkdir -p /data && chown cuelite:cuelite /data
USER cuelite
VOLUME /data
EXPOSE 8766
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8766/healthz', timeout=3)"
CMD ["cue-lite", "serve", "--host", "0.0.0.0", "--port", "8766"]
