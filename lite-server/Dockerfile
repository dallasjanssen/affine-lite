# syntax=docker/dockerfile:1
# Build from the repo root: docker build -f lite-server/Dockerfile .

FROM node:22-bookworm-slim AS web
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates \
  && rm -rf /var/lib/apt/lists/*
RUN corepack enable
WORKDIR /src
COPY . .
ENV CI=1 HUSKY=0 SELF_HOSTED=true
RUN yarn install --immutable --mode=skip-build
# skip-build also skips this generator, and the web app imports its output
RUN yarn workspace @affine/templates build
# The bundler reads a commit id, and .git is left out of the build context
RUN git init -q \
  && git -c user.name=build -c user.email=build@local commit -q --allow-empty -m build \
  && yarn affine bundle -p @affine/web \
  && find packages/frontend/apps/web/dist -name '*.map' -delete

FROM python:3.13-slim
WORKDIR /app/lite-server
COPY lite-server/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY lite-server/app.py lite-server/ai.py ./
# app.py reads the version number the apps expect from here
COPY package.json /app/package.json
COPY --from=web /src/packages/frontend/apps/web/dist /app/web
RUN useradd --system --uid 10001 lite && mkdir /data && chown lite /data
ENV LITE_WEB=/app/web LITE_DATA=/data PYTHONUNBUFFERED=1
USER lite
VOLUME /data
EXPOSE 3010
HEALTHCHECK --interval=30s --timeout=5s CMD ["python", "-c", "import urllib.request as u; u.urlopen('http://127.0.0.1:3010/api/info', timeout=4)"]
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "3010"]
