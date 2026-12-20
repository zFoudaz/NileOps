def test_health_check(client):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_static_uploads_not_publicly_mounted(client):
    response = client.get("/uploads/test_static.txt")
    assert response.status_code == 404
