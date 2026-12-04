# AFFiNE Lite server

A single-user server for the AFFiNE apps. One Python process, one SQLite file,
attachments on disk. No Postgres or Redis.

## Deploy

A push to `canary` builds the image in GitHub Actions, checks that it starts,
pushes it to `ghcr.io/dallasjanssen/affine-lite`, then (once the repository
variable `DEPLOY_ENABLED` is `true`) signs in to the server over SSH and runs
`deploy/redeploy.sh`. The server only pulls; it never builds.

### Server setup, once

Needs Docker, Caddy on the `caddy_proxy` network, and a `deploy` user that can
run Docker.

    sudo install -d -o deploy -g deploy /opt/stacks/affine-lite
    sudo -u deploy git clone --filter=blob:none --sparse --single-branch \
      --branch canary https://github.com/dallasjanssen/affine-lite.git /opt/stacks/affine-lite
    cd /opt/stacks/affine-lite
    sudo -u deploy git sparse-checkout set lite-server
    sudo -u deploy cp lite-server/.env.example .env
    sudo chmod 600 .env
    sudo nano .env
    sudo install -d -o 10001 -g 10001 data

Make a new SSH key for this app, and allow it to run only the deploy:

    ssh-keygen -t ed25519 -N '' -C affine-lite-deploy -f ~/affine_deploy
    echo "command=\"/opt/stacks/affine-lite/lite-server/deploy/redeploy.sh\",no-pty,no-port-forwarding $(cat ~/affine_deploy.pub)" \
      | sudo tee -a ~deploy/.ssh/authorized_keys

In the GitHub repository settings, add the secrets `DROPLET_HOST`,
`DROPLET_SSH_KEY` (contents of `~/affine_deploy`) and `DROPLET_HOST_KEY`
(contents of `/etc/ssh/ssh_host_ed25519_key.pub`), then delete both key files.
Add the variable `DEPLOY_ENABLED` = `true`.

The image stays private. GitHub's registry does not accept SSH deploy keys, so
each deploy sends its own short-lived token over the deploy key connection. No
registry token is stored on the server. This also means the first start, and
every update, comes from running the workflow.

Add `deploy/caddy-snippet.caddy` to the Caddyfile with your domain.

Data lives in `/opt/stacks/affine-lite/data`. See
[DIFFERENCES.md](DIFFERENCES.md#known-issues-and-risks) for how to back it up.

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

Data lives in `lite-server/data/` (change with `LITE_DATA`). Back up that folder with the server stopped.

## AI

Chat and writing actions (summarize, rewrite, fix grammar, translate and so on)
go to OpenRouter and nowhere else. Set `OPENROUTER_API_KEY` and
`OPENROUTER_MODEL` in `.env`, then run
`sudo -u deploy docker compose up -d`. Change the model the same way. Leave
either blank to turn AI off.

AI shows in the browser and the desktop app. The official Android app does not
show an AI button (upstream turns it on for iOS only), and the server cannot
change that.

Chat sends the model the text of the open note and of any notes you attach.
For anything else, the model can search your notes by keyword and open the ones
it wants, up to 5 rounds per question. It also gets the list of note titles.
Trashed notes are left out, and text inside tables (database blocks) is not read.
If the model cannot use tools, the server searches once before asking it.
The search steps are not shown in the chat.
Writing actions send the selected text. Chats are saved in the SQLite database.

Not included: image generation, mind maps, slides, web search, and attaching files to a chat (images work if the model reads them).

## Share links

A note can be shared read only with anyone who has its link. See
[DIFFERENCES.md](DIFFERENCES.md#share-links).

## Templates

To use a template from https://affine.pro/templates, sign in, copy its
"Use template" link, change `app.affine.pro` to your domain and open it. The
server fetches the template file from AFFiNE's file host, because that host does
not let your browser read it directly. Only that template folder can be fetched,
and only when signed in.

## Official apps

In the desktop or Android app, add a self-hosted server with your https://
address and sign in with the same email and password. Changing the password
signs the apps out.

## Tested

- Password sign-in, creating a workspace, note sync between two browsers
- Notes survive a server restart
- Share links: signed-out reading, and turning a link off
- The Docker image and automatic deploy
- AI chat in the browser; writing actions against a stand-in model only

## Differences from AFFiNE

Removed features, known issues and risks are listed in
[DIFFERENCES.md](DIFFERENCES.md). Read its backup steps: copying the data folder
while the server runs is not safe.
