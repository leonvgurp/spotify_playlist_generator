"""Start the app on a TEMPORARY data directory with a synthetic quota ledger.

  pixi run quota-demo      ->  http://127.0.0.1:8001/quota

Nothing here touches data/quota.sqlite3 or data/playlist.sqlite3, and no Spotify call is made.
"""

import os
import tempfile
from pathlib import Path

import uvicorn

from playlist_garden.quota.demo import populate

real = Path(os.environ.get("PLAYLIST_DATA_DIR", "data")).resolve()
with tempfile.TemporaryDirectory(prefix="quota-demo-") as tmp:
    assert Path(tmp).resolve() != real
    populate(tmp)
    os.environ["PLAYLIST_DATA_DIR"] = tmp  # read by Settings.load() in the app
    os.environ["SPOTIFY_CLIENT_ID"] = os.environ.get("SPOTIFY_CLIENT_ID", "demo")
    print(f"Demo data in {tmp} (deleted on exit). Open http://127.0.0.1:8001/quota")
    uvicorn.run("playlist_garden.app:app", host="127.0.0.1", port=8001, log_level="warning")
