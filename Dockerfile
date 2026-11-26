FROM python:3.12-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /app
RUN useradd -m -u 10001 app
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install ".[dashboard]"
COPY dashboard ./dashboard
RUN mkdir -p /data && chown app /data
USER app
ENV COS_DB_PATH=/data/cos.db
EXPOSE 8000 8501
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import urllib.request,sys; urllib.request.urlopen('http://localhost:8000/health'); sys.exit(0)" || exit 1
CMD ["cos", "serve", "--host", "0.0.0.0", "--port", "8000"]
