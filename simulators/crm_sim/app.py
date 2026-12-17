"""CRM simulator. Only the health check exists so far."""

from fastapi import FastAPI

app = FastAPI(title="CRM simulator")


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok", "service": "crm-sim"}
