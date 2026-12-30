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
from petal_app_manager.health_service import HealthService  # noqa: E402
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
    proxy._heartbeat_timeout = proxy._leaf_fc_heartbeat_timeout = 1.5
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
            # LeafFC as well: while it is heard, nothing is reopened.
            sim.command("leaf off")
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


# ---------------------------------------- PX4 silent, LeafFC still sending

LEAF_TELEMETRY = str(mav.MAVLINK_MSG_ID_LEAF_SETPOINT_OFFSET)
ATTITUDE = str(mav.MAVLINK_MSG_ID_ATTITUDE)


class Link:
    """A started proxy and simulator, and what the handlers were given."""

    def __init__(self, sim_commands=()):
        self.port = free_udp_port()
        self.proxy = make_proxy(self.port)
        self.proxy._heartbeat_timeout = 1.5
        self.proxy._leaf_fc_heartbeat_timeout = 2.5
        self.proxy._connection_check_interval = 0.2
        self.proxy._reconnect_interval = 0.2
        self.sim_commands = sim_commands
        self.sockets = []
        self.leaf = []
        self.attitude = 0
        create = self.proxy._create_mavlink_connection
        self.proxy._create_mavlink_connection = (
            lambda: self.sockets.append(create()) or self.sockets[-1])

    async def _on_leaf(self, msg):
        self.leaf.append(int(msg.x))

    async def _on_attitude(self, _msg):
        self.attitude += 1

    async def __aenter__(self):
        self.proxy.register_handler(LEAF_TELEMETRY, self._on_leaf)
        self.proxy.register_handler(ATTITUDE, self._on_attitude)
        self.sim = SimulatorProcess(self.port, rate=200)
        for line in self.sim_commands:
            self.sim.command(line)
        await self.proxy.start()
        return self

    async def __aexit__(self, *_exc):
        await self.proxy.stop()
        self.sim.close()

    def target(self):
        return self.proxy.target_system, self.proxy.target_component

    async def lose_px4(self):
        assert await wait_until(lambda: self.proxy.connected and self.proxy.leaf_fc_connected, 8)
        self.sim.command("px4 off")
        assert await wait_until(lambda: not self.proxy.connected, 8)


@pytest.mark.asyncio
async def test_leaf_messages_are_passed_on_while_px4_is_silent():
    async with Link() as link:
        await link.lose_px4()
        await asyncio.sleep(0.2)
        first, attitude, lost = len(link.leaf), link.attitude, []

        # Long enough for the old code to reopen the socket several times.
        for _ in range(100):
            await asyncio.sleep(0.05)
            if not link.proxy.leaf_fc_connected:
                lost.append(time.monotonic())

        numbers = link.leaf[first:]
        assert len(numbers) >= 200, f"{len(numbers)} of about 250 LeafFC messages arrived"
        assert numbers == list(range(numbers[0], numbers[0] + len(numbers))), "messages are missing"
        assert not lost, "LeafFC was reported as lost"
        assert len(link.sockets) == 1, "the working socket was reopened"
        assert not link.proxy.connected, "PX4 is silent and must be reported as such"
        assert link.attitude == attitude

        link.sim.command("px4 on")
        assert await wait_until(lambda: link.proxy.connected and link.attitude > attitude, 3)


@pytest.mark.asyncio
async def test_px4_commands_are_refused_while_only_leaf_is_heard():
    async with Link() as link:
        await link.lose_px4()
        proxy = link.proxy
        with pytest.raises(RuntimeError):
            proxy.build_reboot_command()
        with pytest.raises(RuntimeError):
            await proxy.get_param("SIM_0001")
        # A petal can also build the message itself and queue it.
        proxy.send("mav", mav.MAVLink_command_long_message(1, 1, 400, 0, 1, 0, 0, 0, 0, 0, 0))
        await asyncio.sleep(0.3)
        assert "COMMAND_LONG" not in link.sim.stats()["received"]

        # Nor is it kept and sent once PX4 is back.
        link.sim.command("px4 on")
        assert await wait_until(lambda: proxy.connected, 3)
        await asyncio.sleep(0.3)
        assert "COMMAND_LONG" not in link.sim.stats()["received"]


