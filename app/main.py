from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse

from app.api import router

STATIC_DIR = Path(__file__).parent / "static"

# The database schema is managed by Alembic (`alembic upgrade head`), not at API startup.
app = FastAPI(title="JobCopilot")
app.include_router(router)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/", include_in_schema=False)
def review_page() -> FileResponse:
    """The review page: a single HTML file that calls the /api endpoints."""
    return FileResponse(STATIC_DIR / "index.html")
