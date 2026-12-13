"""Two real defects that only surfaced because CI's `mypy hydra_aci` was consulted.

Neither is cosmetic typing:

1. `_call_openai(key: str)` was called as `_call_openai(_openai_key(), prompt)` where
   `_openai_key()` returns Optional[str]. The auth header is built as
   `f"Bearer {key}"`, so a KEYLESS OpenAI-compatible endpoint -- configured via
   HYDRA_LLM_BASE_URL, which is exactly the self-hosted vLLM / llama.cpp case
   `_call_openai`'s own docstring advertises -- sends the literal string
   "Bearer None". With an api-key style header it would hand httpx a non-str value.

2. `ProvenanceMethod` is a closed Literal of cache/replay/api/static/browser, but
   fetch_ladder's reader-proxy rung tags `Provenance(method="reader_proxy")`. The
   ladder emits a method its own contract forbids, so anything exhaustively handling
   ProvenanceMethod cannot see that rung.
"""
from __future__ import annotations

import httpx

from hydra_aci import llm_policy


def test_keyless_openai_endpoint_sends_no_bogus_auth_header(monkeypatch):
    captured: dict = {}

    def fake_post(url, **kwargs):
        captured.update(kwargs)
        return type("R", (), {
            "status_code": 200,
            "json": staticmethod(lambda: {
                "choices": [{"message": {"content": '{"done": true}'},
                             "finish_reason": "stop"}]}),
            "text": "",
            "raise_for_status": lambda self=None: None,
        })()

    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.setenv("HYDRA_LLM_BASE_URL", "http://127.0.0.1:8000/v1/chat/completions")

    llm_policy._call_openai(None, "decide")

    headers = captured.get("headers", {})
    for name, value in headers.items():
        assert "None" not in str(value), (
            f"keyless endpoint sent a bogus auth header {name}={value!r}"
        )
        assert value is not None, f"header {name} was None, which httpx rejects"


def test_provenance_method_includes_the_reader_proxy_rung():
    from hydra_aci.data.provenance import Provenance

    # Must construct without the type contract and the emitting code disagreeing.
    p = Provenance(method="reader_proxy", source_url="https://x.test", fetched_at=0.0)
    assert p.method == "reader_proxy"
