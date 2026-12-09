"""LLM access: one `Ask` function type, and the Gemini implementation of it."""
import time
from typing import Callable

import openai

import config

# (station, system, prompt) -> reply text
Ask = Callable[[str, str, str], str]

MAX_RETRIES = 3
RETRY_WAIT_SECONDS = 20


class MissingKeyError(Exception):
    pass


def make_gemini_ask() -> Ask:
    """Build an `Ask` backed by Gemini's OpenAI-compatible endpoint."""
    key = config.get_api_key()
    if key is None:
        raise MissingKeyError(
            "No Gemini key found. Put Gemini_API_Key=<your key> in .env "
            "(project folder) or set GEMINI_API_KEY."
        )
    client = openai.OpenAI(base_url=config.BASE_URL, api_key=key)

    def ask(station: str, system: str, prompt: str) -> str:
        messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": prompt},
        ]
        for retry in range(MAX_RETRIES + 1):
            try:
                response = client.chat.completions.create(model=config.MODEL, messages=messages)
                return response.choices[0].message.content or ""
            except openai.RateLimitError:
                if retry == MAX_RETRIES:
                    raise
                print(f"rate limited by Gemini, waiting 20s (retry {retry + 1}/3)")
                time.sleep(RETRY_WAIT_SECONDS)

    return ask
