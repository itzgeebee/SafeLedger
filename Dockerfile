FROM python:3.11-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/app
WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY app app
COPY alembic alembic
COPY alembic.ini .
FROM base AS test
COPY sdk/python sdk/python
COPY engine engine
COPY postgres postgres
COPY ci ci
COPY docs/*.example.json docs/
COPY contracts contracts
RUN pip install --no-cache-dir ".[dev]"
CMD ["pytest", "app/tests/"]

FROM base AS runner
COPY requirements-runtime.txt .
RUN rm -rf app/tests && pip install --no-cache-dir -c requirements-runtime.txt . && pip check
USER 10001:10001
EXPOSE 8000
CMD ["uvicorn","app.main:app","--host","0.0.0.0","--port","8000"]
