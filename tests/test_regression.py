"""旧行为回归：真实调用 MemeSender 的 resp / on_decorating_result / _send_memes_streaming。

不复制模拟逻辑，直接构造最小 fake 依赖调用真实方法。
"""

import os
import types

import pytest

from astrbot.core.agent_output_content import chain_from_content, content_from_chain
from astrbot.core.message.components import Plain
from astrbot.core.message.message_event_result import MessageChain, ResultContentType

from astrbot_plugin_meme_manager.config import MEMES_DIR
from astrbot_plugin_meme_manager.main import MemeSender


class FakeEvent:
    def __init__(self, result=None, text=""):
        self._result = result
        self._text = text
        self.extras = {}
        self.unified_msg_origin = "test:friend:1"
        self.sent = []

    def get_result(self):
        return self._result

    def get_message_str(self):
        return self._text

    def set_extra(self, key, value):
        self.extras[key] = value

    def get_extra(self, key, default=None):
        return self.extras.get(key, default)

    def get_platform_name(self):
        return "test"

    async def send(self, chain):
        self.sent.append(chain)


class FakeContext:
    def __init__(self):
        self.sent = []
        self.provider_manager = types.SimpleNamespace(personas=[{"prompt": "人格"}])

    async def send_message(self, umo, chain):
        self.sent.append(chain)


def make_sender(tmp_meme=True, **overrides):
    """绕过 __init__ 构造最小可用的 MemeSender。"""
    sender = MemeSender.__new__(MemeSender)
    sender.config = {
        "enable_alternative_markup": True,
        "enable_repeated_emotion_detection": False,
        "enable_loose_emotion_matching": False,
        "high_confidence_emotions": [],
    }
    sender.remove_invalid_alternative_markup = False
    sender.category_mapping = {"happy": "开心", "sad": "难过"}
    sender.max_emotions_per_message = 2
    sender.emotion_llm_enabled = False
    sender.found_emotions = []
    sender.emotions_probability = 100
    sender.send_meme_when_empty = True
    sender.always_send_meme_when_empty = True
    sender.enable_mixed_message = True
    sender.mixed_message_probability = 100
    sender.convert_static_to_gif = False
    sender.streaming_compatibility = True
    sender.content_cleanup_rule = "&&[a-zA-Z]*&&"
    sender.context = FakeContext()
    for k, v in overrides.items():
        setattr(sender, k, v)
    return sender


@pytest.fixture()
def happy_dir(make_image):
    path = os.path.join(str(MEMES_DIR), "happy")
    os.makedirs(path, exist_ok=True)
    with open(os.path.join(path, "t.png"), "wb") as f:
        f.write(make_image("PNG"))
    yield path


def make_response(text):
    return types.SimpleNamespace(completion_text=text, result_chain=None)


# ---------- resp：Anthropic 纯表情修复 ----------

@pytest.mark.asyncio
async def test_pure_emoji_reply_survives_runtime_roundtrip(happy_dir):
    """纯表情占位穿过 4.30 输出转换后，装饰阶段仍能补入图片。"""
    sender = make_sender()
    event = FakeEvent()
    response = make_response("&&happy&&")
    await sender.resp(event, response)

    assert event.get_extra("meme_manager_emotions") == ["happy"]
    assert response.completion_text == ""
    assert response.result_chain is not None
    assert event.get_extra("meme_manager_empty_meme_reply") is True

    portable = content_from_chain(response.result_chain)
    restored = chain_from_content(portable)
    assert len(restored.chain) == 1

    event._result = types.SimpleNamespace(
        result_content_type=ResultContentType.LLM_RESULT,
        chain=restored.chain,
    )
    await sender.on_decorating_result(event)
    assert any(not isinstance(component, Plain) for component in event._result.chain)


@pytest.mark.asyncio
async def test_empty_or_thinking_only_no_meme():
    """纯空 / 仅思考内容不凭空加图。"""
    sender = make_sender()
    event = FakeEvent()
    response = make_response("<thinking>在想事情</thinking>")
    await sender.resp(event, response)
    assert sender.found_emotions == []
    assert response.result_chain is None  # 没有触发补链
    assert event.get_extra("meme_manager_empty_meme_reply") is False


@pytest.mark.asyncio
async def test_normal_text_with_tag_keeps_text():
    sender = make_sender()
    event = FakeEvent()
    response = make_response("你好呀 &&happy&& 世界")
    await sender.resp(event, response)
    assert event.get_extra("meme_manager_emotions") == ["happy"]
    assert "你好呀" in response.completion_text
    assert "&&" not in response.completion_text
    assert event.get_extra("meme_manager_empty_meme_reply") is False


# ---------- on_decorating_result：非流式选图 ----------

