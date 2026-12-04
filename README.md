# AFFiNE Lite

A fork of [AFFiNE](https://github.com/toeverything/AFFiNE) for one person's
casual notes. The AFFiNE web app runs on a small replacement server: one Python
process, one SQLite file and attachments on disk. No Postgres or Redis.

- Works with the official desktop and Android apps
- Read-only share links
- AI chat and writing actions through OpenRouter (not shown in the Android app)
- A push to `canary` builds the Docker image and deploys it

- [Setup and deploy](lite-server/README.md)
- [What changed, what is removed and known issues](lite-server/DIFFERENCES.md)

AFFiNE is made by the toeverything team. Its code in this repository stays under
the terms in [LICENSE](LICENSE).
