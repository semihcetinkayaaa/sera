# SERA telefon sunucusu + operasyon paneli (server.py).
# Coolify: Build Pack = Dockerfile, Base Directory = /voice, Dockerfile Location = /Dockerfile, port 8000
FROM python:3.12-slim-bookworm

# Azure Speech SDK Linux'ta OpenSSL ve ALSA kitaplıklarını ister (ses çalınmasa da yüklenir)
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates libssl3 libasound2 \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:0.13.9 /uv /bin/uv

WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PYTHONUNBUFFERED=1 \
    PYTHONUTF8=1 \
    PATH="/app/.venv/bin:$PATH"

# Önce bağımlılıklar (kod değişince yeniden kurulmasın diye ayrı katman)
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY *.py panel.html alembic.ini ./
COPY migrations ./migrations
COPY static ./static

RUN useradd --create-home sera && mkdir -p /app/gorusmeler && chown -R sera /app
USER sera

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health')"
# Açılışta veritabanı şeması güncellenir, sonra sunucu başlar
CMD ["sh", "-c", "alembic upgrade head && python server.py"]