@pytest.mark.asyncio
async def test_decorating_adds_image_with_probability(happy_dir, monkeypatch):
    sender = make_sender()
    monkeypatch.setattr("random.randint", lambda a, b: 1)  # 必中概率

    result = types.SimpleNamespace(
        result_content_type=None, chain=[Plain("正文内容")]
    )
    event = FakeEvent(result=result)
    event.set_extra("meme_manager_emotions", ["happy"])
    await sender.on_decorating_result(event)

    chain = result.chain
    has_image = any(
        not isinstance(c, Plain) for c in chain
    )
    assert has_image  # 图片被混入消息链
    assert event.get_extra("meme_manager_emotions") == []  # 处理后清空


@pytest.mark.asyncio
async def test_decorating_respects_probability_zero(happy_dir, monkeypatch):
    sender = make_sender()
    sender.emotions_probability = 1
    monkeypatch.setattr("random.randint", lambda a, b: 100)  # 必不中

    result = types.SimpleNamespace(
        result_content_type=None, chain=[Plain("正文内容")]
    )
    event = FakeEvent(result=result)
    event.set_extra("meme_manager_emotions", ["happy"])
    await sender.on_decorating_result(event)

    assert all(isinstance(c, Plain) for c in result.chain)  # 没有图片
    assert event.get_extra("meme_manager_delivery") is None


@pytest.mark.parametrize("first_delivered", [False, True])
@pytest.mark.asyncio
async def test_separate_meme_requires_its_own_output_delivery(happy_dir, first_delivered):
    sender = make_sender(enable_mixed_message=False)
    event = FakeEvent(types.SimpleNamespace(result_content_type=None, chain=[Plain("第一条")]))
    event.set_extra("meme_manager_emotions", ["happy"])
    await sender.on_decorating_result(event)
    if first_delivered:
        await sender.after_message_sent(event)
        await sender.after_message_sent(event)
    event._result = types.SimpleNamespace(result_content_type=None, chain=[Plain("第二条")])
    await sender.on_decorating_result(event)
    await sender.after_message_sent(event)
    assert len(sender.context.sent) == int(first_delivered)


@pytest.mark.asyncio
async def test_meme_is_claimed_by_its_output_not_an_earlier_one(happy_dir, monkeypatch):
    from astrbot.core.agent.events import MessageCompleted, TurnFinished, TurnResult
    from astrbot.core.agent.output import PlainOutput
    from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
    from astrbot.core.agent.runtime import AgentInput, AgentPermissions, AgentTurn
    from astrbot.core.agent_output import present_turn
    from astrbot.core.message.message_event_result import MessageEventResult
    from astrbot.core.provider.entities import LLMResponse
    from astrbot_plugin_meme_manager import output_identity

    sender = make_sender()
    monkeypatch.setattr("random.randint", lambda a, b: 1)
    event = FakeEvent()
    response = LLMResponse(role="assistant", completion_text="后一条 &&happy&&")

    async def run_hook(_runner, response):
        await sender.resp(event, response)

    monkeypatch.setattr(ToolLoopAgentRunner, "_complete_with_assistant_response", run_hook)
    patches = output_identity.install(sender)
    try:
        runner = ToolLoopAgentRunner()
        runner.run_context = types.SimpleNamespace(context=types.SimpleNamespace(event=event))
        runner._message_id = "later"
        await runner._complete_with_assistant_response(response)
        turn = AgentTurn(types.SimpleNamespace(id="same", runtime_name="astrbot"), AgentInput(event=event, permissions=AgentPermissions()))
        turn.emit(MessageCompleted(message_id="earlier", content=(PlainOutput(text="前一条"),)))
        turn.emit(MessageCompleted(message_id="later", content=(PlainOutput(text=response.completion_text),)))
        turn.emit(TurnFinished(result=TurnResult()))
        presence = []
        async for chain in present_turn(turn, streaming=False):
            event._result = MessageEventResult(chain=chain.chain, result_content_type=ResultContentType.LLM_RESULT)
            await sender.on_decorating_result(event)
            presence.append(any(not isinstance(part, Plain) for part in event._result.chain))
        assert presence == [False, True]
    finally:
        output_identity.restore(patches)


# ---------- _send_memes_streaming：流式选图 ----------

@pytest.mark.parametrize("cancelled", [False, True])
@pytest.mark.asyncio
async def test_native_stream_terminal_controls_meme_delivery(happy_dir, cancelled):
    from astrbot.core.agent.events import TurnFinished, TurnResult, TurnStatus
    from astrbot.core.agent.output import PlainOutput
    from astrbot.core.agent.runtime import AgentInput, AgentPermissions, AgentTurn
    from astrbot.core.agent_output import present_turn
    from astrbot.core.message.message_event_result import MessageEventResult
    from astrbot_plugin_meme_manager import output_identity

    sender = make_sender()
    event = FakeEvent()
    event.set_extra("meme_manager_outputs", {"last": (["happy"], False)})
    turn = AgentTurn(types.SimpleNamespace(id="stream", runtime_name="astrbot"), AgentInput(
        event=event, permissions=AgentPermissions(),
    ))
    patches = output_identity.install(sender)
    try:
        status = TurnStatus.CANCELLED if cancelled else TurnStatus.COMPLETED
        turn.emit(TurnFinished(result=TurnResult(status=status, content=(PlainOutput(text="已经生成"),))))
        async for _ in present_turn(turn, streaming=True):
            pass
        event._result = MessageEventResult(
            chain=[Plain("已经生成")], result_content_type=ResultContentType.STREAMING_FINISH,
        )
        await sender.on_decorating_result(event)
        assert len(sender.context.sent) == int(not cancelled)
        assert event.get_extra("meme_manager_outputs") is None
    finally:
        output_identity.restore(patches)


