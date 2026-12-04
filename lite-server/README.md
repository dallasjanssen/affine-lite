# AFFiNE Lite server

A single-user server for the AFFiNE apps. One Python process, one SQLite file,
attachments on disk. No Postgres or Redis.

## Run with Docker

    cd lite-server
    cp .env.example .env      # then edit it
    docker compose up -d --build

It listens on `127.0.0.1:3010`. Put an HTTPS reverse proxy that passes WebSockets
in front of it. Data lives in the `affine-lite_affine-lite-data` volume. Back up
that volume. The first build compiles the whole web app, so it is slow and
needs far more memory than running it does.

## Run without Docker

Build the web app from the repo root (Node 22):

    CI=1 HUSKY=0 yarn install --mode=skip-build
    yarn workspace @affine/templates build
    SELF_HOSTED=true yarn affine bundle -p @affine/web

Then start the server:

    cd lite-server
    python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
    LITE_EMAIL=you@example.com LITE_PASSWORD='8 to 32 characters' \
      .venv/bin/uvicorn app:app --host 127.0.0.1 --port 3010

Use one process only (no `--workers`). Put it behind an HTTPS reverse proxy that
passes WebSockets. To try it over plain HTTP on your own machine, add
`LITE_SECURE_COOKIE=0`.

Data lives in `lite-server/data/` (change with `LITE_DATA`). Back up that folder.

## Works now (tested in Chromium)

- Password sign-in
- Create a workspace
- Note sync, including live edits between two browsers
- Notes survive a server restart
- Uploading the starter workspace's images

## Not done or not tested

- The Docker image itself (build steps tested outside Docker; image never built)
- Android app (not built or tested)
- Offline edits followed by reconnect
- Adding and viewing your own attachments, trash and delete
- Server-side search, AI, version history, public sharing
- Unused screens are still visible in the app
