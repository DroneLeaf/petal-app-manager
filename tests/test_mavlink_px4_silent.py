"""
What petals may still send to LeafFC while PX4 is silent.

Only messages that stop, hold, land or correct a status, and a little text for
the operator. Nothing that is refused may be sent later.
"""
from __future__ import annotations

import asyncio
import logging
import os
import socket
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(__file__))

from mavlink_sim import SimulatorProcess, free_udp_port, mav  # noqa: E402
from petal_app_manager.proxies.external import SAY_TO_QGC_MAX_PER_S, ExternalProxy  # noqa: E402
from test_mavlink_link_recovery import Link, heartbeat, make_proxy, wait_until  # noqa: E402

ID = b"mission-1"


def state(value):
    return mav.MAVLink_leaf_set_mission_state_message(1, value, ID)


def command(value):
    return mav.MAVLink_leaf_do_qgc_mission_control_cmd_message(1, value, ID)


def mission_heartbeat(status):
    return mav.MAVLink_leaf_mission_heartbeat_message(status, 0, ID, 1, 0)


def land():
    return mav.MAVLink_leaf_do_land_message(1)


def takeoff():
    return mav.MAVLink_leaf_do_takeoff_message(1, 1.5)


def text():
    return mav.MAVLink_leaf_say_to_qgc_message(1, b"hello")


ALLOWED = {
    "land": land(),
    "emergency abort": mav.MAVLink_leaf_do_emergency_abort_message(1),
    "heartbeat, running": mission_heartbeat(mav.LEAF_MISSION_STATE_RUNNING),
    "heartbeat, idle": mission_heartbeat(mav.LEAF_MISSION_STATE_IDLE),
    "command abort": command(mav.LEAF_MISSION_CONTROL_ABORT),
    "command land in place": command(mav.LEAF_MISSION_CONTROL_LAND_IN_PLACE),
    "state paused mid step": state(mav.LEAF_MISSION_STATE_PAUSED_MID_STEP),
    "state paused between steps": state(mav.LEAF_MISSION_STATE_PAUSED_BETWEEN_STEPS),
    "state cancelled": state(mav.LEAF_MISSION_STATE_CANCELLED),
    "state completed": state(mav.LEAF_MISSION_STATE_COMPLETED),
    "state failed": state(mav.LEAF_MISSION_STATE_FAILED),
    "state idle": state(mav.LEAF_MISSION_STATE_IDLE),
    "state ready": state(mav.LEAF_MISSION_STATE_READY),
    "text for the operator": text(),
}
REFUSED = {
    "state running": state(mav.LEAF_MISSION_STATE_RUNNING),
    # LeafFC starts the mission on this one too, unless it is running already.
    "state scheduled pause": state(mav.LEAF_MISSION_STATE_SCHEDULED_PAUSE),
    "state safety": state(mav.LEAF_MISSION_STATE_SAFETY),
    "state unknown": state(77),
    "command pause": command(mav.LEAF_MISSION_CONTROL_PAUSE),
    "command resume": command(mav.LEAF_MISSION_CONTROL_RESUME),
    "command return": command(mav.LEAF_MISSION_CONTROL_RETURN_TO_LAUNCH),
    "command ready": command(mav.LEAF_MISSION_CONTROL_READY),
    "command start": command(mav.LEAF_MISSION_CONTROL_START),
    "command unknown": command(77),
    "arm idle": mav.MAVLink_leaf_do_arm_idle_message(1, 1),
    "disarm idle": mav.MAVLink_leaf_do_arm_idle_message(1, 0),
    "arm": mav.MAVLink_leaf_do_arm_message(1, 1),
    "disarm": mav.MAVLink_leaf_do_arm_message(1, 0),
    "takeoff": takeoff(),
    "set mode": mav.MAVLink_leaf_set_mode_message(1, mav.LEAF_MODE_MISSION),
    "emergency return": mav.MAVLink_leaf_do_emergency_rtl_message(1),
    "PX4 command": mav.MAVLink_command_long_message(1, 1, 400, 0, 1, 0, 0, 0, 0, 0, 0),
    "PX4 mode": mav.MAVLink_set_mode_message(1, 1, 0),
    "PX4 parameter": mav.MAVLink_param_set_message(1, 1, b"SIM_0001", 1.0, 9),
    "manual control": mav.MAVLink_manual_control_message(1, 0, 0, 0, 0, 0),
    "not a message": "LEAF_DO_LAND",
}


