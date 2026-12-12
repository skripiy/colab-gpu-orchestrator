FROM python:3.12-slim

ARG APP_UID=1000
ARG APP_GID=1000

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    COLAB_ORCH_DATA_DIR=/app/data \
    COLAB_ORCH_MODE=auto \
    COLAB_CLI_BIN=/usr/local/bin/colab \
    ORCH_PORT=8080 \
    PYTHON_KEYRING_BACKEND=keyrings.alt.file.PlaintextKeyring \
    XDG_DATA_HOME=/home/appuser/.config/xdg_data

# Системные утилиты (curl/git/ssh для google-colab-cli и диагностики)
RUN apt-get update -qq \
    && apt-get install -y --no-install-recommends curl git ca-certificates openssh-client \
    && rm -rf /var/lib/apt/lists/*

# Создаём непривилегированного пользователя (UID/GID 1000 по умолчанию)
RUN groupadd -g ${APP_GID} appuser \
    && useradd -m -u ${APP_UID} -g ${APP_GID} -s /bin/bash appuser

WORKDIR /app

# Устанавливаем Python-зависимости приложения
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r /app/requirements.txt

# Устанавливаем uv и официальный google-colab-cli с файловым keyring-бэкендом (для headless Docker)
RUN pip install --no-cache-dir uv \
    && su - appuser -c "uv tool install --with keyrings.alt google-colab-cli" \
    && ln -sf /home/appuser/.local/bin/colab /usr/local/bin/colab

# Копируем исходный код и веб-интерфейс
COPY app /app/app
COPY static /app/static

RUN mkdir -p /app/data /home/appuser/.config \
    && chown -R appuser:appuser /app /home/appuser/.config

USER appuser

EXPOSE 8080 11434 8188 8190 8195

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python3 -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"ORCH_PORT\", \"8080\")}/api/v1/health', timeout=3)" || exit 1

CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${ORCH_PORT:-8080}"]
