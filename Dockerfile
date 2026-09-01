# The image the Hugging Face Space runs. One container, one port, no second service.
#
# The application is server-rendered, so the "frontend" is `src/chainsight_web/templates/`
# and is served by the same process as the API. There is nothing here to split.
#
# Two things are deliberately not baked in.
#
# **No session secret.** `Settings.from_env` refuses to start without one, and an image
# carrying a default would publish the key to forge every session on it. It comes from the
# Space's secrets at run time.
#
# **No database.** The default is a SQLite file, and a container filesystem is thrown away
# on every rebuild — users, orders and predictions with it. Set `CHAINSIGHT_DATABASE` to a
# Postgres URL so the state outlives the container that happened to write it.
#
# Build with the model, which lives outside the repository because loading a `.joblib`
# executes what is inside it:
#
#   docker build \
#     --build-arg ARTEFACTS_URL=https://.../chainsight-artefacts.tar.gz \
#     --build-arg ARTEFACTS_SHA256=<the hash scripts/fetch_artefacts.py --pack printed> .
#
# Built without them the image is still a working application: every page renders and the
# admin pages say that nothing has been promoted, which is true.
FROM python:3.11-slim

ARG ARTEFACTS_URL=""
ARG ARTEFACTS_SHA256=""

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# Hugging Face runs the container as uid 1000. Creating that user here rather than running
# as root means the files the build writes are owned by the account that later reads them.
RUN useradd --create-home --uid 1000 user
USER user
ENV PATH=/home/user/.local/bin:$PATH
WORKDIR /home/user/app

# The model first, because it changes far less often than the code and a cached layer here
# saves re-downloading fifteen megabytes on every push.
COPY --chown=user:user scripts/fetch_artefacts.py ./scripts/fetch_artefacts.py
RUN python scripts/fetch_artefacts.py \
        --url "$ARTEFACTS_URL" \
        --sha256 "$ARTEFACTS_SHA256" \
        --into /home/user/app/artifacts

COPY --chown=user:user pyproject.toml README.md ./
COPY --chown=user:user src ./src
RUN pip install --user ".[web,postgres]"

# Where the running application looks for things, as absolute paths, so none of it depends
# on which directory the process happens to start in.
ENV CHAINSIGHT_HOST=0.0.0.0 \
    CHAINSIGHT_PORT=7860 \
    CHAINSIGHT_ARTEFACTS=/home/user/app/artifacts

EXPOSE 7860

CMD ["python", "-m", "chainsight_web", "serve"]
