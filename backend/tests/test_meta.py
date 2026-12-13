"""Meta endpoints."""
from app.main import app


def test_health_reports_the_app_version(client):
    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "version": app.version}
