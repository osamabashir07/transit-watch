# One image for the data download, the MCP server and the tests.
FROM python:3.13-slim

WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    DATA_DIR=/data MEMORY_DIR=/memory EMBEDDING_DIR=/models/bge-small-en-v1.5

# The model that turns text into vectors (67 MB). The commit is fixed, so every build gets the same files.
ADD --link https://huggingface.co/Qdrant/bge-small-en-v1.5-onnx-Q/resolve/aa8f8b060edb00e03bfdd08813a2949946c8ba55/config.json \
    https://huggingface.co/Qdrant/bge-small-en-v1.5-onnx-Q/resolve/aa8f8b060edb00e03bfdd08813a2949946c8ba55/tokenizer.json \
    https://huggingface.co/Qdrant/bge-small-en-v1.5-onnx-Q/resolve/aa8f8b060edb00e03bfdd08813a2949946c8ba55/tokenizer_config.json \
    https://huggingface.co/Qdrant/bge-small-en-v1.5-onnx-Q/resolve/aa8f8b060edb00e03bfdd08813a2949946c8ba55/special_tokens_map.json \
    https://huggingface.co/Qdrant/bge-small-en-v1.5-onnx-Q/resolve/aa8f8b060edb00e03bfdd08813a2949946c8ba55/model_optimized.onnx \
    /models/bge-small-en-v1.5/

COPY requirements.txt .
RUN pip install --no-cache-dir --disable-pip-version-check -r requirements.txt

COPY pyproject.toml ./
COPY transit_watch transit_watch
COPY tests tests
COPY eval eval

# Run as a normal user. The two folders are volumes, so they have to belong to that user.
RUN useradd --create-home app && mkdir -p /data /memory && chown app /data /memory && chmod -R a+rX /models
USER app

CMD ["python", "-m", "transit_watch.server"]
