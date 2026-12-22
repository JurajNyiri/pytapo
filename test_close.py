"""Offline tests: closing a controller releases the event loop it created."""

import asyncio
import threading

from pytapo import Tapo
from pytapo.asyncHandler import AsyncHandler


async def current_loop():
    return asyncio.get_running_loop()


class FakeTransport:
    async def close(self):
        self.loop = asyncio.get_running_loop()


def make_tapo(hass=None):
    tapo = Tapo.__new__(Tapo)
    tapo.asyncHandler = AsyncHandler(hass)
    tapo.transport = FakeTransport()
    return tapo


def test_close_closes_our_loop():
    tapo = make_tapo()
    loop = tapo.asyncHandler.executeAsyncExecutorJob(current_loop)
    tapo.close()
    assert tapo.transport.loop is loop
    assert loop.is_closed()


def test_close_twice_and_use_after_close():
    tapo = make_tapo()
    tapo.close()
    tapo.close()
    assert tapo.transport.loop.is_closed()
    loop = tapo.asyncHandler.executeAsyncExecutorJob(current_loop)
    assert not loop.is_closed()
    tapo.close()
    assert loop.is_closed()


def test_close_leaves_hass_loop_running():
    class FakeHass:
        loop = asyncio.new_event_loop()

    thread = threading.Thread(target=FakeHass.loop.run_forever)
    thread.start()
    try:
        tapo = make_tapo(FakeHass())
        tapo.close()
        assert tapo.transport.loop is FakeHass.loop
        assert FakeHass.loop.is_running()
    finally:
        FakeHass.loop.call_soon_threadsafe(FakeHass.loop.stop)
        thread.join()
        FakeHass.loop.close()
