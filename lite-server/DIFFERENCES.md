# What is different from AFFiNE

AFFiNE Lite is for one person keeping casual notes. It trades features for a
small server. Read this before relying on it or updating it.

## What changed

The AFFiNE app code is not modified. The changes are around it.

| Change | Detail |
|---|---|
| New server | `lite-server/`: Python, FastAPI and Socket.IO in one process. It replaces AFFiNE's server and does not use or build `packages/backend`. It was written from what the MIT licensed app sends. |
| Database | One SQLite file (`affine.db`) with attachments on disk. No Postgres, Redis or search service. |
| Storage of notes | One merged state per note. No log of past edits. |
| AI | `lite-server/ai.py`: OpenRouter only, one model set in `.env`. |
| Docker | `lite-server/Dockerfile` and the root `docker-compose.yml`. No published port; Caddy reaches it. |
| Deploy | `.github/workflows/deploy.yml` builds, smoke tests and deploys on every push to `canary`. |
| Removed files | AFFiNE's 11 GitHub workflows (builds, tests, releases, labels). |
| Front page | The root `README.md` describes this fork. |

## Features removed or not available

Menus and buttons for many of these still appear in the app. They will fail or
do nothing.

**People and sharing**

- More than one user, invites and members
- Sharing with particular people, and link permissions other than read only
- Comments and notifications

**Account and admin**

- Sign up, email links, Google or GitHub sign-in, passkeys, password reset
- Changing your name or avatar, the list of signed-in devices
- Admin panel, plans, payments and quotas
- Deleting a workspace

**Notes**

- Version history (there is no way to roll a note back)
- Server-side search
- Link previews
- Calendar integrations

**AI**

- Image generation and image filters, mind maps, slides
- Web search
- Meaning-based (semantic) search and embeddings
- Creating or editing notes from chat (the Insert and Save as doc buttons are
  part of the app and still show)
- Attaching files to a chat (images work only if your model reads them)
- Your own keys set in the app, and picking a model in the app
- Usage limits or spending caps (set those in OpenRouter)

## Share links

Open a note, choose Share, and set "Anyone with the link" to "Read only". Copy
the link. Set it back to "No access" to turn it off.

- Anyone who has the address can read the note, with no password. It does not
  expire. Later edits show when the page is reloaded.
- Visitors get that note and the files placed in it. Other notes, including ones
  it links to or embeds, are not sent. Neither is the list of note titles.
- Attachments kept only in a database (table) cell, and database columns stored
  outside the note, may not show.
- Moving a note to the trash turns its link off. Restoring it does not turn the
  link on again.
- The visitor page is AFFiNE's own, so it still shows its "Login or Sign Up" and
  AFFiNE Cloud prompts.

## Templates

Templates from affine.pro work in the browser after changing the link's domain
to yours (see [README.md](README.md#templates)). This depends on AFFiNE keeping
its template files where they are. Templates offered as Word or PDF downloads
are not covered.

## How AI works here

- Chat sends the model the open note, any notes you attach and the list of note
  titles.
- The model can search your other notes by keyword and open the ones it wants,
  for up to 5 rounds. If it cannot use tools, the server searches once instead.
- Writing actions send the selected text and images, or the text above the cursor
  when nothing is selected.
- The prompts are our own, so results differ from AFFiNE AI.
- Trashed notes are not searched. Text inside tables (database blocks) is not
  read. Long notes are cut off.
- Search steps are not shown in the chat.
- Chats are stored unencrypted in `affine.db`.
- Everything sent to the model goes to OpenRouter and the model provider. Think
  about this before keeping confidential or work material in notes.

## Known issues and risks

**Data**

- With no version history, backups are your only way back. Nothing backs up
  automatically.
- The database uses write-ahead logging, so copying the folder while the server
  runs can give a broken copy. Stop it first:

      cd /opt/stacks/affine-lite
      sudo -u deploy docker compose stop
      sudo tar czf /root/affine-data-$(date +%F).tgz data
      sudo -u deploy docker compose start

- Restoring a backup has not been tested.
- Offline edits followed by reconnecting have not been tested.
- Your own attachments, trash and permanent delete have not been tested.
- Permanently deleting a note may leave its attachments on disk.
- The storage figure shown in the app always reads zero.

**Sign-in**

- One email and password, stored as plain text in `.env`. No second factor.
- Failed sign-ins are slowed to one per second for the whole server. There is no
  lockout.
- Changing the password signs out the desktop and phone apps, but browsers that
  are already signed in stay signed in for up to 90 days. To sign them out too:

      docker exec affine-lite python -c "import sqlite3; sqlite3.connect('/data/affine.db', isolation_level=None).execute('DELETE FROM sessions')"

- Do not change `LITE_EMAIL` after you have notes. This has not been tested.

**Apps**

- The web app is built from AFFiNE's `canary` branch, while the released apps
  are older. An app update can break sync. The server logs
  `unhandled sync message` when an app asks for something it does not know.
- The Android app has no AI button.
- The desktop app has not been tested. The Android app signed in but needed a
  sync fix that has only been checked with the same code in a desktop browser.
  iOS has not been tried.
- A phone browser gets the desktop web layout.

**AI**

- If AI disappears or chat says "Network error", check the key and model are
  loaded. After editing `.env`, `docker restart` is not enough:

      cd /opt/stacks/affine-lite
      sudo -u deploy docker compose up -d --force-recreate

- See model errors with `docker logs affine-lite`.
- A question can take several model calls, which adds time and cost.

**Updating AFFiNE**

- Merging upstream changes can conflict with the files removed or replaced here.
- The app and server must still agree. Test before pushing, because a push to
  `canary` goes live.
- Run one server process only.
