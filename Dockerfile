FROM python:3.12-slim

# Security: run as non-root user
RUN groupadd -r botuser && useradd -r -g botuser botuser

# Force Python stdout/stderr to be unbuffered so docker logs shows output immediately
ENV PYTHONUNBUFFERED=1

WORKDIR /app

# Install dependencies first (cached layer)
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy application code
COPY src/ ./src/
COPY scripts/ ./scripts/

# Never run as root
USER botuser

# Health check
HEALTHCHECK --interval=30s --timeout=10s --start-period=10s --retries=3 \
    CMD python scripts/health_check.py

# Entry point
CMD ["python", "-m", "src.main"]
