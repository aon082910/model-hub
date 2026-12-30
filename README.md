# Model Hub

A self-hosted manager for your 3D-print file library, built for Unraid. Point it at a folder of STL, 3MF, OBJ, STEP or FBX files and it gives you thumbnails, duplicate detection, tags and a print queue.

Why use it:

- **Find things fast.** Thumbnails, collections, and search that understands what a model is, not just its filename.
- **Optional AI tagging.** Use a local Ollama, an OpenAI-compatible API, or turn AI off. Nothing leaves your network unless you pick an API.
- **Run your print shelf.** Track filament, queue prints across printers, and keep a print log.

Image: [allornothing/model-hub](https://hub.docker.com/r/allornothing/model-hub) · Source: [AllorNothingHQ/model-hub](https://github.com/AllorNothingHQ/model-hub)

## Install

**Unraid:** Docker tab → Add Container, then paste this into the Template field:
`https://raw.githubusercontent.com/AllorNothingHQ/model-hub/master/unraid/model-hub.xml`

**Docker Compose:** run `docker compose up --build` in the repo and open `http://localhost:8420`.

| Setting | Default | What it's for |
|---|---|---|
| Port | `8420` | Web UI |
| `/data` | `/mnt/user/models/model-hub-library` | Your model files |
| `/config` | `/mnt/user/appdata/model-hub` | Database and settings |
| `PUID` / `PGID` | `99` / `100` | Owner of files it creates |
| `AUTH_USERNAME` | `aon0829` | Name of the administrator account (first start only) |
| `TRUSTED_PROXIES` | empty | Your reverse proxy or Cloudflare tunnel, for example `172.17.0.1`. **Set it behind a tunnel or proxy** (see Sign-in) |
| `CORS_ORIGINS` | empty | Other origins allowed to make changes with your sign-in (rarely needed) |
| `AUTH_PROXY_HEADER` | empty | Optional: sign in by a header from your proxy, for example `Remote-User` from Authelia's forward auth (needs `TRUSTED_PROXIES`) |

## First run

1. Open the container's log (Unraid: Docker → ModelHub → Logs, or `docker logs ModelHub`) and copy the setup code (`XXXX-XXXX-XXXX-XXXX`).
2. Open the UI from your home network (its LAN address, not through a tunnel or proxy). Enter the code and choose the administrator's password (12 characters or more). You are signed in.
3. Click **Rescan Library**.
4. Optional: if each model sits in its own folder (a figure, its base and the STLs next to the 3MF), open **Filters** and click **Group files by folder**. Each folder then shows as one card. To combine files by hand, click **Select**, pick them and choose **Combine into one model**.
5. Optional: in **Settings**, pick an AI mode. For local AI, install Ollama from Community Applications and run `ollama pull llava` and `ollama pull nomic-embed-text`, then set `OLLAMA_HOST` to it.

## Sign-in

Model Hub follows the AoN Sign-In Spec 2.2.0. No password ships with the app. Passwords are stored as argon2id, sessions as hashes. Ten wrong tries in 15 minutes block that address and user name for the rest of the 15 minutes, and fifty wrong tries from one address block that address for every user name (see `TRUSTED_PROXIES` below).

- **Forgot the administrator password:** run `docker exec ModelHub model-hub reset-password`. It clears the password, signs the administrator out everywhere and removes its two-step sign-in. The log then shows a new setup code; set a new password as on the first run.
- **Behind a reverse proxy or Cloudflare tunnel:** set `TRUSTED_PROXIES` to the proxy's address. Without it, the proxy's own address is used for the login limit, so fifty wrong tries by anyone block everyone for up to 15 minutes (AoN Sign-In S-RATE-4, new in 3.2), the session cookie is not marked secure, and the first password cannot be set through the proxy. The proxy must pass the public host name through unchanged (cloudflared does unless you set an HTTP host header override).
- **Other logins:** add them in Settings → People: a password here, or single sign-on or the directory (LDAP). Single sign-on and LDAP logins are never the administrator. A single sign-on login is tied to one account at the provider (its issuer and subject) at its first sign-in; after that, only that account can use it, even if it is renamed at the provider. New accounts are made at the first sign-in only if you switch that on (off by default for both).
- **Single sign-on (OpenID Connect, for example Authelia):** in Settings → Sign-in security, enter the provider's address, the client id and secret, and the callback address exactly as registered at the provider (`https://<your Model Hub address>/api/auth/oidc/callback`). Register the client with PKCE (S256), the scopes `openid profile email` and the secret sent in the form body (`client_secret_post`). The provider must use https. Model Hub does not ask for its own second step after single sign-on: let the provider ask for one.
- **The administrator and single sign-on (optional, by hand only):** single sign-on never makes or takes over the administrator, and a provider user with the administrator's name is refused. If you want to sign in as the administrator with single sign-on too, turn on two-step sign-in first, then in Settings → Sign-in security choose "Link ... to your login": enter your password and a current code from the authenticator app (a backup code does not work), and approve at the provider. This only works in a session you signed in to with your password. It ties your provider account to the administrator once, is logged, and changes no session. Afterwards the administrator can use either way. By default Model Hub still asks for its own code after single sign-on for this login; switch on "My provider already asks for a second factor for this app" (setting `oidc_provider_2fa`) only if the provider's client for Model Hub requires its own second factor (Authelia: `authorization_policy: two_factor`). Two-step sign-in cannot be switched off while the link exists: remove the link first (password and a code or backup code). `model-hub reset-password` removes the link, the second step and the password.
- **Two-step sign-in:** password logins (the administrator, local and LDAP logins) can add an authenticator app in Settings. After the password, the sign-in waits up to 5 minutes for a code; five wrong codes and the password is needed again. Ten single-use backup codes are shown once and only their hashes are kept; you can make a new set (with your password and a code). Turning it off needs your password and a code, and so does changing the password while it is on. The authenticator secret is stored encrypted (AES-256-GCM) with a key in the file `signin.key` in `/config`, made at the first start: **back it up with `modelhub.db`** (copy the whole `/config` folder). The in-app backup holds neither the logins nor the authenticator secrets, so it does not need the key. Without `signin.key` the authenticator codes stop working: sign in with a backup code, then switch two-step sign-in off and on again (or ask the administrator to switch it off). An older Model Hub (3.1.x or before) cannot read the encrypted secrets: if you go back, use a backup code and set two-step sign-in up again.
- **Sign-in by a proxy header:** with `AUTH_PROXY_HEADER` and `TRUSTED_PROXIES` both set, a request from the trusted proxy whose header names an existing login is signed in as that login (the administrator too). Nothing else can set that header, and it never makes a login. Leave it empty unless your proxy (Authelia forward auth, Tailscale) checks everyone first.
- **Upgrading from 3.1:** nothing to set. The first start makes `/config/signin.key` and seals the authenticator secrets stored so far; existing logins, backup codes and single sign-on accounts and settings are not changed.
- **Upgrading from 3.0:** single sign-on needs its callback address in Settings (a saved public address is turned into one on the first start). Backup codes from 3.0 keep working until used; make a new set, as the new codes are much harder to guess. If `AUTH_PASSWORD` is still set and still matches the administrator's password, that password is cleared at start: remove the variable and set a new password with the setup code from the log.
- **Upgrading from 1.x:** existing passwords keep working and are re-hashed at the next sign-in. Everyone signs in once again after the upgrade. `AUTH_PASSWORD` and `TRUST_PROXY_HEADERS` are no longer read; remove them from the template. Back up `/config` first: after the re-hash an older Model Hub cannot read the new password hashes.

## Help

Questions or bugs: [open an issue](https://github.com/AllorNothingHQ/model-hub/issues).
