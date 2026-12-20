# The Copilot Studio webhook endpoint (serve.py, WSGI) behind your HTTPS ingress.
# AgentQila is not published to PyPI yet. Build a wheel of YOUR checkout for this image's platform first:
#   (cd python && maturin build --release --target x86_64-unknown-linux-gnu --zig)   # writes python/target/wheels/*.whl; copy it to ./wheels/
# Nothing here is built or pushed by the demos. See README.md ("not executed by us").
FROM python:3.12-slim
WORKDIR /app
RUN useradd --create-home agent
COPY requirements.txt .
COPY wheels/ /wheels/
RUN pip install --no-cache-dir /wheels/context_compiler*.whl -r requirements.txt
COPY serve.py .
USER agent
EXPOSE 8080
CMD ["gunicorn", "--bind", "0.0.0.0:8080", "--workers", "2", "serve:app"]
