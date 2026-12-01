FROM python:3.13-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && groupadd --gid 10001 delivery && useradd --uid 10001 --gid 10001 delivery \
    && mkdir /data && chown delivery:delivery /data
COPY delivery ./delivery
COPY telegram_delivery ./telegram_delivery
COPY *.py ./
USER delivery

USER root
CMD ["python", "render_start.py"]
