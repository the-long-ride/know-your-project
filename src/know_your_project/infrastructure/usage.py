from dataclasses import dataclass


@dataclass(frozen=True)
class TokenUsage:
    """What the model server reported for chat completions: calls made and the
    tokens in the prompts and in the answers."""

    calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0

    def since(self, earlier: "TokenUsage") -> "TokenUsage":
        return TokenUsage(
            self.calls - earlier.calls,
            self.prompt_tokens - earlier.prompt_tokens,
            self.completion_tokens - earlier.completion_tokens,
        )


_total = TokenUsage()


def record_tokens(prompt_tokens: int, completion_tokens: int) -> None:
    global _total
    _total = TokenUsage(
        _total.calls + 1,
        _total.prompt_tokens + prompt_tokens,
        _total.completion_tokens + completion_tokens,
    )


def token_usage() -> TokenUsage:
    """Running total for this process; subtract an earlier reading for a window."""
    return _total
