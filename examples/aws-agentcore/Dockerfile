# AgentCore Runtime needs an ARM64 image serving 0.0.0.0:8080 (/invocations, /ping): https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-http-protocol-contract.html
# AgentQila is not published to PyPI yet. Build a wheel of YOUR checkout for this image's platform first:
#   (cd python && maturin build --release --target aarch64-unknown-linux-gnu --zig)   # writes python/target/wheels/*.whl; copy it to ./wheels/
# Nothing here is built or pushed by the demos. See README.md ("not executed by us").
FROM --platform=linux/arm64 python:3.12-slim
WORKDIR /app
RUN useradd --create-home agent
COPY requirements.txt .
COPY wheels/ /wheels/
RUN pip install --no-cache-dir /wheels/context_compiler*.whl -r requirements.txt
COPY agent.py .
USER agent
EXPOSE 8080
CMD ["python", "agent.py"]
