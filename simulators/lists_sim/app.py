"""Microsoft Lists simulator. Only the health check exists so far."""

from fastapi import FastAPI

app = FastAPI(title="Microsoft Lists simulator")


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok", "service": "lists-sim"}
