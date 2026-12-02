FROM python:3.11-slim

WORKDIR /app

# Install system dependencies
# ffmpeg is required by /skill/from-video (frame extraction for Video-to-Skill)
RUN apt-get update && apt-get install -y \
    gcc \
    g++ \
    ffmpeg \
    && rm -rf /var/lib/apt/lists/*

# Copy requirements first for cache
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Bake the embedding model into the image.
#
# It used to be fetched from the Hub on first use, inside a user request. A
# cold container therefore served BM25-only results until that download
# finished, and if it failed _vector_search swallowed the error and returned
# [], so retrieval quietly lost its semantic half with nothing to show for it.
# Downloading at build time makes start-up deterministic and drops the runtime
# dependency on huggingface.co being reachable.
#
# The cache paths are ENV (not just set for this RUN) so the running process
# looks where the build wrote. Keep them in sync — if they diverge the model is
# silently re-downloaded at runtime and the original bug comes back.
ENV HF_HOME=/app/.cache/huggingface \
    SENTENCE_TRANSFORMERS_HOME=/app/.cache/sentence_transformers \
    EMBED_MODEL=sentence-transformers/all-MiniLM-L6-v2
RUN python -c "import os; from sentence_transformers import SentenceTransformer; m=os.environ['EMBED_MODEL']; print('pre-caching', m); SentenceTransformer(m); print('cached OK')"

# Copy app files
COPY . .

# Hugging Face Spaces uses port 7860
EXPOSE 7860

CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "7860"]