@pytest.mark.asyncio
async def test_health_tells_a_silent_px4_from_a_silent_leaf_fc():
    async with Link() as link:
        await link.lose_px4()
        await asyncio.sleep(3.5)  # longer than the LeafFC timeout
        health = await HealthService()._check_mavlink_proxy(link.proxy)
        assert health.status == "unhealthy"
        assert not health.connection.connected
        assert not health.px4_heartbeat.connected
        assert health.leaf_fc_heartbeat.connected


@pytest.mark.asyncio
async def test_the_socket_is_reopened_once_leaf_goes_silent_too():
    async with Link() as link:
        await link.lose_px4()
        await asyncio.sleep(0.5)
        assert len(link.sockets) == 1
        link.sim.command("leaf off")
        assert await wait_until(lambda: len(link.sockets) > 1, 5)
        assert not link.proxy.leaf_fc_connected

        link.sim.command("px4 on")
        link.sim.command("leaf on")
        assert await wait_until(lambda: link.proxy.connected and link.proxy.leaf_fc_connected, 8)


@pytest.mark.asyncio
async def test_leaf_is_heard_when_px4_is_silent_from_the_start():
    async with Link(sim_commands=["px4 off"]) as link:
        # The first attempt waits 5 s for PX4 and keeps the reader off the link.
        # LeafFC's next heartbeat has to come before the second one.
        link.proxy._reconnect_interval = 2.0
        assert await wait_until(lambda: link.proxy.leaf_fc_connected and link.leaf, 9)
        await asyncio.sleep(3)
        assert len(link.sockets) == 1
        assert not link.proxy.connected
        link.sim.command("px4 on")
        assert await wait_until(lambda: link.proxy.connected, 3)


def test_only_messages_sent_by_leaf_fc_are_passed_on_while_disconnected():
    """The sender counts, not the kind of message."""
    proxy = make_proxy()

    def sent_by(system, component, msg):
        msg.pack(mav.MAVLink(None, srcSystem=system, srcComponent=component))
        return msg

    fields = mav.MAVLink_leaf_heartbeat_message
    beat = fields(*[b"" if kind == "char" else 0 for kind in fields.fieldtypes])
    start = mav.LEAF_MISSION_CONTROL_START
    waiting = [
        sent_by(1, 191, beat),
        sent_by(1, 191, mav.MAVLink_statustext_message(6, b"from LeafFC")),
        sent_by(1, 1, mav.MAVLink_statustext_message(6, b"from PX4")),
        sent_by(255, 190, mav.MAVLink_leaf_do_qgc_mission_control_cmd_message(1, start, b"m")),
    ]

    class Master:
        def recv_match(self, type=None, blocking=False, timeout=None):
            return waiting.pop(0) if waiting else None

    proxy.master = Master()
    proxy.connected = False
    passed = []
    for _ in range(4):
        for key, msg in proxy._io_read_once(0.001):
            if key == "mav":
                passed.append((msg.get_type(), msg.get_srcComponent()))
    assert passed == [("LEAF_HEARTBEAT", 191), ("STATUSTEXT", 191)]


# ------------------------------- only PX4's own heartbeat counts as PX4's

FOREIGN_HEARTBEATS = {
    # name: (system, component, type, autopilot)
    "ground station": (255, 190, mav.MAV_TYPE_GCS, mav.MAV_AUTOPILOT_INVALID),
    "ground station as component 1": (255, 1, mav.MAV_TYPE_GCS, mav.MAV_AUTOPILOT_PX4),
    "our own echo": (2, 140, mav.MAV_TYPE_GCS, mav.MAV_AUTOPILOT_INVALID),
    "companion program": (1, 191, mav.MAV_TYPE_ONBOARD_CONTROLLER, mav.MAV_AUTOPILOT_INVALID),
    "LeafFC posing as PX4": (1, 191, mav.MAV_TYPE_QUADROTOR, mav.MAV_AUTOPILOT_PX4),
}


def heartbeat(system, component, kind, autopilot):
    msg = mav.MAVLink_heartbeat_message(kind, autopilot, 0, 0, mav.MAV_STATE_ACTIVE, 3)
    msg.pack(mav.MAVLink(None, srcSystem=system, srcComponent=component))
    return msg


@pytest.mark.asyncio
@pytest.mark.parametrize("sender", FOREIGN_HEARTBEATS)
async def test_a_foreign_heartbeat_says_nothing_about_px4(sender):
    proxy = make_proxy()
    proxy._last_heartbeat_time = before = time.time() - 60
    await proxy._on_heartbeat_received(heartbeat(*FOREIGN_HEARTBEATS[sender]))
    assert not proxy.connected
    assert proxy._last_heartbeat_time == before

    await proxy._on_heartbeat_received(
        heartbeat(1, 1, mav.MAV_TYPE_QUADROTOR, mav.MAV_AUTOPILOT_PX4))
    assert proxy.connected
    assert proxy._last_heartbeat_time > before


