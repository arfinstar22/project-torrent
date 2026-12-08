"""Uji pembatalan queue helper secara ringan dengan mock Telegram."""
import asyncio
import importlib
from types import SimpleNamespace

import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import bot


class FakeStatus:
    def __init__(self): self.edits=[]
    async def edit_text(self, text): self.edits.append(text)


class FakeMessage:
    def __init__(self): self.responses=[]
    async def reply_text(self, text): self.responses.append(text)


def test_cancel_sets_active_signal_and_clears_queue(monkeypatch):
    async def run():
        chat_id=991122
        event=__import__('threading').Event()
        bot._active_cancel[chat_id]=event
        status=FakeStatus()
        queue=asyncio.Queue()
        queue.put_nowait((status, lambda *_: None))
        bot._queues[chat_id]=queue
        message=FakeMessage()
        message.chat=SimpleNamespace(id=chat_id)
        await bot._cancel(None, message)
        assert event.is_set()
        assert queue.empty()
        assert status.edits == ["⛔ Tugas antrean dibatalkan."]
        assert "tugas antrean juga dibatalkan" in message.responses[0]
        bot._active_cancel.pop(chat_id, None)
        bot._queues.pop(chat_id, None)
    asyncio.run(run())
