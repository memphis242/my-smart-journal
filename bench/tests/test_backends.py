import base64
import json

import httpx
import pytest

from msj_bench.backends import OpenAIBackend, RunPodLLM, WhisperBackend, parse_chat
from msj_bench.runpod_client import BenchmarkError, RunPodClient
from msj_bench.tasks import REVIEW_SCHEMA, messages_for


def test_llm_wire_format_local_and_runpod():
    requests = []
    reply = {"model": "actual-gguf", "choices": [{"message": {"content": '{"unsupported_claims": []}'}, "finish_reason": "stop"}],
             "usage": {"prompt_tokens": 40, "completion_tokens": 8}}
    def handler(request):
        requests.append(request)
        if request.url.host == "pod.test":
            return httpx.Response(200, json={"id": "job", "status": "COMPLETED", "output": reply, "executionTime": 50})
        return httpx.Response(200, json=reply)
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        pod = RunPodClient(http, api_key="offline-fake", endpoint_id="test", api_base="https://pod.test")
        messages = messages_for("review", "A source", candidate="A candidate")
        result = RunPodLLM(pod).generate(messages, max_tokens=77, schema=REVIEW_SCHEMA)
        local = OpenAIBackend(http, base_url="http://cpu.test/v1/").generate(messages, max_tokens=77, schema=REVIEW_SCHEMA)
    assert result.model == local.model == "actual-gguf"
    assert result.completion_tokens == 8
    body = json.loads(requests[0].content)["input"]
    assert body["openai_route"] == "/v1/chat/completions"
    assert body["openai_input"]["max_tokens"] == 77
    assert body["openai_input"]["extra_body"]["chat_template_kwargs"]["enable_thinking"] is False
    assert body["openai_input"]["response_format"]["json_schema"]["schema"] == REVIEW_SCHEMA
    local_body = json.loads(requests[1].content)
    assert local_body["chat_template_kwargs"]["enable_thinking"] is False
    assert "extra_body" not in local_body
    assert requests[1].url.path == "/v1/chat/completions"


def test_whisper_file_base64_and_url(tmp_path):
    path = tmp_path / "fake.wav"
    _written = path.write_bytes(b"fictional-offline-audio")
    bodies = []
    def handler(request):
        bodies.append(json.loads(request.content)["input"])
        return httpx.Response(200, json={"id": "job", "status": "COMPLETED", "output": {"segments": [{"text": " hello "}, {"text": "world"}]}})
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        backend = WhisperBackend(RunPodClient(http, api_key="offline-fake", endpoint_id="test"))
        assert backend.transcribe(path).text == "hello world"
        assert backend.transcribe("https://audio.test/clip.wav").text == "hello world"
    assert base64.b64decode(bodies[0]["audio_base64"]) == path.read_bytes()
    assert "audio" not in bodies[0]
    assert bodies[1]["audio"] == "https://audio.test/clip.wav"
    assert bodies[1]["model"] == "turbo"


@pytest.mark.parametrize("data", [{}, {"choices": []}, {"choices": [{"message": {"content": None}}]},
                                  {"choices": [{"message": {"content": "ok"}}], "usage": {"completion_tokens": -1}}])
def test_malformed_chat_is_error(data):
    with pytest.raises(BenchmarkError):
        parse_chat(data, 1)


def test_parse_chat_unwraps_runpod_list_output() -> None:
    from msj_bench.backends import parse_chat
    data = [{"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
             "model": "m", "usage": {"prompt_tokens": 3, "completion_tokens": 1}}]
    assert parse_chat(data, 0.1).text == "ok"


def _generation(text, **kwargs):
    from msj_bench.backends import Generation
    return Generation(text, "m", 1.0, **kwargs)


def test_thinking_evidence_from_reasoning_field_markup_and_token_count():
    from msj_bench.backends import thinking_evidence
    assert thinking_evidence(_generation('{"unsupported_claims": []}', completion_tokens=14)) is None
    assert thinking_evidence(_generation("A plain summary of the day.", completion_tokens=7)) is None
    assert "reasoning_content" in thinking_evidence(_generation("answer", reasoning_chars=120))
    assert "markup" in thinking_evidence(_generation("<think>hmm</think>answer"))
    assert "markup" in thinking_evidence(_generation("<|channel>thought\nplan<channel|>answer"))
    assert "completion tokens" in thinking_evidence(_generation("short answer", completion_tokens=300))
    # A reply that is only reasoning is still a parsed generation, so the caller can report it as thinking.
    spent = parse_chat({"choices": [{"message": {"content": None, "reasoning_content": "thinking..."}, "finish_reason": "length"}]}, 1)
    assert spent.text == "" and spent.reasoning_chars == 11


