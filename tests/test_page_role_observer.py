import asyncio
import json
from collections import defaultdict
from types import SimpleNamespace

from playwright_auto.role_runtime.page_observer import observer_for
from test_role_listen import permission


class Page:
    def __init__(self):
        self.url = "https://chatgpt.com/c/chat"
        self.listeners = defaultdict(list)
        self.main_frame = object()
    def on(self, name, callback):
        self.listeners[name].append(callback)
    def remove_listener(self, name, callback):
        if callback in self.listeners[name]:
            self.listeners[name].remove(callback)


def test_live_request_lifecycle_counts_open_backend_even_without_any_bytes():
    page = Page()
    observer = observer_for(page)
    request = SimpleNamespace(
        method="POST",
        url="https://chatgpt.com/backend-api/f/conversation",
    )
    observer._on_request(request)
    observed = observer.observation()
    assert observed["live_request_seen"] is True
    assert observed["active_live_request_count"] == 1
    assert observed["diagnostics"].get("observations", 0) == 0
    observer._on_failed_request(request)
    assert observer.observation()["active_live_request_count"] == 0
    assert observer.observation()["diagnostics"]["live_request_failed"] == 1

    observer._on_request(request)
    observer._spawn = lambda coroutine: coroutine.close()
    observer._on_finished(request)
    assert observer.observation()["active_live_request_count"] == 0


def test_page_observer_is_shared_without_active_request_scope():
    page = Page()
    first = observer_for(page)
    second = observer_for(page)
    assert first is second
    first.attach()
    second.attach()
    assert len(page.listeners["requestfinished"]) == 1
    first.publish({"permission_action": {"type": "allow", "target_message_id": "call"}}, epoch=0, source="test")
    assert second.observation()["permission_action"]["target_message_id"] == "call"
    first.close()
    assert page.listeners["requestfinished"] == []


def test_late_requestless_permission_does_not_depend_on_original_user():
    page = Page()
    observer = observer_for(page)
    observer._on_request(SimpleNamespace(method="POST", url="https://chatgpt.com/backend-api/f/conversation"))
    observer.publish({"conversation_id": "chat", "permission_action": {"type": "allow", "target_message_id": "tool-continuation"}}, epoch=0, source="test")
    assert observer.observation()["permission_action"]["target_message_id"] == "tool-continuation"


def test_other_conversation_and_old_document_are_not_applied():
    page = Page()
    observer = observer_for(page)
    observer.publish({"conversation_id": "foreign", "permission_action": {"type": "allow", "target_message_id": "other"}}, epoch=0, source="test")
    assert observer.observation()["permission_action"] is None
    page.url = "https://chatgpt.com/c/new"
    observer._on_navigation(page.main_frame)
    observer.publish({"permission_action": {"type": "allow", "target_message_id": "late"}}, epoch=0, source="test")
    assert observer.observation()["permission_action"] is None


def test_provisional_url_resolution_does_not_discard_first_live_allow():
    page = Page()
    page.url = "https://chatgpt.com/c/WEB:temporary"
    observer = observer_for(page)
    observer.publish({"conversation_id": "canonical", "permission_action": {"type": "allow", "target_message_id": "first"}}, epoch=0, source="test")
    page.url = "https://chatgpt.com/c/canonical"
    observer._on_navigation(page.main_frame)
    assert observer.observation()["permission_action"]["target_message_id"] == "first"


def test_history_is_saved_as_info_not_an_auto_action():
    async def run():
        page = Page()
        observer = observer_for(page)
        class Response:
            status = 200
            async def body(self):
                return json.dumps({"messages": [permission()]}).encode()
        class Request:
            async def response(self):
                return Response()
        await observer._read_finished(Request(), "history", 0)
        assert observer.info["messages"]
        assert observer.observation()["permission_action"] is None
        assert observer.observation()["response"] is None
    asyncio.run(run())


