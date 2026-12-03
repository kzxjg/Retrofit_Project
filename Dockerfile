# The Django API. The React page is not in here: build it separately (see DEPLOY.md).
#
#   docker build -t retrofit-api .
#   docker run --env-file prod.env -p 8000:8000 retrofit-api

FROM python:3.15-slim@sha256:65a65fc7b30b06cb6df4930fd4650697cb23f4c2698ab81fc87e4b031bc36928

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --require-hashes -r requirements.txt

COPY manage.py gunicorn.conf.py ./
COPY config ./config
COPY app ./app

# Never run as root inside the container.
RUN useradd --system --uid 10001 --no-create-home app
USER app

# Safe production defaults; anything here can be overridden with --env-file.
# DJANGO_IN_CONTAINER makes settings refuse DJANGO_DEBUG=1 here, on any host.
ENV DJANGO_DEBUG=0 \
    DJANGO_IN_CONTAINER=1

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=4)"]

CMD ["gunicorn", "config.wsgi"]