def test_llama_timings_and_server_metadata():
    def handler(request):
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "gemma-Q8_0.gguf", "meta": {"size": 123, "n_ctx_train": 131072, "vocab_type": "x"}}]})
        if request.url.path == "/props":
            return httpx.Response(200, json={"default_generation_settings": {"n_ctx": 16384}, "total_slots": 1,
                                             "model_path": "/secret/dir/gemma-Q8_0.gguf", "chat_template": "{{ t }}", "build_info": "b1"})
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                                         "timings": {"predicted_per_second": 91.5, "prompt_per_second": 2000}})
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        backend = OpenAIBackend(http, base_url="https://pod.test/v1", api_key="k")
        assert backend.served_models() == [{"id": "gemma-Q8_0.gguf", "size": 123, "n_ctx_train": 131072}]
        props = backend.server_props()
        generation = backend.generate([{"role": "user", "content": "x"}], max_tokens=5)
    assert props["model_file"] == "gemma-Q8_0.gguf" and props["n_ctx"] == 16384 and len(props["chat_template_sha256"]) == 64
    assert generation.decode_tokens_per_s == 91.5 and generation.prompt_tokens_per_s == 2000


def test_streamed_completion_is_reassembled_and_a_cut_stream_is_an_error():
    def events(*chunks, done=True):
        return "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks) + ("data: [DONE]\n\n" if done else "")
    parts = [{"model": "gemma", "choices": [{"delta": {"role": "assistant", "content": None}, "finish_reason": None}]},
             {"choices": [{"delta": {"reasoning_content": "hm"}, "finish_reason": None}]},
             {"choices": [{"delta": {"content": "Hello "}, "finish_reason": None}]},
             {"choices": [{"delta": {"content": "world"}, "finish_reason": None}]}]
    end = [{"choices": [{"delta": {}, "finish_reason": "stop"}]},
           {"choices": [], "usage": {"prompt_tokens": 9, "completion_tokens": 3}, "timings": {"predicted_per_second": 50}}]
    bodies = []
    replies = iter([httpx.Response(200, text=events(*parts, *end)), httpx.Response(200, text=events(*parts, done=False)),
                    httpx.Response(524, text="proxy timeout")])
    def handler(request):
        bodies.append(json.loads(request.content))
        return next(replies)
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        backend = OpenAIBackend(http, base_url="http://pod.test/v1", stream=True)
        generation = backend.generate([{"role": "user", "content": "x"}], max_tokens=5)
        with pytest.raises(BenchmarkError, match="without a finish_reason"):
            backend.generate([{"role": "user", "content": "x"}], max_tokens=5)
        with pytest.raises(BenchmarkError, match="524.*--stream"):
            backend.generate([{"role": "user", "content": "x"}], max_tokens=5)
    assert bodies[0]["stream"] is True and bodies[0]["stream_options"] == {"include_usage": True}
    assert (generation.text, generation.model, generation.completion_tokens, generation.finish_reason) == ("Hello world", "gemma", 3, "stop")
    assert generation.reasoning_chars == 2 and generation.decode_tokens_per_s == 50 and generation.first_token_s is not None


def test_stream_error_event_and_malformed_choices_are_benchmark_errors():
    def sse(*chunks):
        return httpx.Response(200, text="".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks))
    start = {"choices": [{"delta": {"content": "Hel"}, "finish_reason": None}]}
    replies = iter([sse(start, {"error": {"code": 500, "type": "server_error", "message": "context size exceeded " + "x" * 900}}),
                    sse(start, {"choices": "oops"}), sse(start, {"choices": [{"delta": "oops"}]}),
                    sse(start, {"choices": [{"delta": {}, "finish_reason": 7}]})])
    with httpx.Client(transport=httpx.MockTransport(lambda request: next(replies))) as http:
        backend = OpenAIBackend(http, base_url="http://pod.test/v1", stream=True)
        with pytest.raises(BenchmarkError, match="mid-stream after 1 content events: code=500; type=server_error; message=context size") as raised:
            backend.generate([{"role": "user", "content": "x"}], max_tokens=5)
        assert len(str(raised.value)) < 420
        for pattern in ("malformed choices", "malformed choices", "finish_reason"):
            with pytest.raises(BenchmarkError, match=pattern):
                backend.generate([{"role": "user", "content": "x"}], max_tokens=5)