class FakeMaster:
    """A link that remembers what was sent on it."""

    target_system = target_component = 1

    def __init__(self):
        self.mav = self
        self.sent = []

    def send(self, msg):
        self.sent.append(msg)

    def recv_match(self, **_options):
        return None


@pytest.fixture
def proxy():
    """PX4 is silent, LeafFC is heard. Nothing is written until flush()."""
    proxy = make_proxy()
    proxy.master = FakeMaster()
    proxy.leaf_fc_connected = True
    return proxy


def flush(proxy):
    """What the send thread does all the time."""
    batches = {}
    for key, queue in proxy._send.items():
        while queue:
            batches.setdefault(key, []).append(queue.popleft())
    proxy._io_write_once(batches)
    return proxy.master.sent if proxy.master else []


# ----------------------------------------------------------- the allow-list

@pytest.mark.parametrize("name", ALLOWED)
def test_allowed_while_px4_is_silent(proxy, name):
    proxy.send("mav", ALLOWED[name])
    assert flush(proxy) == [ALLOWED[name]]


@pytest.mark.parametrize("name", REFUSED)
def test_refused_while_px4_is_silent(proxy, name, caplog):
    proxy.send("mav", REFUSED[name])
    assert flush(proxy) == []
    proxy.connected = True
    assert flush(proxy) == [], "sent after PX4 came back"
    lines = [r.getMessage() for r in caplog.records if "Refused" in r.getMessage()]
    assert len(lines) == 1 and "PX4 is silent" in lines[0]


def test_every_other_message_there_is_is_refused(proxy):
    allowed = {msg.get_type() for msg in ALLOWED.values()}
    for cls in mav.mavlink_map.values():
        if cls.msgname not in allowed:
            msg = cls.__new__(cls)
            msg._type = cls.msgname
            proxy.send("mav", msg)
    assert flush(proxy) == []


@pytest.mark.parametrize("name", [*ALLOWED, *REFUSED])
def test_everything_is_sent_while_px4_is_heard(proxy, name):
    msg = {**ALLOWED, **REFUSED}[name]
    proxy.connected = True
    proxy.leaf_fc_connected = False
    proxy.send("mav", msg)
    assert flush(proxy) == [msg]


def test_landing_is_tried_when_leaf_fc_is_not_heard_either(proxy):
    """Perhaps only our receiving fails."""
    proxy.leaf_fc_connected = False
    proxy.send("mav", takeoff())
    proxy.send("mav", land())
    assert [msg.get_type() for msg in flush(proxy)] == ["LEAF_DO_LAND"]


def test_nothing_is_kept_when_there_is_no_link(proxy, caplog):
    master, proxy.master = proxy.master, None
    proxy.send("mav", land())
    flush(proxy)
    assert "Refused LEAF_DO_LAND: the MAVLink link is not open" in caplog.text
    proxy.master, proxy.connected = master, True
    assert flush(proxy) == []


def test_text_for_the_operator_cannot_flood_the_link(proxy, caplog):
    for _ in range(10):
        proxy.send("mav", text(), burst_count=3)
        for msg in (land(), state(mav.LEAF_MISSION_STATE_PAUSED_MID_STEP),
                    mission_heartbeat(mav.LEAF_MISSION_STATE_IDLE),
                    mav.MAVLink_leaf_do_emergency_abort_message(1)):
            proxy.send("mav", msg)
    kinds = [msg.get_type() for msg in flush(proxy)]
    assert kinds.count("LEAF_SAY_TO_QGC") == SAY_TO_QGC_MAX_PER_S == 2
    assert len(kinds) == 2 + 40, "another message was held back too"
    assert caplog.text.count("Refused LEAF_SAY_TO_QGC") == 1

    # What was dropped is not sent later, and new text passes a second later.
    proxy.master.sent.clear()
    time.sleep(1.05)
    assert flush(proxy) == []
    proxy.send("mav", text())
    assert len(flush(proxy)) == 1


def test_text_for_the_operator_is_not_limited_while_px4_is_heard(proxy):
    proxy.connected = True
    proxy.send("mav", text(), burst_count=10)
    assert len(flush(proxy)) == 10


# ------------------------------------------- nothing refused is sent later

@pytest.mark.parametrize("interval", [None, 0.02])
@pytest.mark.asyncio
async def test_a_burst_that_began_refused_stays_refused(proxy, interval, caplog):
    proxy._loop = asyncio.get_running_loop()
    proxy.send("mav", takeoff(), burst_count=4, burst_interval=interval)
    await asyncio.sleep(0.03)
    flush(proxy)
    proxy.connected = True
    await asyncio.sleep(0.1)
    assert flush(proxy) == []
    assert caplog.text.count("Refused") == 1


