"""Role-based Ask: an `llm.Ask` that talks to a model role through the usage proxy."""
import openai

import llm
from v2.usage_proxy import UsageProxy


def make_role_ask(proxy: UsageProxy, role: str, model: str) -> llm.Ask:
    # The real key lives in the proxy; the client key is a dummy. No silent retries (see llm.py).
    client = openai.OpenAI(base_url=proxy.url_for(role), api_key="via-proxy", max_retries=0)

    def ask(station: str, system: str, prompt: str) -> str:
        messages = [{"role": "system", "content": system}, {"role": "user", "content": prompt}]
        try:
            response = client.chat.completions.create(model=model, messages=messages)
        except openai.RateLimitError:
            raise llm.RateLimited(f"rate limited ({role})") from None
        return response.choices[0].message.content or ""

    return ask