def test_served_model_paths_are_reduced_to_file_names():
    ids = ["/workspace/models/private/gemma-Q8_0.gguf", "models/sub/qwen-BF16.gguf", "C:\\models\\x.gguf", "unsloth/gemma-4-26B-A4B-it-GGUF:Q8_0", "local"]
    handler = lambda request: httpx.Response(200, json={"data": [{"id": model} for model in ids]})
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        listed = [row["id"] for row in OpenAIBackend(http, base_url="http://pod.test/v1").served_models()]
    assert listed == ["gemma-Q8_0.gguf", "qwen-BF16.gguf", "x.gguf", "unsloth/gemma-4-26B-A4B-it-GGUF:Q8_0", "local"]


def test_reasoning_effort_replaces_the_thinking_switch_and_is_parsed_from_usage():
    from msj_bench.backends import chat_body, visible_answer
    messages = [{"role": "user", "content": "x"}]
    body = chat_body(messages, "m", 10, None, passthrough=False, reasoning_effort="low")
    assert body["chat_template_kwargs"] == {"reasoning_effort": "low"} and body["reasoning_effort"] == "low"
    bare = chat_body(messages, "m", 10, None, passthrough=False, reasoning_effort="low", template_kwargs=False)
    assert bare["reasoning_effort"] == "low" and "chat_template_kwargs" not in bare
    wrapped = chat_body(messages, "m", 10, None, passthrough=True, reasoning_effort="xhigh")
    assert wrapped["extra_body"]["chat_template_kwargs"] == {"reasoning_effort": "xhigh"}
    generation = parse_chat({"choices": [{"message": {"content": "A", "reasoning_content": "abc"}, "finish_reason": "length"}],
                             "usage": {"completion_tokens": 50, "completion_tokens_details": {"reasoning_tokens": 40}}}, 1)
    assert generation.reasoning_tokens == 40 and generation.reasoning_chars == 3 and generation.text == "A"
    assert visible_answer("<think>plan</think>\nAnswer") == "Answer"
    assert visible_answer("plan</think>Answer") == "Answer"
    assert visible_answer("<|channel>thought\nplan<channel|>Answer") == "Answer"
    assert visible_answer("Plain answer") == "Plain answer"


def test_sampling_parameters_are_sent_only_when_set_and_extensions_follow_the_backend():
    from msj_bench.backends import chat_body
    messages = [{"role": "user", "content": "hi"}]
    plain = chat_body(messages, "m", 10, None, passthrough=False)
    assert plain["temperature"] == 0 and not {"top_p", "top_k", "min_p", "presence_penalty", "repeat_penalty"} & set(plain)
    sampling = {"temperature": 1.0, "top_p": 0.95, "top_k": 64, "min_p": 0.05, "presence_penalty": 1.5, "repeat_penalty": 1.1}
    direct = chat_body(messages, "m", 10, None, passthrough=False, sampling=sampling)
    assert {key: direct[key] for key in sampling} == sampling
    wrapped = chat_body(messages, "m", 10, None, passthrough=True, sampling=sampling)
    assert (wrapped["temperature"], wrapped["top_p"], wrapped["presence_penalty"]) == (1.0, 0.95, 1.5)
    assert wrapped["extra_body"]["top_k"] == 64 and wrapped["extra_body"]["min_p"] == 0.05 and wrapped["extra_body"]["repeat_penalty"] == 1.1
    assert not {"top_k", "min_p", "repeat_penalty"} & set(wrapped)
    assert wrapped["extra_body"]["chat_template_kwargs"] == {"enable_thinking": False}


def test_visible_answer_handles_harmony_and_leaves_json_strings_alone():
    from msj_bench.backends import visible_answer
    harmony = "<|channel|>analysis<|message|>plan the answer<|end|><|start|>assistant<|channel|>final<|message|>The answer.<|return|>"
    assert visible_answer(harmony) == "The answer."
    assert visible_answer("<think>plan</think>\n{\"a\": 1}") == "{\"a\": 1}"
    assert visible_answer("<think>a</think><think>b</think>Answer") == "Answer"
    quoted = json.dumps({"text": "Explained the <think> tag and </think> handling in the parser."})
    assert visible_answer(quoted) == quoted
    truncated = '{"text": "Explained the </think> handling'
    assert visible_answer(truncated) == truncated
    assert visible_answer("Intro line\n<think>aside</think>\nBody") == "Intro line\nBody"
    assert visible_answer("Mentions <think> inline") == "Mentions  inline"
