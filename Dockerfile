FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PORT=10000
WORKDIR /opt/tradebridge
COPY tradebridge-agents-src-*.b64 /tmp/
RUN cat /tmp/tradebridge-agents-src-*.b64 | base64 -d > /tmp/source.zip \
    && python -c "import zipfile; zipfile.ZipFile('/tmp/source.zip').extractall('/opt/source')" \
    && pip install --upgrade pip \
    && pip install /opt/source/tradebridge-agents
WORKDIR /opt/source/tradebridge-agents
EXPOSE 10000
CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-10000}"]
