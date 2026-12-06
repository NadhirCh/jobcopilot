from fastapi import FastAPI

# The database schema is managed by Alembic (`alembic upgrade head`), not at API startup.
app = FastAPI(title="JobCopilot")


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}
