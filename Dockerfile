# Personal Flagsmith agents: the web app and all agents. Flagsmith's MCP server runs next to it (docker-compose.yml).
FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY assistant/ assistant/
COPY team.toml config.example.toml ./
ENV ASSISTANT_DB=/app/data/assistant.db PYTHONUNBUFFERED=1
VOLUME /app/data
EXPOSE 8800
CMD ["uvicorn", "assistant.server:app", "--host", "0.0.0.0", "--port", "8800"]
