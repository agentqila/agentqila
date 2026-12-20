FROM python:3.12-slim

# Install system dependencies for Rust and build tools
RUN apt-get update && apt-get install -y \
    curl \
    build-essential \
    pkg-config \
    libpq-dev \
    && rm -rf /var/lib/apt/lists/*

# Install Rust
RUN curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y --default-toolchain stable
ENV PATH="/root/.cargo/bin:${PATH}"

WORKDIR /app

# Copy the full repo (build context is repo root)
COPY . .

# Build and install agentqila Python package with dashboard extras
RUN pip install --no-cache-dir maturin && \
    cd python && \
    maturin develop --release

# Install dashboard dependencies
RUN pip install --no-cache-dir \
    "fastapi>=0.110" \
    "uvicorn[standard]>=0.29" \
    "psycopg[binary]>=3.1" \
    "psycopg-pool>=3.1"

EXPOSE 8741

HEALTHCHECK --interval=10s --timeout=5s --retries=5 \
    CMD curl -f http://localhost:8741/api/ws-clients || exit 1

CMD ["cc-dashboard", "--host", "0.0.0.0", "--port", "8741"]
