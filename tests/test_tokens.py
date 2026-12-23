"""Prompt text and completion text token counts."""

from fleet_gateway.tokens import text_token_counts


def test_text_tokens_subtract_cache_and_reasoning():
    prompt, completion, inconsistent = text_token_counts(
        {
            "prompt_tokens": 100,
            "completion_tokens": 40,
            "prompt_tokens_details": {"cached_tokens": 25},
            "completion_tokens_details": {"reasoning_tokens": 10},
        }
    )
    assert (prompt, completion, inconsistent) == (75, 30, False)


def test_text_tokens_keep_parent_when_detail_exceeds_it():
    prompt, completion, inconsistent = text_token_counts(
        {
            "prompt_tokens": 10,
            "completion_tokens": 4,
            "prompt_tokens_details": {"cached_tokens": 11},
            "completion_tokens_details": {"reasoning_tokens": 9},
        }
    )
    assert (prompt, completion, inconsistent) == (10, 4, True)


def test_text_tokens_without_details_are_the_raw_counts():
    assert text_token_counts({"prompt_tokens": 8, "completion_tokens": 2}) == (8, 2, False)
    assert text_token_counts(None) == (0, 0, False)
