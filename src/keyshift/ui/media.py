"""Read-only Windows media metadata, independent of the audio route."""

import asyncio
import logging
from threading import Event, Thread


class MediaReader(Thread):
    def __init__(self):
        super().__init__(name="Windows media", daemon=True)
        self.done = Event()
        self.track = ("", "")

    def run(self) -> None:
        try:
            asyncio.run(self._poll())
        except Exception:
            logging.exception("Windows media session unavailable")

    async def _poll(self) -> None:
        from winrt.windows.media.control import (
            GlobalSystemMediaTransportControlsSessionManager as Manager,
        )
        while not self.done.is_set():
            try:
                manager = await Manager.request_async()
                session = manager.get_current_session()
                props = await session.try_get_media_properties_async() if session else None
                self.track = (props.title, props.artist) if props else ("", "")
            except (OSError, RuntimeError):
                self.track = ("", "")
                logging.debug("Could not read media session", exc_info=True)
            for _ in range(20):
                if self.done.is_set():
                    return
                await asyncio.sleep(.1)
