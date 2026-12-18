import pytest


@pytest.fixture(autouse=True)
def _private_preferences(tmp_path, monkeypatch):
    """Island tests toggle the pointer choice: keep it away from the user's own preferences."""
    try:
        from galfdesk import island
    except Exception:  # noqa: BLE001 - some environments run tests without the Qt UI
        return
    monkeypatch.setattr(island, "_PREFS", tmp_path / "preferences.json")
