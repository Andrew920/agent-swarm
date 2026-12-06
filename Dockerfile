# One image for the board (swarm_api.py) and the LLM proxy (llm_proxy.py).
FROM python:3.13-slim
ARG KAGENT_VERSION=1.0.1
ADD --chmod=755 https://github.com/kagent-dev/kagent/releases/download/v${KAGENT_VERSION}/kagent-linux-amd64 /usr/local/bin/kagent
COPY app/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt
COPY app/ /app/
# The shared agent manual lives with the chart (it is part of every agent's prompt); the board reads it too.
COPY chart/files/manual.md /app/manual.md
ENV CODE_DIR=/app KAGENT_BIN=/usr/local/bin/kagent PYTHONUNBUFFERED=1 HOME=/tmp
WORKDIR /app
USER 1000:1000
CMD ["python", "swarm_api.py"]
