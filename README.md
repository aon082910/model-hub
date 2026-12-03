# Model Hub

A self-hosted manager for your 3D-print file library, built for Unraid. Point it at a folder of STL, 3MF, OBJ, STEP or FBX files and it gives you thumbnails, duplicate detection, tags and a print queue.

Why use it:

- **Find things fast.** Thumbnails, collections, and search that understands what a model is, not just its filename.
- **Optional AI tagging.** Use a local Ollama, an OpenAI-compatible API, or turn AI off. Nothing leaves your network unless you pick an API.
- **Run your print shelf.** Track filament, queue prints across printers, and keep a print log.

Image: [allornothing/model-hub](https://hub.docker.com/r/allornothing/model-hub) · Source: [aon082910/model-hub](https://github.com/aon082910/model-hub)

## Install

**Unraid:** Docker tab → Add Container, then paste this into the Template field:
`https://raw.githubusercontent.com/aon082910/model-hub/master/unraid/model-hub.xml`

**Docker Compose:** run `docker compose up --build` in the repo and open `http://localhost:8420`.

| Setting | Default | What it's for |
|---|---|---|
| Port | `8420` | Web UI |
| `/data` | `/mnt/user/models/model-hub-library` | Your model files |
| `/config` | `/mnt/user/appdata/model-hub` | Database and settings |
| `PUID` / `PGID` | `99` / `100` | Owner of files it creates |

## First run

1. Open the UI and create your admin account (or set `AUTH_USERNAME` and `AUTH_PASSWORD` in the template).
2. Click **Rescan Library**.
3. Optional: if each model sits in its own folder (a figure, its base and the STLs next to the 3MF), open **Filters** and click **Group files by folder**. Each folder then shows as one card. To combine files by hand, click **Select**, pick them and choose **Combine into one model**.
4. Optional: in **Settings**, pick an AI mode. For local AI, install Ollama from Community Applications and run `ollama pull llava` and `ollama pull nomic-embed-text`, then set `OLLAMA_HOST` to it.

## Help

Questions or bugs: [open an issue](https://github.com/aon082910/model-hub/issues).
