FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
ENV DATA_DIR=/app/data

RUN useradd --uid 10001 --create-home bot \
    && install -d -o bot -g bot /app/data
WORKDIR /opt/store-deals
COPY --chown=bot:bot app/ ./app/
COPY --chown=bot:bot bot.py ./

USER bot
EXPOSE 8080
CMD ["python", "bot.py"]
