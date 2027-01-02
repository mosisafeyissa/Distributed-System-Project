FROM python:3.12.16-slim

WORKDIR /app
COPY libs/platform/pyproject.toml libs/platform/
COPY libs/platform/freight_platform libs/platform/freight_platform/
COPY services/escrow/requirements.txt services/escrow/
RUN pip install --no-cache-dir -r services/escrow/requirements.txt
COPY services/escrow/manage.py services/escrow/
COPY services/escrow/freight_escrow services/escrow/freight_escrow/
WORKDIR /app/services/escrow
CMD ["python", "manage.py", "platform_migrate"]
