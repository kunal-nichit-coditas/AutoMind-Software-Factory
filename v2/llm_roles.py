"""Role-based Ask: an `llm.Ask` that talks to a model role through the usage proxy."""
import re

import openai

import llm
from v2.usage_proxy import UsageProxy

OVERLOAD_STATUSES = (500, 502, 503, 504)
REASONING_TAGS = "think|thinking|thought|reasoning"
_CLOSED_BLOCK = re.compile(rf"<({REASONING_TAGS})>.*?</\1>", re.IGNORECASE | re.DOTALL)
_UNCLOSED_LEADING = re.compile(rf"\A\s*<({REASONING_TAGS})>.*?(?:\n\s*\n|\Z)", re.IGNORECASE | re.DOTALL)


def strip_reasoning(text: str) -> str:
    """Remove inline reasoning (<think>, <thinking>, <thought>, <reasoning>) that open-weight models emit.

    A reply that starts with an unclosed tag loses everything up to the first blank line, but only
    when something follows; otherwise the text is kept rather than returning an empty reply.
    """
    cleaned = _CLOSED_BLOCK.sub("", text)
    unclosed = _UNCLOSED_LEADING.sub("", cleaned, count=1)
    if unclosed.strip():
        cleaned = unclosed
    return cleaned.strip()


def make_role_ask(proxy: UsageProxy, role: str, model: str) -> llm.Ask:
    # The real key lives in the proxy; the client key is a dummy. No silent retries (see llm.py).
    settings = proxy.roles.get(role)
    timeout = settings.timeout_s if settings else 600
    client = openai.OpenAI(base_url=proxy.url_for(role), api_key="via-proxy", max_retries=0, timeout=timeout)

    def ask(station: str, system: str, prompt: str) -> str:
        messages = [{"role": "system", "content": system}, {"role": "user", "content": prompt}]
        try:
            response = client.chat.completions.create(model=model, messages=messages)
        except openai.RateLimitError:
            raise llm.RateLimited(f"rate limited ({role})") from None
        except (openai.APITimeoutError, openai.APIConnectionError):
            raise llm.Overloaded(f"model unreachable ({role})") from None
        except openai.APIStatusError as error:
            if error.status_code in OVERLOAD_STATUSES:
                raise llm.Overloaded(f"model overloaded ({role}): HTTP {error.status_code}") from None
            raise
        return strip_reasoning(response.choices[0].message.content or "")

    return ask
