FROM python:3.12-slim
WORKDIR /app
COPY requirements-studio.lock ./
RUN pip install --no-cache-dir -r requirements-studio.lock
COPY agentfabric ./agentfabric
COPY examples ./examples
ENV PYTHONPATH=/app PYTHONUNBUFFERED=1 AGENTFABRIC_DATA_DIR=/data
RUN useradd --create-home --uid 10001 app && mkdir -p /data /keys && chown app /data /keys
USER app
EXPOSE 8787
CMD ["python", "-m", "agentfabric.studio", "serve", "--host", "0.0.0.0", "--port", "8787"]
