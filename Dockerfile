FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*
# Cài agy (nên ghim phiên bản nếu install.sh hỗ trợ; kiểm tra lại sau mỗi lần nâng cấp)
RUN curl -fsSL https://antigravity.google/cli/install.sh | bash
ENV PATH="/root/.local/bin:${PATH}" \
    AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1 \
    AGY_WORKDIR=/workspace PORT=8765
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY server.py .
COPY admin.html* ./
# Mount volume: /root/.gemini (token, settings) và /workspace
VOLUME ["/root/.gemini", "/workspace"]
EXPOSE 8765
HEALTHCHECK CMD curl -fs http://localhost:8765/health || exit 1
CMD ["python", "server.py"]
