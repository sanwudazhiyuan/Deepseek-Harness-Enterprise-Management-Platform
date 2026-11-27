"""Usage parsing for both upstream protocols, streaming and non-streaming.

The parsers must tolerate SSE events split across arbitrary chunk boundaries,
ignore keepalive comments and malformed lines, and report ``complete=False``
when a stream ends without any usage payload.
"""

from gateway.usage import AnthropicUsageParser, OpenAIUsageParser, Usage


def test_anthropic_stream_usage():
    parser = AnthropicUsageParser()
    parser.feed(
        b'event: message_start\ndata: {"type":"message_start","message":{"usage":'
        b'{"input_tokens":10,"cache_creation_input_tokens":3,"cache_read_input_tokens":4}}}\n\n'
    )
    parser.feed(
        b'event: message_delta\ndata: {"type":"message_delta","usage":{"output_tokens":20}}\n\n'
    )
    parser.finish()
    assert parser.input_tokens == 10
    assert parser.output_tokens == 20
    assert parser.cache_write_tokens == 3
    assert parser.cache_read_tokens == 4
    assert parser.complete is True


def test_anthropic_non_stream_usage():
    parser = AnthropicUsageParser()
    parser.feed(b'{"usage":{"input_tokens":5,"output_tokens":7}}')
    parser.finish()
    assert (parser.input_tokens, parser.output_tokens) == (5, 7)
    assert parser.complete is True


def test_openai_stream_usage():
    parser = OpenAIUsageParser()
    parser.feed(b'data: {"choices":[],"usage":{"prompt_tokens":8,"completion_tokens":9}}\n\n')
    parser.feed(b"data: [DONE]\n\n")
    parser.finish()
    assert (parser.input_tokens, parser.output_tokens) == (8, 9)
    assert parser.complete is True


def test_missing_usage_is_incomplete():
    parser = OpenAIUsageParser()
    parser.feed(b'data: {"choices":[{"delta":{"content":"x"}}]}\n\n')
    parser.finish()
    assert parser.complete is False


def test_openai_non_stream_usage():
    parser = OpenAIUsageParser()
    parser.feed(b'{"id":"x","usage":{"prompt_tokens":11,"completion_tokens":12}}')
    parser.finish()
    assert (parser.input_tokens, parser.output_tokens) == (11, 12)
    assert parser.complete is True


def test_anthropic_split_chunks():
    event = (
        b'event: message_start\ndata: {"type":"message_start","message":'
        b'{"usage":{"input_tokens":10,"cache_creation_input_tokens":3,'
        b'"cache_read_input_tokens":4}}}\n\n'
        b'event: message_delta\ndata: {"type":"message_delta",'
        b'"usage":{"output_tokens":20}}\n\n'
    )
    parser = AnthropicUsageParser()
    # Feed one byte at a time: every event is split across many feed() calls.
    for i in range(len(event)):
        parser.feed(event[i : i + 1])
    parser.finish()
    assert (parser.input_tokens, parser.output_tokens) == (10, 20)
    assert (parser.cache_write_tokens, parser.cache_read_tokens) == (3, 4)
    assert parser.complete is True


def test_openai_split_chunks():
    event = (
        b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
        b'data: {"choices":[],"usage":{"prompt_tokens":8,"completion_tokens":9}}\n\n'
        b"data: [DONE]\n\n"
    )
    parser = OpenAIUsageParser()
    # Split mid-JSON inside the usage event and mid-line inside [DONE];
    # derive the offsets so they cannot drift if the event text is edited.
    mid_json = event.index(b'"prompt_tokens"') + 5
    mid_done = event.index(b"[DONE]") + 3
    parser.feed(event[:mid_json])
    parser.feed(event[mid_json:mid_done])
    parser.feed(event[mid_done:])
    parser.finish()
    assert (parser.input_tokens, parser.output_tokens) == (8, 9)
    assert parser.complete is True


def test_openai_done_only_is_incomplete():
    parser = OpenAIUsageParser()
    parser.feed(b"data: [DONE]\n\n")
    parser.finish()
    assert parser.complete is False
    assert (parser.input_tokens, parser.output_tokens) == (0, 0)