def test_garbage_does_not_break_the_check_for_px4():
    """An error there would break off whatever is reading the link."""
    proxy = make_proxy()
    master = proxy._create_mavlink_connection()
    try:
        for msg in (
            mav.MAVLink_bad_data(b"x", "broken"),
            mav.MAVLink_unknown(99, b"x"),
            heartbeat(0, 0, 255, 255),
            heartbeat(255, 1, 255, 255),
        ):
            master.post_message(msg)  # what recv_match does with each message
    finally:
        master.close()


@pytest.mark.asyncio
async def test_a_ground_station_does_not_hide_a_silent_px4():
    async with Link(sim_commands=["gcs on", "other on", "echo on"]) as link:
        await link.lose_px4()
        for _ in range(40):
            await asyncio.sleep(0.05)
            assert not link.proxy.connected
        assert link.sim.stats()["sent"]["echo"] > 0
        assert link.target() == (1, 1)


@pytest.mark.asyncio
async def test_a_ground_station_alone_is_not_a_connection():
    async with Link(sim_commands=["px4 off", "leaf off", "gcs on", "other on"]) as link:
        for _ in range(120):  # longer than the 5 s that an attempt waits
            await asyncio.sleep(0.05)
            assert not link.proxy.connected
            assert link.proxy.target_system == 0
        link.sim.command("px4 on")
        assert await wait_until(lambda: link.proxy.connected, 8)
        assert link.target() == (1, 1)


@pytest.mark.asyncio
async def test_px4_becomes_the_target_when_it_is_heard_last():
    async with Link(sim_commands=["px4 off", "gcs on", "other on"]) as link:
        link.proxy._reconnect_interval = 2.0  # as in the test for LeafFC above
        assert await wait_until(lambda: link.proxy.leaf_fc_connected, 9)
        await asyncio.sleep(1.5)
        assert not link.proxy.connected
        assert link.proxy.target_system == 0
        link.sim.command("px4 on")
        assert await wait_until(lambda: link.proxy.connected, 3)
        assert link.target() == (1, 1)
        assert len(link.sockets) == 1

        await asyncio.sleep(1.5)  # more foreign heartbeats
        assert link.target() == (1, 1)


@pytest.mark.asyncio
async def test_the_target_is_kept_when_the_socket_is_reopened_without_px4():
    async with Link(sim_commands=["gcs on", "other on"]) as link:
        await link.lose_px4()
        link.sim.command("leaf off")
        assert await wait_until(lambda: len(link.sockets) > 1, 5)
        link.sim.command("leaf on")
        assert await wait_until(lambda: link.proxy.leaf_fc_connected, 9)
        assert not link.proxy.connected
        assert link.target() == (1, 1)


# --------------------------------------------------------------- px4_alive

@pytest.mark.asyncio
async def test_px4_alive_falls_long_before_connected_does():
    async with Link(sim_commands=["gcs on", "echo on"]) as link:
        proxy = link.proxy
        proxy._heartbeat_timeout = 10.0  # the real one
        assert await wait_until(lambda: proxy.connected, 8)
        assert proxy.px4_alive
        for _ in range(30):  # PX4 sends one heartbeat per second
            await asyncio.sleep(0.05)
            assert proxy.px4_alive

        link.sim.command("px4 off")
        assert await wait_until(lambda: not proxy.px4_alive, 3.5)
        assert proxy.connected

        link.sim.command("px4 on")
        assert await wait_until(lambda: proxy.px4_alive, 2)


def test_px4_alive_needs_the_connection_and_a_recent_heartbeat():
    proxy = make_proxy()
    assert not proxy.px4_alive  # never heard

    proxy.connected = True
    assert not proxy.px4_alive
    proxy._last_px4_heartbeat = time.monotonic() - 2.5
    assert proxy.px4_alive
    proxy._last_px4_heartbeat = time.monotonic() - 3.5
    assert not proxy.px4_alive

    proxy._last_px4_heartbeat = time.monotonic()
    proxy.connected = False
    assert not proxy.px4_alive
    with pytest.raises(AttributeError):
        proxy.px4_alive = True
