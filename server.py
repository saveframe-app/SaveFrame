"""Production entry point for SaveFrame (Docker, Render, VPS)."""

import os
import threading

from waitress import serve

from app import app, sweeper

if __name__ == "__main__":
    host = os.getenv("HOST", "0.0.0.0")
    port = int(os.getenv("PORT", "8080"))
    threading.Thread(target=sweeper, daemon=True).start()
    print(f"SaveFrame listening on http://{host}:{port}", flush=True)
    serve(app, host=host, port=port, threads=8, channel_timeout=180,
          max_request_body_size=2 * 1024 * 1024)
