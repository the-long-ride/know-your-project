FROM python:3.12-slim

WORKDIR /app
RUN pip install --no-cache-dir uv \
    && useradd --create-home --uid 1000 appuser

COPY --chown=appuser:appuser . .
# Optional extras, e.g. `--build-arg KYP_EXTRAS=documents` for Excel, PDF and image
# conversion. The documents extra pulls Docling and with it torch, several GB.
ARG KYP_EXTRAS=""
RUN uv sync --no-dev --frozen ${KYP_EXTRAS:+--extra ${KYP_EXTRAS}} \
    && mkdir -p /app/data && chown appuser:appuser /app/data

USER appuser

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["uv", "run", "python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3)"]

# Settings live in /app/data/state.db (edit them at http://localhost:8000/ui);
# only KYP_ADMIN_USERNAME / KYP_ADMIN_PASSWORD come from the environment.
CMD ["uv", "run", "kyp", "--data-dir", "/app/data", "serve", "--host", "0.0.0.0"]
