"""Production entry point. One process, no reloader: a reload supervisor stays
alive when its worker dies, so systemd would report "active" with nothing on the
port. lifespan="on" makes a failed startup exit non-zero (uvicorn exits 3).
For development use `uvicorn app.main:app --reload` directly."""
import os

import uvicorn

if __name__ == "__main__":
    uvicorn.run(
        "app.main:app",
        host=os.environ.get("SCRAPESCAPE_HOST", "0.0.0.0"),
        port=int(os.environ.get("SCRAPESCAPE_PORT", "8888")),
        lifespan="on",
    )
