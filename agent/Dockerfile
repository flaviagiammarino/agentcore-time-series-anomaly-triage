# Use uv's ARM64 Python 3.13 base image
FROM --platform=linux/arm64 ghcr.io/astral-sh/uv:python3.13-bookworm-slim

# Set the AWS region used by the AWS SDK, which is passed as a build argument
ARG AWS_REGION
ENV AWS_REGION=${AWS_REGION} AWS_DEFAULT_REGION=${AWS_REGION}

# Set the working directory inside the container
WORKDIR /app

# Copy uv files
COPY pyproject.toml uv.lock ./

# Install dependencies
RUN uv sync --frozen --no-cache

# Copy Python modules
COPY agent.py ./

# Expose port
EXPOSE 8080

# Run application with the OpenTelemetry instrumentation, which sends the traces of the agent to CloudWatch
CMD ["uv", "run", "opentelemetry-instrument", "python", "agent.py"]