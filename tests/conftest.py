import pytest


@pytest.fixture(autouse=True)
def _local_auth_by_default(request, monkeypatch):
    """Most dashboard tests sign in with the passwordless "local" provider. Tests of the real
    username/password accounts set cfg["auth"]["provider"] = "accounts" themselves."""
    import hlcarry.config as config
    orig = config.load_config

    def load(path=None):
        cfg = orig(path)
        cfg.setdefault("auth", {})["provider"] = "local"
        return cfg
    monkeypatch.setattr(config, "load_config", load)
    if hasattr(request.module, "load_config"):
        monkeypatch.setattr(request.module, "load_config", load)
