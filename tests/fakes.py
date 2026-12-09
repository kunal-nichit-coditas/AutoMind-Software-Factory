"""Test doubles."""


class FakeLLM:
    """A scripted `Ask`: replies are consumed per station, in order."""

    def __init__(self, replies: dict[str, list[str]]):
        self.replies = {station: list(texts) for station, texts in replies.items()}
        self.calls: list[tuple[str, str]] = []

    def __call__(self, station: str, system: str, prompt: str) -> str:
        self.calls.append((station, prompt))
        queue = self.replies.get(station)
        if not queue:
            raise AssertionError(f"FakeLLM has no reply left for station '{station}'")
        return queue.pop(0)