@pytest.mark.parametrize("name, copies", [("takeoff", 1), ("land", 4)])
@pytest.mark.asyncio
async def test_a_burst_overtaken_by_the_silence(proxy, name, copies, caplog):
    proxy._loop = asyncio.get_running_loop()
    proxy.connected = True
    msg = {"takeoff": takeoff(), "land": land()}[name]
    proxy.send("mav", msg, burst_count=4, burst_interval=0.05)
    await asyncio.sleep(0.02)
    assert flush(proxy) == [msg]

    # PX4 goes silent and comes back before the next copy is due.
    proxy.connected = False
    proxy.connected = True
    await asyncio.gather(*proxy._burst_tasks)
    assert flush(proxy) == [msg] * copies
    assert caplog.text.count("Refused") == (0 if name == "land" else 1)


def test_what_waits_when_px4_goes_silent_is_refused(proxy):
    """The send thread can be held up by a log download."""
    proxy.connected = True
    waiting = [takeoff(), land(), state(mav.LEAF_MISSION_STATE_RUNNING)]
    for msg in waiting:
        proxy.send("mav", msg)
    proxy.connected = False
    proxy.connected = True
    assert flush(proxy) == [waiting[1]]


@pytest.mark.asyncio
async def test_a_message_the_send_thread_already_holds_is_refused(proxy):
    proxy.connected = True
    waiting = [takeoff(), land()]
    for msg in waiting:
        proxy.send("mav", msg)
    with proxy._mav_lock:  # as a log download does
        writing = asyncio.get_running_loop().run_in_executor(None, flush, proxy)
        await asyncio.sleep(0.1)
        proxy.connected = False
        proxy.connected = True
    await writing
    assert proxy.master.sent == [waiting[1]]


@pytest.mark.asyncio
async def test_an_allowed_message_does_not_wait_for_a_connection_attempt(proxy):
    async with proxy._connect_lock:
        proxy.send("mav", land())
        assert len(flush(proxy)) == 1


@pytest.mark.asyncio
async def test_allowed_messages_keep_their_order_while_the_link_comes_and_goes(proxy):
    beats = []
    proxy._maxlen = None  # a full queue drops the oldest message, as ever

    def petal():
        end = time.monotonic() + 0.5
        while time.monotonic() < end:
            beats.append(mission_heartbeat(mav.LEAF_MISSION_STATE_IDLE))
            proxy.send("mav", beats[-1])
            proxy.send("mav", takeoff())

    interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)  # let the threads get in each other's way
    await ExternalProxy.start(proxy)
    try:
        work = asyncio.get_running_loop().run_in_executor(None, petal)
        while not work.done():
            proxy.connected = not proxy.connected
            await asyncio.sleep(0)
        await work

        def sent():
            return [msg for msg in proxy.master.sent if msg.get_type() == "LEAF_MISSION_HEARTBEAT"]

        await wait_until(lambda: len(sent()) == len(beats), 10)
        assert [id(msg) for msg in sent()] == [id(msg) for msg in beats]
    finally:
        sys.setswitchinterval(interval)
        await ExternalProxy.stop(proxy)


def test_repeated_refusals_do_not_flood_the_log(proxy, caplog):
    caplog.set_level(logging.DEBUG)
    for _ in range(50):
        proxy.send("mav", takeoff())
    proxy.send("mav", state(mav.LEAF_MISSION_STATE_RUNNING))
    assert caplog.text.count("Refused LEAF_DO_TAKEOFF") == 1
    assert caplog.text.count("Refused LEAF_SET_MISSION_STATE (state 2)") == 1


# --------------------------------------------------------------- end to end

