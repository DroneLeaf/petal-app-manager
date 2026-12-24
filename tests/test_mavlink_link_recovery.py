"""
The MAVLink link must survive busy traffic and come back after an outage.

Everything runs on 127.0.0.1 against tests/mavlink_sim.py or a fake master.
"""
from __future__ import annotations

import asyncio
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(__file__))

from mavlink_sim import SimulatorProcess, free_udp_port, mav  # noqa: E402
from petal_app_manager.proxies.external import ExternalProxy, MavLinkExternalProxy  # noqa: E402

HEARTBEAT = str(mav.MAVLINK_MSG_ID_HEARTBEAT)


def make_proxy(port: int = 0) -> MavLinkExternalProxy:
    return MavLinkExternalProxy(
        endpoint=f"udp:127.0.0.1:{port}",
        baud=115200,
        source_system_id=2,
        source_component_id=140,
        maxlen=200,
    )


async def wait_until(condition, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        await asyncio.sleep(0.02)
    return condition()


class BusyMaster:
    """A link on which the next message is always already waiting."""

    target_system = target_component = 1

    def __init__(self):
        self.busy = True
        self.reads = 0

    def recv_match(self, type=None, blocking=False, timeout=None):
        time.sleep(0.0005)
        if not self.busy:
            return None
        self.reads += 1
        # A numbered heartbeat, so that a test can check the order.
        return mav.MAVLink_heartbeat_message(2, 12, 0, self.reads, 3, 3)

    def close(self):
        pass


@pytest.fixture
def busy_proxy():
    proxy = make_proxy()
    proxy.master = BusyMaster()
    proxy.connected = True
    return proxy


# ------------------------------------------------------------- busy traffic

@pytest.mark.asyncio
async def test_messages_are_handled_while_traffic_never_pauses(busy_proxy):
    seen = []

    async def handler(msg):
        seen.append(msg.custom_mode)

    busy_proxy.register_handler(HEARTBEAT, handler)
    master = busy_proxy.master
    await ExternalProxy.start(busy_proxy)
    try:
        assert await wait_until(lambda: len(seen) >= 100, timeout=3), (
            f"{master.reads} messages read, {len(seen)} handled"
        )
        assert seen == sorted(seen), "messages were handled out of order"
    finally:
        master.busy = False
        await ExternalProxy.stop(busy_proxy)


@pytest.mark.asyncio
async def test_stop_is_prompt_while_traffic_never_pauses(busy_proxy):
    master = busy_proxy.master
    await ExternalProxy.start(busy_proxy)
    reader = busy_proxy._io_thread_recv
    try:
        await asyncio.sleep(0.2)
        started = time.monotonic()
        await ExternalProxy.stop(busy_proxy)
        assert time.monotonic() - started < 1.0
        assert not reader.is_alive()
    finally:
        master.busy = False


# --------------------------------------------------------------- connecting

@pytest.mark.asyncio
async def test_startup_binds_the_port_once():
    """A second socket on the port takes all traffic away from the first."""
    port = free_udp_port()
    proxy = make_proxy(port)
    created = []
    create = proxy._create_mavlink_connection
    proxy._create_mavlink_connection = lambda: created.append(create()) or created[-1]

    with SimulatorProcess(port, rate=200):
        await proxy.start()
        try:
            assert await wait_until(lambda: proxy.connected, timeout=3)
            await asyncio.sleep(0.5)
            assert len(created) == 1
        finally:
            await proxy.stop()


@pytest.mark.asyncio
async def test_link_returns_with_the_first_heartbeat_after_an_outage():
    port = free_udp_port()
    proxy = make_proxy(port)
    # A short outage, and no reconnect attempt that could hide a deaf reader.
    proxy._heartbeat_timeout = 1.5
    proxy._connection_check_interval = 0.2
    attempts = []

    with SimulatorProcess(port, rate=200) as sim:
        await proxy.start()
        try:
            assert await wait_until(lambda: proxy.connected, timeout=8)
            await asyncio.sleep(0.5)

            async def no_attempt():
                attempts.append(time.monotonic())

            proxy._establish_connection = no_attempt
            sim.command("px4 off")
            assert await wait_until(lambda: not proxy.connected, timeout=12)
            sim.command("px4 on")
            assert await wait_until(lambda: proxy.connected, timeout=3)
            assert attempts, "the outage never reached the reconnect branch"
        finally:
            await proxy.stop()


# ------------------------------------------------------- while disconnected

@pytest.mark.asyncio
async def test_reader_does_not_spin_while_disconnected():
    proxy = make_proxy()
    calls = []
    read = proxy._io_read_once
    proxy._io_read_once = lambda timeout=0.0: calls.append(1) or read(timeout)
    await ExternalProxy.start(proxy)
    await asyncio.sleep(0.5)
    await ExternalProxy.stop(proxy)
    assert len(calls) <= 600  # one per millisecond at most


def test_only_heartbeats_are_passed_on_while_disconnected():
    """As before, petals get nothing else until the link is up."""
    proxy = make_proxy()
    other = mav.MAVLink_attitude_message(1, 0, 0, 0, 0, 0, 0)
    beat = mav.MAVLink_heartbeat_message(2, 12, 0, 0, 3, 3)
    waiting = [other, beat, other]

    class Master:
        def recv_match(self, type=None, blocking=False, timeout=None):
            return waiting.pop(0) if waiting else None

    proxy.master = Master()
    proxy.connected = False
    keys = [key for _ in range(4) for key, _msg in proxy._io_read_once(0.001)]
    assert keys == ["mav", HEARTBEAT, "HEARTBEAT"]
