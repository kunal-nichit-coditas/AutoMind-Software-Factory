"""Role-based Ask: an `llm.Ask` that talks to a model role through the usage proxy."""
import openai

import llm
from v2.reasoning import REASONING_TAGS, strip_reasoning
from v2.usage_proxy import UsageProxy

OVERLOAD_STATUSES = (500, 502, 503, 504)
OPENING_TAGS = tuple(f"<{tag}>" for tag in REASONING_TAGS.split("|"))


class CutOff(llm.Overloaded):
    """The reply hit the output cap before any answer was written. Retried like an overloaded model."""


def make_role_ask(proxy: UsageProxy, role: str, model: str) -> llm.Ask:
    # The real key lives in the proxy; the client key is a dummy. No silent retries (see llm.py).
    timeout = proxy.client_timeout(role)  # covers the backups the proxy may switch to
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
        choice = response.choices[0]
        text = strip_reasoning(choice.message.content or "")
        # strip_reasoning keeps an unclosed leading tag only when nothing follows it: reasoning, no answer
        if choice.finish_reason == "length" and (not text or text.lower().startswith(OPENING_TAGS)):
            raise CutOff(f"reply cut off at the output cap before any answer ({role}); see max_tokens")
        return text

    return ask
