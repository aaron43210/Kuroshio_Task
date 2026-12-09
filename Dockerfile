# One image for the Python services (ingest, tools-api); docker-compose picks the command.
FROM python:3.11-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY config config
COPY sql sql
COPY services/__init__.py services/__init__.py
COPY services/shared services/shared
COPY services/ingest services/ingest
COPY services/tools_api services/tools_api
COPY eval eval
COPY tests tests
COPY pytest.ini .
# Run as a normal user, never root
RUN useradd --create-home app && mkdir -p /app/data && chown -R app /app/data
USER app
