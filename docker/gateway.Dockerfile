FROM python:3.12-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1
COPY pyproject.toml ./
COPY platform_core platform_core
COPY platform_api platform_api
COPY gateway gateway
# PyPI is slow from this build network; the mirror serves the same packages.
# Override on a host with fast direct PyPI access.
ARG PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple
RUN pip install --no-cache-dir --index-url "$PIP_INDEX_URL" .
EXPOSE 8000 8002
CMD ["python", "-m", "gateway.serve"]
