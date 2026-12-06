FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    WIND_VAULT_DB=/app/var/wind_vault.db \
    WIND_EPOCH_DIR=/app/var/epochs \
    PORT=8000

WORKDIR /app

COPY pyproject.toml requirements.txt README.md ./
COPY configs ./configs
COPY sample_data ./sample_data
COPY src ./src
COPY docs ./docs
COPY tests ./tests

RUN mkdir -p /app/var/epochs

EXPOSE 8000

CMD ["python3", "-m", "wind_turbine_index.server", "--bind", "0.0.0.0", "--port", "8000"]