@pytest.mark.asyncio
async def test_a_paused_state_and_land_reach_leaf_fc_and_a_start_does_not():
    async with Link() as link:
        await link.lose_px4()
        proxy = link.proxy
        assert proxy.target_system == 1
        paused = state(mav.LEAF_MISSION_STATE_PAUSED_MID_STEP)
        running = state(mav.LEAF_MISSION_STATE_RUNNING)
        expected = [["LEAF_SET_MISSION_STATE", 4]] * 4 + [["LEAF_DO_LAND", None]] * 4

        proxy.send("mav", takeoff(), burst_count=4, burst_interval=0.1)
        proxy.send("mav", running, burst_count=3, burst_interval=0.01)
        proxy.send("mav", mav.MAVLink_leaf_do_arm_idle_message(1, 1), burst_count=4)
        proxy.send("mav", paused, burst_count=4, burst_interval=0.02)
        assert await wait_until(lambda: len(link.sim.stats()["leaf_inbox"]) >= 4, 2)
        proxy.send("mav", land(), burst_count=4, burst_interval=0.1)
        assert await wait_until(lambda: len(link.sim.stats()["leaf_inbox"]) >= 8, 2)
        assert link.sim.stats()["leaf_inbox"] == expected

        # A burst that is under way when PX4 returns.
        proxy.send("mav", takeoff(), burst_count=20, burst_interval=0.1)
        link.sim.command("px4 on")
        assert await wait_until(lambda: proxy.connected, 3)
        await asyncio.sleep(1.0)
        assert link.sim.stats()["leaf_inbox"] == expected

        # With PX4 back, a new takeoff is sent as ever.
        proxy.send("mav", takeoff())
        assert await wait_until(
            lambda: link.sim.stats()["leaf_inbox"][8:] == [["LEAF_DO_TAKEOFF", None]], 2)


# ------------------------------------------------------- the link was reopened

LAND_ARRIVED = [["LEAF_DO_LAND", None]]


async def reopened(link, commands=("px4 off", "leaf off")):
    """Stop all that arrives, and wait until the socket has been opened again."""
    assert await wait_until(lambda: link.proxy.connected and link.proxy.leaf_fc_connected, 8)
    for line in commands:
        link.sim.command(line)
    before = len(link.sockets)
    assert await wait_until(lambda: len(link.sockets) > before and link.proxy.master is link.sockets[-1], 10)


@pytest.mark.asyncio
async def test_a_landing_reaches_leaf_fc_when_nothing_arrives_any_more():
    async with Link() as link:
        await reopened(link)
        link.proxy.send("mav", land())
        assert await wait_until(lambda: link.sim.stats()["leaf_inbox"] == LAND_ARRIVED, 2)
        assert not link.proxy.connected


@pytest.mark.asyncio
async def test_a_ground_station_heard_first_does_not_take_over():
    async with Link() as link:
        await reopened(link)
        address = link.proxy._leaf_fc_address
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as station:
            station.sendto(heartbeat(255, 190, mav.MAV_TYPE_GCS, mav.MAV_AUTOPILOT_INVALID).get_msgbuf(),
                           ("127.0.0.1", link.port))
            assert await wait_until(lambda: len(link.proxy.master.clients) == 2, 2)
            assert link.proxy._leaf_fc_address == address
            link.proxy.send("mav", land())
            assert await wait_until(lambda: link.sim.stats()["leaf_inbox"] == LAND_ARRIVED, 2)

            # Nor after the next reopening: only LeafFC's address is kept.
            before = len(link.sockets)
            assert await wait_until(lambda: len(link.sockets) > before, 10)
            assert link.sockets[-1].clients == {address}


@pytest.mark.asyncio
async def test_leaf_fc_at_a_new_address_replaces_the_old_one():
    async with Link() as link:
        await reopened(link)
        old = link.proxy._leaf_fc_address
        with SimulatorProcess(link.port, rate=200) as other:
            assert await wait_until(lambda: link.proxy._leaf_fc_address != old, 3)
            assert old not in link.proxy.master.clients
            assert await wait_until(lambda: link.proxy.connected and link.proxy.leaf_fc_connected, 8)
            before = len(link.sockets)
            other.command("px4 off")
            other.command("leaf off")
            assert await wait_until(lambda: len(link.sockets) > before
                                    and link.proxy.master is link.sockets[-1], 10)
            link.proxy.send("mav", land())
            assert await wait_until(lambda: other.stats()["leaf_inbox"] == LAND_ARRIVED, 2)
            assert link.sim.stats()["leaf_inbox"] == []


def leaf_heartbeat():
    fields = mav.MAVLink_leaf_heartbeat_message
    msg = fields(*[b"" if kind == "char" else 0 for kind in fields.fieldtypes])
    return msg.pack(mav.MAVLink(None, srcSystem=1, srcComponent=191))


