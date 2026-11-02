from fastapi.testclient import TestClient


def test_index_page(client: TestClient) -> None:
    response = client.get("/")

    assert response.status_code == 200
    assert "Система каталогизации данных научной организации" in response.text
    assert 'href="#project-info"' in response.text
    assert "реализован только" in response.text


def test_not_found_page(client: TestClient) -> None:
    response = client.get("/missing", headers={"Accept": "text/html"})

    assert response.status_code == 404
    assert "Запрошенная страница не найдена." in response.text
