"""Response schemas for the meta endpoints."""
from pydantic import BaseModel


class HealthResponse(BaseModel):
    """GET /health."""

    status: str
    version: str
