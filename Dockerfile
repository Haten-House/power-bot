# Запуск бота на власному сервері (запасний варіант до GitHub Actions). Див. README, розділ 3.
FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 \
    TZ=Europe/Kyiv \
    DB_PATH=/app/state/bot.db
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY *.py .
# база й незавершені діалоги — у томі, щоб пережити оновлення контейнера
VOLUME /app/state
CMD ["python", "bot.py"]
