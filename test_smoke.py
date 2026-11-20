from fastapi.testclient import TestClient
import main

client = TestClient(main.app_api)

def test_health_and_dashboard_routes():
    r_health = client.get("/health")
    assert r_health.status_code == 200
    r_dash = client.get("/dashboard")
    assert r_dash.status_code == 200