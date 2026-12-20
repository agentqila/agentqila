# Cloud Run / Agent Runtime container: serves $PORT (8080 by default). Cloud Run runs linux/amd64.
# AgentQila is not published to PyPI yet. Build a wheel of YOUR checkout for this image's platform first:
#   (cd python && maturin build --release --target x86_64-unknown-linux-gnu --zig)   # writes python/target/wheels/*.whl; copy it to ./wheels/
# Nothing here is built or pushed by the demos. See README.md ("not executed by us").
FROM python:3.12-slim
WORKDIR /app
RUN useradd --create-home agent
COPY requirements.txt .
COPY wheels/ /wheels/
RUN pip install --no-cache-dir /wheels/context_compiler*.whl -r requirements.txt
COPY main.py .
USER agent
ENV PORT=8080
CMD ["python", "main.py"]
