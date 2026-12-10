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


# Scripted coder replies shared by the station and pipeline tests.
GOOD = "=== FILE: main.py ===\ndef add(a, b):\n    return a + b\n=== FILE: test_main.py ===\nfrom main import add\ndef test_add():\n    assert add(2, 3) == 5\n"
BAD = GOOD.replace("return a + b", "return a - b")
HANG = "=== FILE: main.py ===\nx = 1\n=== FILE: test_main.py ===\ndef test_hang():\n    while True: pass\n"

# Replies for `python factory.py --fake`: the first code attempt fails, the second passes.
DEMO_REPLIES = {
    "spec": ["# Spec\nAC1: add works"],
    "plan": ["main.py, test_main.py"],
    "code": [BAD, GOOD],
    "review": ["Looks right.\nVERDICT: APPROVE"],
    "package": ["# Demo app\nRun: python main.py"],
}
