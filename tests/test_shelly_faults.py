"""Read a made-up Shelly on this computer that answers in a wrong way."""

from __future__ import annotations

import socket
import tempfile
import threading
import time
import unittest
from collections.abc import Callable
from contextlib import suppress
from unittest.mock import patch

from test_app import APP
from test_meter_reader_thread import make_monitor

BODY = b'{"id":0,"voltage":230.0,"freq":50.0}'
TIMEOUT = 0.2
# Half of the wait for the next piece, so the usual timeout never ends it.
PAUSE = TIMEOUT / 2


def response(body: bytes) -> bytes:
    """Return a complete HTTP answer with this body."""

    return b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(body) + body


def send(data: bytes) -> Callable[[socket.socket], None]:
    """Send the data and close the connection."""

    return lambda client: client.sendall(data)


def send_and_hang(data: bytes) -> Callable[[socket.socket], None]:
    """Send the data and stay silent until the reader gives up."""

    def answer(client: socket.socket) -> None:
        """Wait for the reader to close the connection."""
        client.sendall(data)
        client.recv(1)

    return answer


def send_slowly(data: bytes) -> Callable[[socket.socket], None]:
    """Send one byte at a time with a short pause after each."""

    def answer(client: socket.socket) -> None:
        """Send until everything is sent or the reader is gone."""
        for byte in data:
            client.sendall(bytes([byte]))
            time.sleep(PAUSE)

    return answer


class FakeShelly:
    """A tiny web server that gives every request the same answer."""

    def __init__(self, answer: Callable[[socket.socket], None]) -> None:
        """Start to listen on a free local port."""
        self.answer = answer
        self.server = socket.create_server(("127.0.0.1", 0))
        self.address = f"127.0.0.1:{self.server.getsockname()[1]}"
        self.client: socket.socket | None = None
        threading.Thread(target=self.serve, daemon=True).start()

    def close(self) -> None:
        """Stop to listen and drop the request that is being answered."""
        for connection in (self.server, self.client):
            if connection is not None:
                with suppress(OSError):
                    connection.shutdown(socket.SHUT_RDWR)
        self.server.close()

    def serve(self) -> None:
        """Answer requests one by one until the server is closed."""
        while True:
            try:
                client, _ = self.server.accept()
            except OSError:
                return
            self.client = client
            with client, suppress(OSError):
                client.recv(4096)
                self.answer(client)


class ShellyFaultTests(unittest.TestCase):
    """Use the real reader of the bot with the made-up Shelly."""

    def monitor_for(self, answer) -> APP.Monitor:
        """Create a bot that reads a Shelly with this answer."""

        self.shelly = FakeShelly(answer)
        self.addCleanup(self.shelly.close)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        return make_monitor(
            folder.name,
            shelly_host=self.shelly.address,
            shelly_password="",
            shelly_timeout=TIMEOUT,
            poll_interval=TIMEOUT,
        )

    def test_good_answer_is_used(self):
        """The made-up Shelly itself works."""

        reading = self.monitor_for(send(response(BODY))).read_meter()
        self.assertEqual(reading.values["L1"][:2], (230.0, 50.0))

    def test_broken_answers_end_soon_with_an_error(self):
        """No broken answer gives a voltage or holds the reader."""

        whole = response(BODY)
        cases = {
            "connection closed at once": send(b""),
            "closed in the header": send(whole[:20]),
            "closed in the body": send(whole[:-10]),
            "silent in the header": send_and_hang(whole[:20]),
            "silent in the body": send_and_hang(whole[:-10]),
            "not JSON": send(response(b"hello")),
            "a list": send(response(b"[]")),
            "no voltage": send(response(b'{"id":0}')),
            "error 500": send(whole.replace(b"200 OK", b"500 Error")),
        }
        for name, answer in cases.items():
            with self.subTest(name):
                monitor = self.monitor_for(answer)
                started = time.monotonic()
                reading = monitor.read_meter()
                took = time.monotonic() - started
                self.assertIsNone(reading.values)
                self.assertIsNotNone(reading.error)
                self.assertLess(took, monitor.read_limit() + 1)

    def test_answer_that_took_too_long_is_not_used(self):
        """Every piece came in time, but the whole answer is old."""

        monitor = self.monitor_for(send_slowly(response(BODY)))
        reading = monitor.read_meter()
        self.assertIsNone(reading.values)
        self.assertEqual(APP.safe_meter_error(reading.error), "timeout")

    def test_bot_goes_offline_while_a_read_hangs(self):
        """The main loop does not need the reader to notice the silence."""

        self.addCleanup(APP.STOP.clear)
        monitor = self.monitor_for(send_slowly(response(BODY)))
        monitor.state.restore(time.time(), 230.0, 50.0)
        give_up = time.monotonic() + 10

        def stop_when_offline() -> None:
            """Stand for the status update at the end of each pass."""
            state = monitor.state.snapshot()["connectivity"]
            if state == "offline" or time.monotonic() > give_up:
                APP.STOP.set()

        with (
            patch.object(monitor, "initialize"),
            patch.object(monitor, "update_status", stop_when_offline),
            patch.object(APP.logger, "warning"),
        ):
            monitor.run()
        # Let the reader thread end before the stop flag is lowered again.
        self.shelly.close()
        for thread in threading.enumerate():
            if thread.name == "meter-reader":
                thread.join(5)
        self.assertEqual(monitor.state.snapshot()["connectivity"], "offline")
        self.assertEqual(monitor.storage.outage_total("L1"), 1)

    def test_working_reader_is_not_called_silent(self):
        """A pause between two reads is normal."""

        monitor = self.monitor_for(send(response(BODY)))
        monitor.queue_reading(monitor.read_meter())
        with patch.object(monitor, "apply_reading") as apply:
            monitor.check_reader_silence()
        apply.assert_not_called()


if __name__ == "__main__":
    unittest.main()
