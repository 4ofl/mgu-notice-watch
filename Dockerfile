FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 STATE_DB=/data/notices.sqlite3
WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && groupadd --gid 10001 watcher \
    && useradd --uid 10001 --gid watcher --no-create-home watcher \
    && install -d -o watcher -g watcher /data

COPY notice_watch ./notice_watch
USER watcher
ENTRYPOINT ["python", "-m", "notice_watch"]
CMD ["watch"]
