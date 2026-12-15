FROM python:3.14-slim

LABEL org.opencontainers.image.source="https://github.com/wladq/Steam-games-data-pipeline" 

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

RUN useradd --create-home --uid 1000 app
WORKDIR /app

# dependencies first: this layer is reused until pyproject.toml changes
COPY pyproject.toml ./
RUN python -c "import tomllib; print('\n'.join(tomllib.load(open('pyproject.toml', 'rb'))['project']['dependencies']))" > /tmp/requirements.txt \
 && pip install -r /tmp/requirements.txt

# the code, then the project itself (its dependencies are already installed)
COPY . .
RUN pip install --no-deps -e . \
 && mkdir -p logs tmp docs \
 && chown app:app /app logs tmp docs

USER app
ENTRYPOINT ["python", "main.py"]