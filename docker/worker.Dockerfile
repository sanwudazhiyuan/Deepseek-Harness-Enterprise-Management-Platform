# Background worker: archive, quota rollover, and alert jobs.
#
# Unlike platform-api and llm-gateway it mounts the host data directory (read
# only where the worker only reads, writable for the archive destination) and
# joins only the platform network: the worker never talks to an instance.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# The package list in pyproject.toml includes worker*, so one install covers
# platform_core, platform_api (for the quota service), and the worker itself.
COPY pyproject.toml ./
COPY platform_core platform_core
COPY platform_api platform_api
COPY worker worker
# PyPI is slow from this build network; the mirror serves the same packages.
# Override on a host with fast direct PyPI access.
ARG PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple
RUN pip install --no-cache-dir --index-url "$PIP_INDEX_URL" .

CMD ["python", "-m", "worker.main"]