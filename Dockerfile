FROM python:3.12-slim
# Java is only needed for epubcheck validation (optional but recommended).
RUN apt-get update && apt-get install -y --no-install-recommends default-jre-headless \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY rebind ./rebind
RUN pip install --no-cache-dir .
ENV REBIND_WORKROOT=/data
VOLUME /data
EXPOSE 8000
CMD ["rebind", "serve", "--host", "0.0.0.0", "--port", "8000"]
