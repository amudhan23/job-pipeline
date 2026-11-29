import pytest


@pytest.fixture(autouse=True)
def _bot_may_submit_everywhere(monkeypatch):
    """The fixture forms are served locally, so the real-site policy (Ashby
    refuses the bot's browser on submit) is off unless a test turns it on."""
    from pipeline.apply import filler
    monkeypatch.setattr(filler, "NO_BOT_SUBMIT", set())
