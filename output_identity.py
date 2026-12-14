from contextlib import aclosing
from contextvars import ContextVar
from weakref import ref

_RESPONSE = ContextVar("meme_response_identity", default=None)
_PRESENTATION = ContextVar("meme_presentation_identity", default=None)


def response_identity(plugin, event, response):
    value = _RESPONSE.get()
    if value is not None and value[0] is plugin and value[1] is event and value[2] is response:
        return value[3]
    return None


def presentation_identity(plugin, event):
    value = _PRESENTATION.get()
    if value is None or value[0] is not plugin or value[1] is not event:
        return None, None
    return value[2], value[3]


def install(owner):
    try:
        from astrbot.core.agent.events import TurnFinished, TurnStatus
        from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
        from astrbot.core.agent.runtime import AgentTurn
    except ImportError:
        return []
    complete = getattr(ToolLoopAgentRunner, "_complete_with_assistant_response", None)
    events = getattr(AgentTurn, "events", None)
    if not callable(complete) or not callable(events):
        return []
    owner_ref = ref(owner)

    async def complete_response(runner, response):
        plugin = owner_ref()
        if plugin is None or getattr(plugin, "_meme_closed", False):
            return await complete(runner, response)
        event = getattr(getattr(runner.run_context, "context", None), "event", None)
        token = _RESPONSE.set((plugin, event, response, getattr(runner, "_message_id", None)))
        try:
            return await complete(runner, response)
        finally:
            _RESPONSE.reset(token)

    async def present_events(turn):
        async with aclosing(events(turn)) as stream:
            async for item in stream:
                payload = item.payload
                plugin, event = owner_ref(), turn.input.event
                if (
                    plugin is not None and not getattr(plugin, "_meme_closed", False)
                    and isinstance(payload, TurnFinished) and payload.result.status != TurnStatus.COMPLETED
                ):
                    event.set_extra("meme_manager_outputs", None)
                    event.set_extra("meme_manager_emotions", [])
                    event.set_extra("meme_manager_empty_meme_reply", False)
                token = _PRESENTATION.set((
                    plugin, event, payload.type,
                    getattr(payload, "message_id", None),
                ))
                try:
                    yield item
                finally:
                    # The host can close the generator in a different task.
                    try:
                        _PRESENTATION.reset(token)
                    except ValueError:
                        pass

    ToolLoopAgentRunner._complete_with_assistant_response = complete_response
    AgentTurn.events = present_events
    return [
        (ToolLoopAgentRunner, "_complete_with_assistant_response", complete, complete_response),
        (AgentTurn, "events", events, present_events),
    ]


def restore(patches):
    for owner, name, original, wrapper in patches:
        if getattr(owner, name, None) is wrapper:
            setattr(owner, name, original)