def test_anthropic_without_usage_is_incomplete():
    parser = AnthropicUsageParser()
    parser.feed(
        b'event: content_block_delta\ndata: {"type":"content_block_delta","delta":{"text":"x"}}\n\n'
    )
    parser.feed(b'event: message_stop\ndata: {"type":"message_stop"}\n\n')
    parser.finish()
    assert parser.complete is False
    assert (parser.input_tokens, parser.output_tokens) == (0, 0)


def test_openai_null_details_does_not_drop_usage():
    # SGLang and several OpenAI-compatible servers emit
    # "prompt_tokens_details": null; that is an absent detail object, not
    # malformed usage. Tokens must still be charged.
    parser = OpenAIUsageParser()
    parser.feed(
        b'data: {"usage":{"prompt_tokens":53,"completion_tokens":8,'
        b'"prompt_tokens_details":null}}\n\n'
    )
    parser.finish()
    assert parser.complete is True
    assert (parser.input_tokens, parser.output_tokens) == (53, 8)
    assert parser.cache_read_tokens == 0


def test_openai_cache_read_tokens():
    parser = OpenAIUsageParser()
    parser.feed(
        b'data: {"usage":{"prompt_tokens":8,"completion_tokens":9,'
        b'"prompt_tokens_details":{"cached_tokens":5}}}\n\n'
    )
    parser.finish()
    assert parser.cache_read_tokens == 5
    assert parser.cache_write_tokens == 0


def test_anthropic_latest_output_tokens_win():
    parser = AnthropicUsageParser()
    parser.feed(b'data: {"type":"message_start","message":{"usage":{"input_tokens":10}}}\n\n')
    parser.feed(b'data: {"type":"message_delta","usage":{"output_tokens":5}}\n\n')
    parser.feed(b'data: {"type":"message_delta","usage":{"output_tokens":20}}\n\n')
    parser.finish()
    assert parser.output_tokens == 20
    assert parser.input_tokens == 10


def test_keepalive_and_garbage_lines_are_ignored():
    parser = OpenAIUsageParser()
    parser.feed(b": keepalive\n\n")
    parser.feed(b"data: not-json\n\n")
    parser.feed(b"event: ping\n\n")
    parser.feed(b'data: {"usage":{"prompt_tokens":1,"completion_tokens":2}}\n\n')
    parser.finish()
    assert (parser.input_tokens, parser.output_tokens) == (1, 2)
    assert parser.complete is True


def test_crlf_line_endings():
    parser = AnthropicUsageParser()
    parser.feed(b'data: {"usage":{"input_tokens":5,"output_tokens":7}}\r\n\r\n')
    parser.finish()
    assert (parser.input_tokens, parser.output_tokens) == (5, 7)


def test_empty_parser_is_incomplete():
    for parser in (AnthropicUsageParser(), OpenAIUsageParser()):
        parser.finish()
        assert parser.complete is False
        assert (parser.input_tokens, parser.output_tokens) == (0, 0)


def test_openai_trailing_empty_usage_keeps_real_counts():
    # Some OpenAI-compatible proxies emit empty/zero usage chunks after the
    # real one; they must not erase the observed counts or completeness.
    parser = OpenAIUsageParser()
    parser.feed(
        b'data: {"usage":{"prompt_tokens":100,"completion_tokens":50,'
        b'"prompt_tokens_details":{"cached_tokens":7}}}\n\n'
    )
    parser.feed(b'data: {"usage":{}}\n\n')
    parser.feed(b'data: {"usage":{"prompt_tokens":0,"completion_tokens":0}}\n\n')
    parser.feed(b"data: [DONE]\n\n")
    parser.finish()
    assert (parser.input_tokens, parser.output_tokens) == (100, 50)
    assert parser.cache_read_tokens == 7
    assert parser.complete is True


def test_openai_zero_only_usage_is_incomplete():
    parser = OpenAIUsageParser()
    parser.feed(b'data: {"usage":{"prompt_tokens":0,"completion_tokens":0}}\n\n')
    parser.finish()
    assert parser.complete is False
    assert (parser.input_tokens, parser.output_tokens) == (0, 0)


def test_usage_total_excludes_cache_tokens():
    usage = Usage(input_tokens=10, output_tokens=5, cache_read_tokens=100, cache_write_tokens=2)
    assert usage.total == 15
