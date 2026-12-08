# Deploying SaveFrame publicly

## First, the honest part

**GitHub Pages cannot run SaveFrame.** Pages only serves static HTML/CSS/JS.
SaveFrame is a Python service that runs yt-dlp and ffmpeg, so it needs a real
server. GitHub is still useful — as the place your code lives, and as the thing
your host deploys from.

**Wix "free domain" usually cannot be used here.** Wix gives a
`username.wixsite.com/...` subdomain on the free plan. That subdomain only
points at Wix, and it cannot be repointed at another host. A domain you *buy*
through Wix can have its DNS edited, but Wix generally requires an active
Premium plan for that, and the domain is locked to Wix for 60 days after
purchase. If you already own a real domain there, see "Pointing your domain"
below — otherwise use the free `*.onrender.com` address that Render gives you,
or buy a ~$10/year domain at Cloudflare or Namecheap (recommended, no lock-in).

**One more risk.** YouTube and Instagram aggressively block datacenter IPs, so
on Render's free tier you will often see
`Sign in to confirm you're not a bot`. Uploading a `cookies.txt` (below) helps,
but a cheap VPS with a less-flagged IP is more reliable long-term. A public
downloader will also eventually attract abuse reports; the app ships with rate
limits and legal pages, but no host guarantees it will stay up.

---

## Option A — GitHub + Render (fastest, free)

1. **Put the code on GitHub**

   The folder is already a git repository with everything staged; just set
   your identity and commit:

   ```powershell
   cd G:\Downloader
   git config user.name "Your Name"
   git config user.email "you@example.com"
   git commit -m "SaveFrame"
   ```

   Create an empty repo on github.com (no README, no .gitignore), then:

   ```powershell
   git remote add origin https://github.com/<you>/saveframe.git
   git branch -M main
   git push -u origin main
   ```

2. **Create the service**

   - Go to [render.com](https://render.com) → **New** → **Web Service**.
   - Connect the repo. Render detects `render.yaml` / `Dockerfile`; if asked,
     choose **Docker**.
   - Instance type: **Free**. Health check path: `/healthz`.
   - Deploy. You get `https://saveframe-xxxx.onrender.com`.

3. **Free tier behaviour**

   - The instance sleeps after ~15 minutes idle; the first visit takes ~40 s.
   - Ephemeral disk: downloads live only while the instance runs. The app
     deletes each file after it is served, so this is fine.
   - Memory is 512 MB; `MAX_FILESIZE=1G` and `MAX_CONCURRENT_JOBS=2` are
     already set for that.

4. **If YouTube says "Sign in to confirm you're not a bot"**

   Export cookies while logged in (browser extension "Get cookies.txt
   LOCALLY"), then:

   ```powershell
   $b64 = [Convert]::ToBase64String([IO.File]::ReadAllBytes("cookies.txt"))
   ```

   Add `COOKIES_B64` as an environment variable on Render (paste the long
   string). The app writes it to a temp file and passes it to yt-dlp.
   Cookies expire; expect to refresh them every few weeks.

---

## Option B — VPS with Docker (recommended for reliability)

Any $4–6/month VPS (Hetzner, DigitalOcean, Vultr). Ubuntu 24.04:

```bash
sudo apt update && sudo apt install -y docker.io docker-compose-v2 nginx certbot python3-certbot-nginx
git clone https://github.com/<you>/saveframe.git && cd saveframe
sudo docker build -t saveframe .
sudo docker run -d --restart unless-stopped -p 127.0.0.1:8080:8080 \
  -e MAX_FILESIZE=2G -e COOKIES_B64="$(cat cookies.b64)" \
  --name saveframe saveframe
```

nginx reverse proxy (`/etc/nginx/sites-available/saveframe`):

```nginx
server {
  server_name saveframe.example.com;
  client_max_body_size 2m;
  proxy_read_timeout 900s;

  location / {
    proxy_pass http://127.0.0.1:8080;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
  }
}
```

```bash
sudo ln -s /etc/nginx/sites-available/saveframe /etc/nginx/sites-enabled/
sudo nginx -t && sudo systemctl reload nginx
sudo certbot --nginx -d saveframe.example.com
```

`TRUST_PROXY=1` is already set in the image, so rate limits use real client IPs
behind nginx.

---

## Pointing your domain (Wix or anywhere)

1. In the host's dashboard (Render: **Settings → Custom Domain**), add
   `saveframe.yourdomain.com`. It gives you a **CNAME** target such as
   `saveframe-xxxx.onrender.com`.
2. In Wix: **Domains → your domain → Advanced → DNS records**, add:
   - `CNAME`, host `saveframe`, value `saveframe-xxxx.onrender.com`, TTL 1 hour.
   - For a bare domain (`yourdomain.com`) Render gives an **A record** IP; add
     that as `A` with host `@`. (Wix may refuse apex A records while the domain
     is connected to a Wix site — use `www` or a subdomain instead.)
3. Wait for DNS (5–60 min), then Render verifies and issues HTTPS
   automatically.
4. If the domain is currently attached to a Wix site, changing these records
   will break that site. Use a subdomain to avoid the conflict.

---

## Configuration reference

| Variable | Default | Purpose |
| --- | --- | --- |
| `HOST` / `PORT` | `127.0.0.1` / `5000` | Bind address (`server.py` uses `0.0.0.0:8080`) |
| `TRUST_PROXY` | `0` | Trust `X-Forwarded-*` from nginx/Render |
| `MAX_FILESIZE` | `2G` | Hard cap passed to yt-dlp |
| `MAX_CONCURRENT_JOBS` | `3` | Global simultaneous downloads |
| `MAX_JOBS_PER_IP` | `2` | Downloads per client |
| `JOB_TIMEOUT` | `900` | Seconds before a stuck job is killed |
| `RATE_INFO_LIMIT` | `40` | Link lookups per minute per IP |
| `RATE_DOWNLOAD_LIMIT` | `10` | Downloads per 10 minutes per IP |
| `COOKIES_B64` | unset | Base64 `cookies.txt` for private/blocked content |
| `ALLOW_PRIVATE_URLS` | `0` | Set `1` only for local testing (disables SSRF guard) |

## What is already hardened

- Waitress (not the Flask dev server), bound to one process so the in-memory
  job store stays consistent.
- Per-IP rate limits, global and per-IP download caps, job watchdog, file-size
  cap, temp-file cleanup every 10 minutes.
- SSRF guard on every submitted URL and on the thumbnail proxy.
- Security headers (CSP, nosniff, frame deny, HSTS behind HTTPS) and
  `noindex` robots.
- Terms, Privacy and Copyright pages wired into the footer.

## After deploying, check

```text
/                 page loads
/healthz          {"status":"ok"}
/terms /privacy   legal pages
```

Paste a YouTube link and confirm the metadata loads. If every lookup fails with
"confirm you're not a bot", add cookies (Option A step 5) or move to a VPS.
