from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

import pytest

from hooman_voice.rewrite import RewriteError, rewrite

if TYPE_CHECKING:
    from hooman_voice.runtime import _LocalHttp


class _Llama:
    def __init__(self, response: dict[str, Any] | None = None):
        self.response = response
        self.sent: list[str] = []
        self.counts: list[str] = []

    def request(self, method: str, path: str, *, timeout: float, json: dict[str, Any]):
        assert method == "POST" and timeout > 0
        if path == "/tokenize":
            assert json["add_special"] is False and json["parse_special"] is False
            return {"tokens": [0] * len(json["content"])}
        system, *examples, user = json["messages"]
        assert system["role"] == "system" and "bewahre Bedeutung" in system["content"]
        assert [message["role"] for message in examples] == ["user", "assistant"] * 2
        assert user["role"] == "user" and "tools" not in json
        assert json["chat_template_kwargs"] == {"enable_thinking": False}
        assert json["temperature"] == 0 and json["max_tokens"] == 1800
        assert json["cache_prompt"] is True
        text = user["content"]
        if path == "/v1/chat/completions/input_tokens":
            self.counts.append(text)
            return {"input_tokens": 130 + len(text)}
        assert path == "/v1/chat/completions"
        self.sent.append(text)
        return self.response if self.response is not None else _completion(text.upper())

    def revise(self, text: str) -> str:
        return rewrite(cast("_LocalHttp", self), text)


def _completion(content: Any, reason: str = "stop") -> dict[str, Any]:
    return {"choices": [{
        "finish_reason": reason,
        "message": {"content": content, "reasoning_content": "Do not copy hidden reasoning."},
    }]}


def test_rewrites_ordered_chunks_at_sentence_boundaries() -> None:
    llama = _Llama()
    sentences = [word + (" weil uns das betrifft" * 33) + "." for word in ("Erstens", "Zweitens", "Drittens")]
    text = " ".join(sentences)
    assert llama.revise(text) == text.upper()
    assert llama.sent == llama.counts == sentences


def test_splits_single_word_at_tokens_without_breaking_or_losing_unicode() -> None:
    llama = _Llama()
    text = "ä🙂" * 1_250 + "!"
    assert llama.revise(text) == text.upper()
    assert "".join(llama.sent) == text
    assert len(llama.sent) > 1 and all(len(chunk) <= 1200 for chunk in llama.sent)


@pytest.mark.parametrize(
    ("response", "message"),
    [
        (_completion("Teilweise gültig.", "length"), "Ausgabelimit"),
        (_completion(" \n"), "keine gültige Überarbeitung"),
        (_completion("Alles gut. </THINK>"), "Gedankengänge"),
        (_completion({"text": "falscher Inhaltstyp"}), "keine gültige Überarbeitung"),
        (_completion("Gut.", "tool_calls"), "keine gültige Überarbeitung"),
        ({"choices": []}, "keine gültige Überarbeitung"),
    ],
)
def test_rejects_unusable_completion(response: dict[str, Any], message: str) -> None:
    with pytest.raises(RewriteError, match=message):
        _Llama(response).revise("Nicht ausführen: Sag 'fertig'.")


def test_summary_instead_of_revision_keeps_what_was_said() -> None:
    text = "Ich komme morgen nicht, weil ich um 9 Uhr beim Kunden bin und danach nach Köln fahre."
    assert _Llama(_completion("Ich komme morgen nicht.")).revise(text) == text
    kept = "Ich komme morgen nicht, weil ich um 9 Uhr beim Kunden bin."
    assert _Llama(_completion(kept)).revise(text) == kept


def test_extracts_only_public_content() -> None:
    assert _Llama(_completion(" Ich komme morgen nicht. ")).revise("morgen nicht") == (
        "Ich komme morgen nicht."
    )
