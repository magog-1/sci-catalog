from app.config import Settings


def test_settings_are_loaded_from_environment(monkeypatch) -> None:
    monkeypatch.setenv("APP_NAME", "Test catalog")
    monkeypatch.setenv("APP_DEPENDENCY_WAIT_ATTEMPTS", "5")
    monkeypatch.setenv(
        "APP_SESSION_SECRET_KEY", "test-secret-key-with-at-least-32-characters"
    )
    monkeypatch.setenv("APP_SESSION_SECURE_COOKIE", "true")
    monkeypatch.setenv("POSTGRES_HOST", "db-test")
    monkeypatch.setenv("POSTGRES_PORT", "5433")
    monkeypatch.setenv("POSTGRES_DB", "test_catalog")
    monkeypatch.setenv("POSTGRES_USER", "test_user")
    monkeypatch.setenv("POSTGRES_PASSWORD", "test_password")
    monkeypatch.setenv("ELASTICSEARCH_HOST", "es-test")
    monkeypatch.setenv("ELASTICSEARCH_PORT", "9201")

    settings = Settings()

    assert settings.app.name == "Test catalog"
    assert settings.app.dependency_wait_attempts == 5
    assert settings.app.session_secure_cookie is True
    assert settings.database.sqlalchemy_url == (
        "postgresql+psycopg://test_user:test_password@db-test:5433/test_catalog"
    )
    assert settings.elasticsearch.url == "http://es-test:9201"
    assert "test_password" not in repr(settings.database)
    assert "test-secret-key" not in repr(settings.app)
