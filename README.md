# LastFrame

Drop a video in the browser and get its **last 10 frames** as full-resolution PNGs. Pick the ones you want, then download one as a PNG or several as a ZIP. Everything runs locally in one container, behind a 4-digit PIN.

- **Any format ffmpeg reads:** MP4, MOV, MKV, WebM, AVI, M4V, MTS/M2TS, WMV, FLV, 3GP, GIF and more. Rotation metadata from phones is applied automatically.
- **Exact frames:** it decodes only the tail of the video, finds the true final frames and exports them losslessly. Each frame shows its frame number and timestamp.
- **History:** every video you process is listed with its resolution, codec, fps, duration and date, plus which frames you downloaded and how many times. You can search it, reopen an entry, or delete it.
- **PIN lock:** set in `.env`. After 5 wrong tries from one IP that IP is locked out for 5 minutes, and too many failures overall lock out everyone. A session lasts 12 hours, and the **Lock** button in the header signs you out.

## Run

Every push to `main` builds `ghcr.io/ryeshulas/last-frame:latest` (amd64 + arm64) via GitHub Actions, so the server just pulls the image:

```bash
cp .env.example .env      # then edit PIN=
sudo docker compose up -d
```

To build locally instead, swap `image:`/`pull_policy:` for `build: .` in `docker-compose.yml` and run `sudo docker compose up -d --build`.

Open `http://<host>:8789`.

Data (the SQLite history plus the extracted frames) lives in `./data`. Uploaded videos are **deleted after extraction** by default. Set `KEEP_VIDEOS=true` to keep them.

## Settings (`.env`)

| Var | Default | |
|---|---|---|
| `PIN` | — | **Required**, exactly 4 digits |
| `FRAME_COUNT` | `10` | Frames to pull from the end |
| `KEEP_VIDEOS` | `false` | Keep the source video next to its frames |
| `SESSION_HOURS` | `12` | Login lifetime |
| `MAX_PIN_ATTEMPTS` / `LOCKOUT_SECONDS` | `5` / `300` | Brute-force protection |
| `FORWARDED_ALLOW_IPS` | `127.0.0.1` | Set this to your reverse proxy's IP so lockouts see the real client IPs |

## PIN as a secret

The compose file passes the PIN in with `PIN: "${PIN}"`. That way it works whether the PIN is a plain line in `.env` or a **secret** variable in Dockhand, which keeps secrets out of `.env` and injects them only at deploy time. Leading zeros are fine (`0123`).

You can also use a file instead: a Docker secret mounted at `/run/secrets/pin`, or any path set in `PIN_FILE`.

If the container exits, its log says why: the PIN was missing, it arrived masked as `***`, or it was the wrong length.

## Behind Nginx Proxy Manager

Raise the upload limit for large videos. In the proxy host, open **Advanced** and add:

```
client_max_body_size 0;
proxy_request_buffering off;
```

## Version

The version (from `VERSION`) shows next to the logo and on the PIN screen; hover it to see the exact build (git commit). Each push to `main` also tags the image with that version, e.g. `ghcr.io/ryeshulas/last-frame:1.3.0`. See `CHANGELOG.md`.

## Updating

Push to `main`, wait for the **Build & publish image** action to finish, then redeploy the stack (Dockhand: redeploy / pull). `pull_policy: always` fetches the new image. Tag a release like `v1.0.0` to also publish a pinned `:1.0.0` tag.

## Layout

```
app/main.py            FastAPI app: auth, upload, ffmpeg extraction, history API
app/static/index.html  Drag-and-drop UI, frame picker, lightbox, history
app/static/login.html  PIN screen
```
