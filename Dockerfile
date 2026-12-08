FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends iputils-ping \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml ./
COPY svitlo ./svitlo
RUN pip install --no-cache-dir .

ENV PYTHONUNBUFFERED=1 \
    STATE_FILE=/data/state.json
VOLUME /data

CMD ["python", "-m", "svitlo"]
