"""LLM access: one `Ask` function type, and the Gemini implementation of it."""
from typing import Callable

import openai

import config

# (station, system, prompt) -> reply text
Ask = Callable[[str, str, str], str]

MAX_RETRIES = 3          # Run.call_llm retries a rate-limited call this many times
RETRY_WAIT_SECONDS = 20  # ...waiting this long before each retry


class MissingKeyError(Exception):
    pass


class RateLimited(Exception):
    """The provider said "too many requests". Run.call_llm waits, logs it and retries."""


class Overloaded(RateLimited):
    """The provider is overloaded or unreachable (5xx, timeout, connection error); also worth waiting and retrying."""


def make_gemini_ask() -> Ask:
    """Build an `Ask` backed by Gemini's OpenAI-compatible endpoint."""
    try:
        key = config.get_api_key()
    except config.EnvFileError as error:
        raise MissingKeyError(str(error)) from None
    if key is None:
        raise MissingKeyError(
            "No Gemini key found. Put Gemini_API_Key=<your key> in .env "
            "(project folder) or set GEMINI_API_KEY."
        )
    # max_retries=0: the openai library would otherwise retry silently; we retry visibly instead.
    client = openai.OpenAI(base_url=config.BASE_URL, api_key=key, max_retries=0)

    def ask(station: str, system: str, prompt: str) -> str:
        messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": prompt},
        ]
        try:
            response = client.chat.completions.create(model=config.MODEL, messages=messages)
        except openai.RateLimitError:
            raise RateLimited("rate limited by Gemini") from None
        return response.choices[0].message.content or ""

    return ask
