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
| `AUTH_USERNAME` | `aon0829` | Name of the administrator account (first start only) |
| `TRUSTED_PROXIES` | empty | Your reverse proxy or Cloudflare tunnel, for example `172.17.0.1` |
| `CORS_ORIGINS` | empty | Other origins allowed to make changes with your sign-in (rarely needed) |
| `AUTH_PROXY_HEADER` | empty | Optional: sign in by a header from your proxy, for example `Remote-User` from Authelia's forward auth (needs `TRUSTED_PROXIES`) |

## First run

1. Open the container's log (Unraid: Docker → ModelHub → Logs, or `docker logs ModelHub`) and copy the setup code (`XXXX-XXXX-XXXX-XXXX`).
2. Open the UI from your home network (its LAN address, not through a tunnel or proxy). Enter the code and choose the administrator's password (12 characters or more). You are signed in.
3. Click **Rescan Library**.
4. Optional: if each model sits in its own folder (a figure, its base and the STLs next to the 3MF), open **Filters** and click **Group files by folder**. Each folder then shows as one card. To combine files by hand, click **Select**, pick them and choose **Combine into one model**.
5. Optional: in **Settings**, pick an AI mode. For local AI, install Ollama from Community Applications and run `ollama pull llava` and `ollama pull nomic-embed-text`, then set `OLLAMA_HOST` to it.

## Sign-in

Model Hub follows the AoN Sign-In Spec 2.0.0. No password ships with the app. Passwords are stored as argon2id, sessions as hashes. Ten wrong tries in 15 minutes block that address and user name for the rest of the 15 minutes.

- **Forgot the administrator password:** run `docker exec ModelHub model-hub reset-password`. It clears the password, signs the administrator out everywhere and removes its two-step sign-in. The log then shows a new setup code; set a new password as on the first run.
- **Behind a reverse proxy or Cloudflare tunnel:** set `TRUSTED_PROXIES` to the proxy's address. Without it, the proxy's own address is used for the login limit, the session cookie is not marked secure, and the first password cannot be set through the proxy. The proxy must pass the public host name through unchanged (cloudflared does unless you set an HTTP host header override).
- **Other logins:** add them in Settings → People: a password here, or single sign-on or the directory (LDAP). Single sign-on and LDAP logins are never the administrator. A single sign-on login is tied to one account at the provider (its issuer and subject) at its first sign-in; after that, only that account can use it, even if it is renamed at the provider. New accounts are made at the first sign-in only if you switch that on (off by default for both).
- **Single sign-on (OpenID Connect, for example Authelia):** in Settings → Sign-in security, enter the provider's address, the client id and secret, and the callback address exactly as registered at the provider (`https://<your Model Hub address>/api/auth/oidc/callback`). Register the client with PKCE (S256), the scopes `openid profile email` and the secret sent in the form body (`client_secret_post`). The provider must use https. Model Hub does not ask for its own second step after single sign-on: let the provider ask for one.
- **Two-step sign-in:** password logins (the administrator, local and LDAP logins) can add an authenticator app in Settings. After the password, the sign-in waits up to 5 minutes for a code; five wrong codes and the password is needed again. Ten single-use backup codes are shown once and only their hashes are kept; you can make a new set (with your password and a code). Turning it off needs your password and a code.
- **Sign-in by a proxy header:** with `AUTH_PROXY_HEADER` and `TRUSTED_PROXIES` both set, a request from the trusted proxy whose header names an existing login is signed in as that login (the administrator too). Nothing else can set that header, and it never makes a login. Leave it empty unless your proxy (Authelia forward auth, Tailscale) checks everyone first.
- **Upgrading from 3.0:** single sign-on needs its callback address in Settings (a saved public address is turned into one on the first start). Backup codes from 3.0 keep working until used; make a new set, as the new codes are much harder to guess. If `AUTH_PASSWORD` is still set and still matches the administrator's password, that password is cleared at start: remove the variable and set a new password with the setup code from the log.
- **Upgrading from 1.x:** existing passwords keep working and are re-hashed at the next sign-in. Everyone signs in once again after the upgrade. `AUTH_PASSWORD` and `TRUST_PROXY_HEADERS` are no longer read; remove them from the template. Back up `/config` first: after the re-hash an older Model Hub cannot read the new password hashes.

## Help

Questions or bugs: [open an issue](https://github.com/aon082910/model-hub/issues).
