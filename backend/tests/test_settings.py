from backend.settings import Settings


def test_app_environment_variable_names_are_loaded(monkeypatch):
    monkeypatch.setenv("APP_USERNAME", "ci-user")
    monkeypatch.setenv("APP_PASSWORD", "ci-password-long-enough")
    monkeypatch.setenv("APP_AUTH_SECRET", "ci-signing-secret-longer-than-32-bytes")
    monkeypatch.setenv("GITHUB_TOKEN", "github-test-token")

    settings = Settings(_env_file=None)

    assert settings.auth_username == "ci-user"
    assert settings.auth_password.get_secret_value() == "ci-password-long-enough"
    assert settings.auth_secret.get_secret_value() == "ci-signing-secret-longer-than-32-bytes"
    assert settings.github_token.get_secret_value() == "github-test-token"
