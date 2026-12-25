"""Output caps, cut-off replies and use_backup() in the usage proxy (fake upstream servers, no network)."""
import json
import threading

import pytest

import llm
from tests.v2.test_failover import KEYS, OK_BODY, Upstream, of, pair, post  # noqa: F401 (pair is a fixture)
from events import EventLog
from v2.llm_roles import make_role_ask
from v2.runctx2 import RunV2
from v2.settings import ModelRole, Settings, load_settings
from v2.usage_proxy import UsageProxy


def reply(content, finish_reason, tokens=9):
    return {"model": "served", "choices": [{"message": {"content": content}, "finish_reason": finish_reason}],
            "usage": {"prompt_tokens": 3, "completion_tokens": tokens}}


def sent(upstream, index=-1):
    return upstream.seen[index]["body"]


@pytest.fixture
def three():
    """Roles coder and planner on the chain a → b → c; returns (upstreams, log, proxy, missing key names)."""
    ups = [Upstream(), Upstream(), Upstream()]
    log, missing = EventLog(None, echo=False), set()
    chain = [ModelRole(up.base_url, f"model-{name}", key, name=name)
             for up, name, key in zip(ups, "abc", KEYS)]
    proxy = UsageProxy({"coder": chain, "planner": chain}, log,
                       key_lookup=lambda name: None if name in missing else KEYS.get(name))
    proxy.retry_delays = (0.01, 0.01)
    proxy.start()
    yield ups, log, proxy, missing
    proxy.stop()
    for up in ups:
        up.close()


# -- settings -------------------------------------------------------------------

def test_cap_defaults_per_role_and_overrides(tmp_path):
    f = tmp_path / "factory.toml"
    f.write_text('[providers.p]\nbase_url = "http://p"\nmodel = "m"\nkey_env = "K"\nmax_tokens = 8000\n'
                 '[providers.q]\nbase_url = "http://q"\nmodel = "n"\nkey_env = "K"\n'
                 '[models.default]\nprovider = "p"\nfallbacks = ["q"]\n'
                 '[models.coder]\nprovider = "p"\nfallbacks = ["q"]\nmax_tokens = 50000\n'
                 '[models.reviewer]\nprovider = "q"\nmax_tokens = 0\n', encoding="utf-8")
    s = load_settings(f)
    assert [p.output_cap("coder") for p in s.chain("coder")] == [50000, 32000]
    assert [p.output_cap("planner") for p in s.chain("planner")] == [8000, 16000]
    assert s.role("reviewer").output_cap("reviewer") == 0


# -- the injected cap -------------------------------------------------------------

@pytest.mark.parametrize("body, expected", [
    ({}, {"max_tokens": 32000}),
    ({"max_tokens": None}, {"max_tokens": 32000}),
    ({"max_tokens": 131072}, {"max_tokens": 32000}),
    ({"max_completion_tokens": 131072}, {"max_completion_tokens": 32000}),
    ({"max_tokens": 500}, {"max_tokens": 500}),
])
def test_cap_is_set_or_lowered_never_raised(pair, body, expected):
    primary, _, _, proxy = pair
    post(proxy, body={"model": "primary-model", "messages": [], **body})
    assert sent(primary) == {"model": "primary-model", "messages": [], **expected}


def test_cap_belongs_to_the_provider_that_answers(pair):
    primary, backup, _, proxy = pair
    proxy.chains["coder"][0].max_tokens, proxy.chains["coder"][1].max_tokens = 20000, 7000
    primary.script = [(402, {"error": {"message": "no credits"}}, {})]
    post(proxy)
    assert sent(primary)["max_tokens"] == 20000
    assert sent(backup)["max_tokens"] == 7000 and sent(backup)["model"] == "backup-model"


def test_no_cap_when_zero_and_none_on_other_paths(pair):
    primary, _, _, proxy = pair
    proxy.chains["coder"][0].max_tokens = 0
    post(proxy)
    assert "max_tokens" not in sent(primary)
    proxy.chains["coder"][0].max_tokens = 100
    import urllib.request
    request = urllib.request.Request(proxy.url_for("coder") + "/embeddings", data=b'{"model": "primary-model"}',
                                     headers={"Content-Type": "application/json"}, method="POST")
    urllib.request.urlopen(request).read()
    assert sent(primary) == {"model": "primary-model"}


def test_a_provider_that_refuses_the_cap_is_asked_again_without_it(pair):
    primary, backup, log, proxy = pair
    refusal = (400, {"error": {"message": "`max_tokens` must be less than or equal to 8192"}}, {})
    primary.script = [refusal, (200, OK_BODY, {}), refusal]
    assert post(proxy)[0] == 200 and post(proxy)[0] == 200
    assert ["max_tokens" in s["body"] for s in primary.seen] == [True, False, True, False]
    assert backup.seen == []
    assert len([e for e in of(log, "decision") if "refused" in e["text"]]) == 1  # said once


