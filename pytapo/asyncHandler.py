import asyncio
import threading


class AsyncHandler:
    def __init__(self, hass):
        self.hass = hass
        self._loop = None
        self._lock = threading.RLock()
        pass

    def executeAndClose(self, job, *args):
        """Run job, then close our loop. The next job opens a new one."""
        with self._lock:
            try:
                return self.executeAsyncExecutorJob(job, *args)
            finally:
                if self._loop is not None and not self._loop.is_running():
                    self._loop.close()
                    self._loop = None

    def executeAsyncExecutorJob(self, job, *args):
        if self.hass is None:
            # reuse a dedicated loop so kasa aiohttp sessions stay alive between calls
            # ensure single-threaded access to the loop to avoid "event loop already running"
            with self._lock:
                if self._loop is None or self._loop.is_closed():
                    self._loop = asyncio.new_event_loop()
                try:
                    asyncio.set_event_loop(self._loop)
                    return self._loop.run_until_complete(job(*args))
                finally:
                    asyncio.set_event_loop(None)
        else:
            return asyncio.run_coroutine_threadsafe(job(*args), self.hass.loop).result()
