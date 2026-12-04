FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DB_PATH=/app/data/strely.db

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY web ./web
COPY tools ./tools

RUN chmod -R a+rX /app/app /app/web /app/tools \
    && useradd --create-home --uid 1000 strely \
    && mkdir -p /app/data \
    && chown strely /app/data
USER strely
# Проверяем, что пользователь контейнера может загрузить оба процесса.
RUN python -c "from app import server, worker"

EXPOSE 8090
# WEB_WORKERS в .env — сколько процессов сайта (по числу ядер сервера: nproc); по умолчанию 2
CMD ["sh", "-c", "exec uvicorn app.server:app --host 0.0.0.0 --port 8090 --workers ${WEB_WORKERS:-2} --proxy-headers --forwarded-allow-ips '*'"]
