# Deploy Forkcast free: Hugging Face Space + Vercel + UptimeRobot

Backend runs on a free Hugging Face Docker Space, the website on Vercel, and UptimeRobot pings the
backend so the Space does not fall asleep.

## 1. Create a private dataset for DB backups

Free Spaces lose their disk on every restart. The backend copies its SQLite DB to a private
dataset and restores it on boot (`backend/hf_backup.py`).

1. huggingface.co -> New -> Dataset. Name it e.g. `forkcast-db`, set **Private**.
2. Settings -> Access Tokens -> New token, type **Write**. Keep it for step 3.

## 2. Create the Space

1. huggingface.co -> New -> Space. SDK: **Docker** (blank template). Hardware: **CPU basic (free)**.
2. Visibility: **Public** is simplest (the URL must be reachable by Vercel and UptimeRobot either
   way; private Spaces need an HF token on every request, which the web app does not send). The API
   still checks Forkcast tokens on every non-public route.

## 3. Set Space secrets

Space -> Settings -> Variables and secrets -> **New secret** for each (values from your own
`backend/.env`, never commit them):

| Name | Value |
|---|---|
| `GEMINI_API_KEY` | your key |
| `SWIGGY_MODE` | `mcp` (anything else runs the demo catalogue) |
| `SWIGGY_MCP_TOKEN`, `SWIGGY_REFRESH_TOKEN`, `SWIGGY_CLIENT_ID` | copy from your local `.env` after logging in to Swiggy locally |
| `FORKCAST_SECRET` | a long random string |
| `FORKCAST_ORIGINS` | your Vercel URL, e.g. `https://forkcast.vercel.app` |
| `HF_TOKEN` | the write token from step 1 |
| `HF_BACKUP_REPO` | `<your-hf-user>/forkcast-db` |
| `HF_BACKUP_MINUTES` | optional, default `15` |
| `VAPID_PUBLIC_KEY`, `VAPID_PRIVATE_KEY` | Web Push keys for reminders. Without them each restart makes new keys and existing subscriptions stop working. Print a pair with `cd backend && python -c "import push; k = push.vapid(); print(k['public']); print(k['private'])"` (your local keys from `backend/.vapid.json`) |
| `VAPID_SUBJECT` | optional, `mailto:` + your email |

`TZ=Asia/Kolkata` is set in the Dockerfile.

## 4. Push the code

The Space repo needs, at its root: `Dockerfile` and `README.md` (from `deploy/hf-space/`), the
repo's `.dockerignore`, and the `backend/` folder as committed in git. Never copy your working
`backend` folder: it holds `.env`, `.auth_secret`, `.vapid.json`, the DB and users' taste files,
and a public Space shows every file.

Git route:

```bash
git clone https://huggingface.co/spaces/<user>/<space> hf-space
cp deploy/hf-space/Dockerfile deploy/hf-space/README.md .dockerignore hf-space/
git archive -o backend.tar HEAD backend    # committed files only, no secrets or local data
tar -xf backend.tar -C hf-space && rm backend.tar
cd hf-space && git add . && git commit -m "deploy" && git push
```

(Password prompt: your HF username + the write token.)

Upload route: run the `git archive` and `tar` lines above with an empty folder in place of
`hf-space`, then Space -> Files -> Add file -> Upload files; drag in the three files and that
extracted `backend` folder.

The Space builds and starts. Check `https://<user>-<space>.hf.space/ping` returns `{"ok":true}`
and `/mode` shows `"live": true` (false means the Swiggy secrets or `SWIGGY_MODE` are wrong).

## 5. Vercel

Project -> Settings -> Environment Variables:
`NEXT_PUBLIC_API_URL=https://<user>-<space>.hf.space`, then redeploy (the value is baked in at build).

## 6. UptimeRobot

uptimerobot.com -> Add New Monitor -> **HTTP(s)**, URL `https://<user>-<space>.hf.space/ping`,
interval **5 minutes**. This keeps the free Space from sleeping after inactivity.

## Caveats (read these)

- **Swiggy login lives on the server.** The browser login flow can't run inside the Space, so log in
  locally and copy the tokens into Space secrets. When they expire, repeat and restart the Space.
  A token the server refreshes is kept only until the next restart, which starts again from the
  secrets.
- **Backups are periodic.** A crash loses up to `HF_BACKUP_MINUTES` of writes; a clean restart
  uploads one last copy first.
- **Free CPU limits:** 2 vCPU / 16 GB RAM, slow cold builds, and HF may still pause or restart the
  Space; HF's terms don't promise "always on" for free hardware.
- **Location:** Spaces run in the US/EU, so expect ~200-300 ms extra per call from India.
- **Public Space = public code.** Anyone can read the files in a public Space (not the secrets).
  Pick private only if you accept the access-token problem above.