def test_cleared_permission_is_not_replayed_from_whole_body_fallback():
    page = Page()
    observer = observer_for(page)
    value = {"permission_action": {"type": "allow", "target_message_id": "a", "remember_answer": True}}
    observer.publish(value, epoch=0, source="network_chunk")
    observer.clear_permission()
    observer.publish(value, epoch=0, source="response_body")
    assert observer.observation()["permission_action"] is None


def test_hybrid_wait_wakes_on_network_without_detaching_listener():
    async def run():
        page = Page()
        observer = observer_for(page)
        observer.attach()
        observer.network_wake.set()
        assert await observer.wait(0.005) is True
        assert observer.attached
    asyncio.run(run())


def test_terminal_response_closes_stale_streaming_status():
    page = Page()
    observer = observer_for(page)
    observer._on_request(
        SimpleNamespace(method="POST", url="https://chatgpt.com/backend-api/f/conversation")
    )
    assert observer.observation()["status"] == "IS_STREAMING"

    observer.publish(
        {
            "conversation_id": "chat",
            "response": {
                "role": "assistant",
                "message_id": "answer",
                "turn_id": "turn",
                "text": '{"route":"REVIEW"}',
                "actions": [],
                "image_count": 0,
            },
        },
        epoch=0,
        source="network_chunk",
    )

    evidence = observer.observation()
    assert evidence["status"] == "COMPLETE"
    assert evidence["response"]["text"] == '{"route":"REVIEW"}'


def test_accept_boundary_clears_stale_response_status_and_old_epoch():
    page = Page()
    observer = observer_for(page)
    observer._on_request(
        SimpleNamespace(method="POST", url="https://chatgpt.com/backend-api/f/conversation")
    )
    observer.publish(
        {
            "conversation_id": "chat",
            "response": {
                "role": "assistant",
                "message_id": "answer",
                "turn_id": "turn",
                "text": '{"route":"REVIEW"}',
                "actions": [],
                "image_count": 0,
            },
        },
        epoch=0,
        source="network_chunk",
    )
    assert observer.observation()["status"] == "COMPLETE"
    observer.clear_response_state()
    evidence = observer.observation()
    assert evidence["status"] is None
    assert evidence["response"] is None
    assert evidence["messages"] == []
    observer.publish({"status": "IS_STREAMING"}, epoch=0, source="network_chunk")
    assert observer.observation()["status"] is None


def test_explicit_failure_is_not_overwritten_by_terminal_response():
    page = Page()
    observer = observer_for(page)
    observer.publish(
        {
            "status": "FAILURE",
            "response": {
                "role": "assistant",
                "message_id": "answer",
                "turn_id": "turn",
                "text": '{"route":"REVIEW"}',
                "actions": [],
                "image_count": 0,
            },
        },
        epoch=0,
        source="test",
    )
    assert observer.observation()["status"] == "FAILURE"


def test_empty_finish_and_failed_stream_clear_stale_streaming_status():
    from playwright_auto.role_runtime.listen import ConversationDecoder

    page = Page()
    observer = observer_for(page)
    observer._on_request(
        SimpleNamespace(method="POST", url="https://chatgpt.com/backend-api/f/conversation")
    )
    assert observer.observation()["status"] == "IS_STREAMING"

    # Empty stream closes cleanly with no response payload -> status must settle.
    observer.streams["req-empty"] = {
        "decoder": ConversationDecoder(),
        "epoch": observer.epoch,
        "pending": [],
        "ready": True,
    }
    observer._finish_stream("req-empty")
    assert observer.observation()["status"] is None

    # Failed stream request after IS_STREAMING must also clear IS_STREAMING.
    observer._on_request(
        SimpleNamespace(method="POST", url="https://chatgpt.com/backend-api/f/conversation")
    )
    assert observer.observation()["status"] == "IS_STREAMING"
    observer.streams["req-fail"] = {
        "decoder": ConversationDecoder(),
        "epoch": observer.epoch,
        "pending": [],
        "ready": True,
    }
    observer._on_failed({"requestId": "req-fail"})
    assert observer.observation()["status"] is None
