# The durable worker: runs queued research runs, fires the schedule, and
# resumes interrupted runs. Deployed as a Vercel Daemon (see vercel.json), but
# any container host works: it only needs the same env vars as the web app.
FROM python:3.12-slim
WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir .
ENV PYTHONUNBUFFERED=1
CMD ["tars", "worker"]