@pytest.mark.parametrize("send_empty,expected", [(False, "happy"), (True, "sad")])
@pytest.mark.asyncio
async def test_streaming_applies_empty_reply_policy_to_each_output(happy_dir, make_image, monkeypatch, send_empty, expected):
    from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
    from astrbot.core.message.message_event_result import MessageEventResult
    from astrbot_plugin_meme_manager import output_identity

    sad = os.path.join(os.path.dirname(happy_dir), "sad")
    os.makedirs(sad, exist_ok=True)
    with open(os.path.join(sad, "t.png"), "wb") as file:
        file.write(make_image("PNG"))
    monkeypatch.setattr("random.randint", lambda a, b: 100)
    sender = make_sender(send_meme_when_empty=send_empty, emotions_probability=1 if send_empty else 100)
    event = FakeEvent()

    async def run_hook(_runner, response):
        await sender.resp(event, response)

    monkeypatch.setattr(ToolLoopAgentRunner, "_complete_with_assistant_response", run_hook)
    patches = output_identity.install(sender)
    try:
        runner = ToolLoopAgentRunner()
        runner.run_context = types.SimpleNamespace(context=types.SimpleNamespace(event=event))
        for output_id, text in [("first", "正常正文 &&happy&&"), ("last", "&&sad&&")]:
            runner._message_id = output_id
            await runner._complete_with_assistant_response(make_response(text))
        event._result = MessageEventResult([Plain("正常正文")], result_content_type=ResultContentType.STREAMING_FINISH)
        await sender.on_decorating_result(event)
        await sender.on_decorating_result(event)
        assert len(sender.context.sent) == 1
        assert f"/{expected}/" in sender.context.sent[0].chain[0].file
    finally:
        output_identity.restore(patches)


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_close_between_memes_stops_remaining_images(happy_dir, make_image, streaming):
    sad = os.path.join(os.path.dirname(happy_dir), "sad")
    os.makedirs(sad, exist_ok=True)
    with open(os.path.join(sad, "t.png"), "wb") as file:
        file.write(make_image("PNG"))
    sender = make_sender(max_emotions_per_message=2)
    event = FakeEvent()
    original = sender.context.send_message

    async def close_after_first(umo, chain):
        await original(umo, chain)
        sender._meme_closed = True

    sender.context.send_message = close_after_first
    if streaming:
        await sender._send_memes_streaming(event, force_send=True, found_emotions=["happy", "sad"])
    else:
        event.set_extra("meme_manager_delivery", (event.get_result(), [Plain("a"), Plain("b")], []))
        await sender.after_message_sent(event)
    assert len(sender.context.sent) == 1


@pytest.mark.asyncio
async def test_streaming_sends_image_once(happy_dir, monkeypatch):
    sender = make_sender()
    monkeypatch.setattr("random.randint", lambda a, b: 1)

    event = FakeEvent()
    event.set_extra("meme_manager_emotions", ["happy"])
    import asyncio

    entered, release = asyncio.Event(), asyncio.Event()
    original_send = sender.context.send_message

    async def blocked_send(umo, chain):
        await original_send(umo, chain)
        entered.set()
        await release.wait()

    sender.context.send_message = blocked_send
    first = asyncio.create_task(sender._send_memes_streaming(event, force_send=False))
    await entered.wait()
    duplicate = asyncio.create_task(sender._send_memes_streaming(event, force_send=False))
    release.set()
    await asyncio.gather(first, duplicate)

    assert len(sender.context.sent) == 1
    assert event.get_extra("meme_manager_emotions") == []


@pytest.mark.asyncio
async def test_streaming_skips_on_probability(happy_dir, monkeypatch):
    sender = make_sender()
    sender.emotions_probability = 1
    monkeypatch.setattr("random.randint", lambda a, b: 100)

    event = FakeEvent()
    event.set_extra("meme_manager_emotions", ["happy"])
    await sender._send_memes_streaming(event, force_send=False)
    assert sender.context.sent == []


@pytest.mark.asyncio
async def test_streaming_force_send_for_empty_reply(happy_dir, monkeypatch):
    sender = make_sender()
    sender.emotions_probability = 1
    monkeypatch.setattr("random.randint", lambda a, b: 100)

    event = FakeEvent()
    event.set_extra("meme_manager_emotions", ["happy"])
    await sender._send_memes_streaming(event, force_send=True)  # 纯表情回复必发
    assert len(sender.context.sent) == 1
