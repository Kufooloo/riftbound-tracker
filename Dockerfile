FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app

COPY pyproject.toml README.md ./
COPY src ./src
COPY db ./db
RUN pip install --no-cache-dir ".[dashboard]"

RUN useradd --create-home --uid 1000 rbt
USER rbt

CMD ["rbt", "schedule"]