def test_the_address_is_leaf_fcs_when_messages_wait_in_the_buffer():
    """pymavlink takes one message per read. The next datagram, of another
    program, is then read before LeafFC's second message is."""
    port = free_udp_port()
    proxy = make_proxy(port)
    master = proxy._create_mavlink_connection()
    station_heartbeat = heartbeat(255, 190, mav.MAV_TYPE_GCS, mav.MAV_AUTOPILOT_INVALID).get_msgbuf()
    with (socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as leaf,
          socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as station):
        leaf.sendto(bytes(station_heartbeat) + leaf_heartbeat(), ("127.0.0.1", port))
        station.sendto(station_heartbeat, ("127.0.0.1", port))
        while master.recv_match() is not None:
            pass
        assert proxy._leaf_fc_address is None

        leaf.sendto(leaf_heartbeat(), ("127.0.0.1", port))
        assert master.recv_match().get_type() == "LEAF_HEARTBEAT"
        assert proxy._leaf_fc_address[1] == leaf.getsockname()[1]
    master.close()


def test_udpout_keeps_its_fixed_address():
    port = free_udp_port()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as router:
        router.bind(("127.0.0.1", port))
        router.settimeout(2)
        proxy = make_proxy()
        proxy.endpoint = f"udpout:127.0.0.1:{port}"
        proxy._leaf_fc_address = ("127.0.0.1", 1)
        master = proxy._create_mavlink_connection()
        master.mav.send(land())
        _, sender = router.recvfrom(1000)
        router.sendto(leaf_heartbeat(), sender)
        assert master.recv_match(blocking=True, timeout=2).get_type() == "LEAF_HEARTBEAT"
        assert not master.clients
        master.mav.send(land())
        assert router.recvfrom(1000)[1] == sender
        master.close()


def test_a_tcp_endpoint_still_works():
    with socket.create_server(("127.0.0.1", 0)) as server:
        proxy = make_proxy()
        proxy.endpoint = f"tcp:127.0.0.1:{server.getsockname()[1]}"
        proxy._leaf_fc_address = ("127.0.0.1", 1)
        master = proxy._create_mavlink_connection()
        peer, _ = server.accept()
        with peer:
            peer.sendall(leaf_heartbeat())
            assert master.recv_match(blocking=True, timeout=2).get_type() == "LEAF_HEARTBEAT"
            master.mav.send(land())
            peer.settimeout(2)
            assert peer.recv(1000)
        master.close()


# ------------------------------------------------------------- waited too long

def command_long(cmd, param1=0):
    return mav.MAVLink_command_long_message(1, 1, cmd, 0, param1, 0, 0, 0, 0, 0, 0)


STARTS = {name: msg for name, msg in REFUSED.items()
          if hasattr(msg, "get_type") and msg.get_type().startswith("LEAF_")}
STARTS["arm PX4"] = command_long(mav.MAV_CMD_COMPONENT_ARM_DISARM, 1)
STARTS["PX4 mode"] = mav.MAVLink_set_mode_message(1, 1, 0)


@pytest.fixture
def late(proxy, monkeypatch):
    """Send *messages*, wait, and give back what then goes out. PX4 is there all the time."""
    proxy.connected = True
    now = [100.0]
    monkeypatch.setattr("petal_app_manager.proxies.external.time.monotonic", lambda: now[0])

    def send(*messages, wait, **burst):
        for msg in messages:
            proxy.send("mav", msg, **burst)
        now[0] += wait
        before = len(proxy.master.sent)
        return flush(proxy)[before:]
    return send


@pytest.mark.parametrize("name", STARTS)
def test_what_starts_motion_is_dropped_after_a_second_in_the_queue(late, name, caplog):
    assert late(STARTS[name], wait=1.1) == []
    assert "it waited more than 1" in caplog.text
    assert late(wait=0) == []  # and it does not come later
    assert late(STARTS[name], wait=0.5) == [STARTS[name]]


def test_what_stops_or_only_asks_is_sent_however_long_it_waited(late):
    others = [mav.MAVLink_param_request_read_message(1, 1, b"MAV_SYS_ID", -1)]
    for msg in [*ALLOWED.values(), *others]:
        assert late(msg, wait=600) == [msg]


@pytest.mark.asyncio
async def test_a_long_burst_is_not_cut_short(proxy):
    proxy._loop = asyncio.get_running_loop()
    proxy.connected = True
    proxy.send("mav", takeoff(), burst_count=4, burst_interval=0.4)
    for copies in range(1, 5):
        await asyncio.sleep(0.02)
        assert len(flush(proxy)) == copies
        await asyncio.sleep(0.38)