# -- finish_reason ------------------------------------------------------------------

def test_finish_reason_is_recorded_and_a_cut_off_reply_is_announced(pair):
    primary, _, log, proxy = pair
    primary.script = [(200, reply("fine", "stop"), {}), (200, reply("half", "length", 32000), {})]
    post(proxy)
    assert of(log, "decision") == []
    post(proxy)
    first, second = of(log, "llm_usage")
    assert first["finish_reason"] == "stop" and "truncated" not in first
    assert second["finish_reason"] == "length" and second["truncated"] is True
    [decision] = of(log, "decision")
    assert "cut off" in decision["text"] and "coder/gemma" in decision["text"] and "32000" in decision["text"]


# -- role calls -----------------------------------------------------------------------

@pytest.mark.parametrize("content", ["", None, "  \n", "<thought>still thinking"])
def test_cut_off_reply_without_an_answer_is_retried(pair, tmp_path, content):
    primary, _, log, proxy = pair
    primary.script = [(200, reply(content, "length"), {})] * 2
    ask = make_role_ask(proxy, "coder", "primary-model")
    with pytest.raises(llm.Overloaded, match="cut off"):
        ask("spec", "s", "p")
    run = RunV2(tmp_path, Settings(), {"coder": ask}, log)
    waits = []
    run.sleep = waits.append
    assert run.call("coder", "spec", "s", "p") == "hello"
    assert len(waits) == 1


def test_cut_off_reply_with_content_and_an_empty_finished_reply_are_returned(pair):
    primary, _, _, proxy = pair
    primary.script = [(200, reply('{"half": ', "length"), {}), (200, reply("", "stop"), {})]
    ask = make_role_ask(proxy, "coder", "primary-model")
    assert ask("plan", "s", "p") == '{"half":'
    assert ask("plan", "s", "p") == ""


# -- use_backup ------------------------------------------------------------------------

def test_use_backup_moves_only_that_role_and_goes_round_the_chain(three):
    ups, log, proxy, _ = three
    assert proxy.use_backup("coder") == "b"
    post(proxy)
    post(proxy, role="planner")
    assert [len(up.seen) for up in ups] == [1, 1, 0]
    [switch] = of(log, "provider_switched")
    assert (switch["role"], switch["from"], switch["to"]) == ("coder", "a", "b")
    assert any("provider switch (coder): a → b" in e["text"] for e in of(log, "decision"))
    assert [proxy.use_backup("coder"), proxy.use_backup("coder")] == ["c", "a"]


def test_the_skipped_provider_is_the_last_resort(three):
    ups, log, proxy, _ = three
    proxy.use_backup("coder")
    ups[1].script = [(402, {"error": {"message": "no credits"}}, {})]
    ups[2].script = [(402, {"error": {"message": "no credits"}}, {})]
    assert post(proxy)[0] == 200
    assert [len(up.seen) for up in ups] == [1, 1, 1]
    assert [(e["from"], e["to"]) for e in of(log, "provider_switched")] == [("a", "b"), ("b", "c"), ("c", "a")]


def test_use_backup_skips_providers_that_are_down_or_have_no_key(three):
    _, log, proxy, missing = three
    missing.add("BACKUP_KEY")
    assert proxy.use_backup("coder") == "c"
    proxy._mark_down(proxy.chains["coder"][0], 60, "HTTP 503")
    before = log.since(0)
    assert proxy.use_backup("coder") is None  # a is down, b has no key: stay on c
    assert log.since(0) == before
    post(proxy)
    assert proxy._active["coder"] == "c"


def test_use_backup_without_another_provider_changes_nothing():
    log = EventLog(None, echo=False)
    proxy = UsageProxy({"coder": ModelRole("http://x", "m", "PRIMARY_KEY")}, log, key_lookup=KEYS.get)
    assert proxy.use_backup("coder") is None and proxy.use_backup("nope") is None
    assert log.since(0) == []


def test_use_backup_is_thread_safe(three):
    _, _, proxy, _ = three
    errors = []

    def work(call):
        try:
            for _ in range(10):
                call()
        except Exception as error:
            errors.append(error)
    threads = [threading.Thread(target=work, args=(call,))
               for call in (lambda: proxy.use_backup("coder"), lambda: post(proxy)) for _ in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert errors == []
    assert sorted(p.name for p in proxy._order["coder"]) == ["a", "b", "c"]
    active = proxy._active["coder"]
    post(proxy)
    assert proxy._active["coder"] == active == proxy._order["coder"][0].name
