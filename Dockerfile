FROM python:3.12-slim
WORKDIR /app
COPY requirements-studio.lock requirements-postgres.lock requirements-s3.lock requirements-secrets.lock ./
RUN pip install --no-cache-dir -r requirements-studio.lock -r requirements-postgres.lock -r requirements-s3.lock -r requirements-secrets.lock
COPY agentfabric ./agentfabric
COPY examples ./examples
ARG BUILD_SHA=dev
ENV PYTHONPATH=/app PYTHONUNBUFFERED=1 AGENTFABRIC_DATA_DIR=/data AGENTFABRIC_BUILD_SHA=${BUILD_SHA}
RUN useradd --create-home --uid 10001 app && mkdir -p /data /keys && chown app /data /keys
USER app
EXPOSE 8787
CMD ["python", "-m", "agentfabric.studio", "serve", "--host", "0.0.0.0", "--port", "8787"]
