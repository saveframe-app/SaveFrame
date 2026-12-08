# SaveFrame

A local, all-in-one downloader for social videos and songs. Paste a link, pick
a quality, get the file — up to 16K where the source offers it, MP3 audio, or a
Spotify track.

Supports Instagram Reels, TikTok, YouTube / Shorts, Facebook, X (Twitter),
Reddit, Pinterest, Vimeo, Snapchat, Spotify tracks and most of the 500+ sites
yt-dlp handles.

## Run it

Double-click `start.bat` (or run `python app.py`). The app opens at
`http://127.0.0.1:5000`.

Requirements:

- Python 3.10+
- `pip install -r requirements.txt` (Flask, yt-dlp, waitress)
- ffmpeg on PATH (merges HD video + audio, creates MP3/M4A)

## Put it online

See **[DEPLOY.md](DEPLOY.md)** for the full walkthrough. Short version: GitHub
Pages cannot run this (it is static-only) — push the repo to GitHub, deploy it
on Render with the included `Dockerfile` / `render.yaml`, then point a domain at
it. `server.py` is the production entry point; it caps file sizes, rate limits
per IP, and runs behind a real WSGI server.

## Features

- Quality tiers from 360p to **16K** (only the tiers the source actually has are enabled)
- Best-quality merge of separate video + audio streams via ffmpeg
- MP3 320 kbps and M4A audio extraction
- **Spotify tracks**: reads the public metadata (cover, artist, title) and
  fetches a matching high-quality audio stream, saved as `Artist - Title.mp3`
- No watermark, no re-encoding
- Live progress with speed and ETA

## How it works

| Step | What happens |
| --- | --- |
| `POST /api/info` | Runs `yt-dlp -J` (or Spotify oEmbed) and returns title, author, duration, cover and available resolutions |
| `POST /api/download` | Starts a background yt-dlp job for the chosen quality or audio format |
| `GET /api/progress/<id>` | Live percentage, speed and ETA |
| `GET /api/file/<id>` | Streams the finished file, then deletes the temp folder |
| `GET /api/thumb?u=…` | Proxies cover art so it displays reliably |

Files are staged in `downloads\` and removed after saving (or after 6 hours).

## Private / age-restricted content

Instagram, TikTok and some YouTube videos need a logged-in session. Export
cookies from your browser (for example with the "Get cookies.txt LOCALLY"
extension) and save the file as `cookies.txt` next to `app.py`. SaveFrame picks
it up automatically.

## Notes

- Everything runs locally on 127.0.0.1 — no cloud service, no uploads.
- Respect each platform's terms and only download content you have the right
  to save.
