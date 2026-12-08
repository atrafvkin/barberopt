FROM python:3.12-slim-bookworm

WORKDIR /app
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    PYTHONUNBUFFERED=1 \
    UV_PYTHON_DOWNLOADS=never

COPY pyproject.toml uv.lock ./
COPY src ./src

RUN pip install --no-cache-dir uv==0.11.4 \
    && uv sync --locked --no-dev --no-editable \
    && /app/.venv/bin/playwright install --with-deps chromium \
    && groupadd --gid 10001 barberopt \
    && useradd --create-home --uid 10001 --gid 10001 barberopt

USER 10001:10001
CMD ["/app/.venv/bin/python", "-m", "barberopt.integrations.dikidi_control", "--help"]
