"""Um laço com relógio simulado: sem nada para fazer, o tempo pula para o próximo prazo. As ``DnsThreads`` fazem o papel de um
``ThreadPoolExecutor`` nesse relógio, com o mesmo limite: a consulta que começou não é cancelada e segura a thread até terminar."""

from __future__ import annotations

import asyncio
import selectors
from concurrent.futures import Future


class _Clock(selectors.DefaultSelector):
    now = 0.0

    def select(self, timeout=None):
        if timeout is None:
            raise AssertionError("o laço ficou parado: ninguém tem prazo nem trabalho")
        self.now += max(0.0, timeout)
        return super().select(0)


class SimulatedLoop(asyncio.SelectorEventLoop):
    def __init__(self):
        self._clock = _Clock()
        super().__init__(self._clock)

    def time(self):
        return self._clock.now


def simulated_run(scene):
    return asyncio.run(scene, loop_factory=SimulatedLoop)


class DnsThreads:
    """``seconds_of``: quanto demora a consulta que acabou de começar."""

    def __init__(self, threads, seconds_of):
        self.free, self.seconds_of, self.line = threads, seconds_of, []

    def submit(self, ask):
        future = Future()
        self.line.append((future, ask))
        self._start()
        return future

    def _start(self):
        while self.free and self.line:
            future, ask = self.line.pop(0)
            if not future.set_running_or_notify_cancel():
                continue
            self.free -= 1
            answer = ask()
            asyncio.get_running_loop().call_later(self.seconds_of(), self._end, future, answer)

    def _end(self, future, answer):
        self.free += 1
        future.set_result(answer)
        self._start()
