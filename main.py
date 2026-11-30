"""Private commands for the QQ 声桥 Windows voice engine."""
import os
from pathlib import Path

from astrbot.api import star
from astrbot.api.event import AstrMessageEvent, filter

from .callback import OwnerCallback


class Main(star.Star):
    def __init__(self, context):
        super().__init__(context)
        self.owner_callback = OwnerCallback(Path(os.environ["LOCALAPPDATA"]) / "LIFE-QQ")

    @filter.event_message_type(filter.EventMessageType.PRIVATE_MESSAGE, priority=20)
    async def handle(self, event: AstrMessageEvent):
        await self.owner_callback.handle(event)

    async def terminate(self):
        self.owner_callback.closed = True
