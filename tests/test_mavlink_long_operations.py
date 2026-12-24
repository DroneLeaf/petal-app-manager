"""
Log downloads and other FTP operations keep the link for themselves, for up to
minutes. While the drone is armed or flying they are refused, and a running one
stops, so that a landing goes out at once.
"""
from __future__ import annotations

import asyncio
import os
import sys
import threading
import time
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(__file__))

from mavlink_sim import FTP_BURST, FTP_RESET, FTP_TERMINATE, LONG_LOG_ID, mav  # noqa: E402
from petal_app_manager.proxies.external import (  # noqa: E402
    LongOperationRefusedError,
    MavLinkFTPProxy,
    _BlockingParser,
)
from test_mavlink_link_recovery import Link, make_proxy, wait_until  # noqa: E402

LAND = mav.MAVLink_leaf_do_land_message(1)
ARMED_STATUS = {
    mav.LEAF_STATUS_LEARNING, mav.LEAF_STATUS_TAKING_OFF, mav.LEAF_STATUS_FLYING,
    mav.LEAF_STATUS_LANDING, mav.LEAF_STATUS_ARMED_IDLE, mav.LEAF_STATUS_ARMED,
    mav.LEAF_STATUS_MISSION_PAUSED, mav.LEAF_STATUS_RETURNING_TO_BASE,
}


class Drone(Link):
    """Link with an FTP proxy, connected."""

    async def __aenter__(self):
        await super().__aenter__()
        self.proxy._heartbeat_timeout = self.proxy._leaf_fc_heartbeat_timeout = 5
        self.ftp = MavLinkFTPProxy(mavlink_proxy=self.proxy)
        await self.ftp.start()
        assert await wait_until(lambda: self.proxy.px4_alive, 8)
        return self

    async def __aexit__(self, *exc):
        await self.ftp.stop()
        await super().__aexit__(*exc)

    async def say(self, line):
        """Give the simulator a command, and wait until its heartbeat arrived."""
        self.sim.command(line)
        await asyncio.sleep(0.2)

    async def land_arrives_after(self, line) -> float:
        """Seconds from *line* until a landing sent right after it arrives."""
        started = time.monotonic()
        self.sim.command(line)
        self.proxy.send("mav", LAND)
        assert await wait_until(lambda: self.sim.stats()["leaf_inbox"], 8), "the landing never arrived"
        return time.monotonic() - started


def heartbeat(armed, component=1):
    msg = mav.MAVLink_heartbeat_message(2, 12, 128 if armed else 0, 0, 3, 3)
    msg.pack(mav.MAVLink(None, srcSystem=1, srcComponent=component))
    return msg


# ---------------------------------------------------------------- armed or not

@pytest.fixture
def proxy():
    proxy = make_proxy()
    proxy.master = object()
    proxy._px4_link = proxy.master
    proxy.connected = True
    proxy._on_link_message(proxy.master, heartbeat(False))
    return proxy


def test_allowed_when_disarmed(proxy):
    proxy._check_long_operation()


def test_px4_says_armed(proxy):
    proxy._on_link_message(proxy.master, heartbeat(True))
    with pytest.raises(LongOperationRefusedError, match="armed"):
        proxy._check_long_operation()
    proxy._on_link_message(proxy.master, heartbeat(False))
    proxy._check_long_operation()


def test_an_armed_heartbeat_of_another_program_does_not_count(proxy):
    proxy._on_link_message(proxy.master, heartbeat(True, component=191))
    proxy._check_long_operation()


@pytest.mark.parametrize("status", range(22))
def test_leaf_status(proxy, status):
    proxy._on_link_message(proxy.master, mav.MAVLink_leaf_status_message(status))
    # LeafFC's heartbeat always says READY_TO_FLY, also in flight.
    fields = mav.MAVLink_leaf_heartbeat_message
    proxy._on_link_message(proxy.master, fields(*[
        b"" if kind == "char" else mav.LEAF_STATUS_READY_TO_FLY for kind in fields.fieldtypes]))
    if status in ARMED_STATUS:
        with pytest.raises(LongOperationRefusedError, match="LeafFC"):
            proxy._check_long_operation()
    else:
        proxy._check_long_operation()


def test_an_old_leaf_status_does_not_count(proxy, monkeypatch):
    proxy._on_link_message(proxy.master, mav.MAVLink_leaf_status_message(mav.LEAF_STATUS_FLYING))
    later = time.monotonic() + 6
    monkeypatch.setattr(time, "monotonic", lambda: later)
    proxy._on_link_message(proxy.master, heartbeat(False))
    proxy._check_long_operation()


def test_px4_silent(proxy):
    proxy._last_px4_heartbeat -= 4
    with pytest.raises(LongOperationRefusedError, match="PX4 is silent"):
        proxy._check_long_operation()


# --------------------------------------------------------------------- refused

def operations(drone, folder):
    done = threading.Event()
    return {
        "download_log": lambda: drone.proxy.download_log(log_id=1, completed_event=done),
        "download_log_buffered": lambda: drone.proxy.download_log_buffered(log_id=1, completed_event=done),
        "download_ulog": lambda: drone.ftp.download_ulog("log/small.ulg", folder / "small.ulg", done),
        "list_ulogs": lambda: drone.ftp.list_ulogs(),
        "list_directory": lambda: drone.ftp.list_directory(),
        "detect_error_logs": lambda: drone.ftp.detect_error_logs("fs/microsd"),
        "clear_error_logs": lambda: drone.ftp.clear_error_logs("fs/microsd"),
        "delete_file": lambda: drone.ftp.delete_file("log/small.ulg"),
        "delete_all_logs": lambda: drone.ftp.delete_all_logs(),
    }


@pytest.mark.asyncio
async def test_all_are_refused_while_armed(tmp_path):
    async with Drone() as drone:
        await drone.say("armed")
        before = drone.sim.stats()["received"]
        for name, operation in operations(drone, tmp_path).items():
            started = time.monotonic()
            with pytest.raises(LongOperationRefusedError):
                await operation()
            assert time.monotonic() - started < 0.5, name
        after = drone.sim.stats()["received"]
        for kind in ("FILE_TRANSFER_PROTOCOL", "LOG_REQUEST_DATA", "LOG_REQUEST_LIST", "SERIAL_CONTROL"):
            assert after.get(kind) == before.get(kind), kind


@pytest.mark.asyncio
async def test_downloads_work_again_once_disarmed(tmp_path):
    async with Drone() as drone:
        await drone.say("armed")
        await drone.say(f"status {mav.LEAF_STATUS_FLYING}")
        with pytest.raises(LongOperationRefusedError):
            await operations(drone, tmp_path)["download_ulog"]()
        await drone.say("disarmed")
        await drone.say(f"status {mav.LEAF_STATUS_LANDED}")

        done = threading.Event()
        await drone.ftp.download_ulog("log/small.ulg", tmp_path / "small.ulg", done)
        assert (tmp_path / "small.ulg").read_bytes() == b"x" * 1000
        assert done.is_set()
        log = await drone.proxy.download_log_buffered(log_id=1, completed_event=done, size_bytes=9000)
        assert len(log) == 9000


# --------------------------------------------------------------------- stopped

@pytest.mark.asyncio
@pytest.mark.parametrize("name, line", [
    ("ftp", "armed"),
    ("ftp", f"status {mav.LEAF_STATUS_TAKING_OFF}"),
    ("log", "armed"),
    ("log without data", "armed"),
    ("buffered", "armed"),
    ("ftp list", "armed"),
    ("ftp start", "armed"),
])
async def test_a_running_one_stops_and_a_landing_goes_out(name, line, tmp_path):
    done = threading.Event()
    target = tmp_path / "big.ulg"
    async with Drone() as drone:
        proxy, ftp = drone.proxy, drone.ftp
        operation = {
            "ftp": lambda: ftp.download_ulog("log/big.ulg", target, done),
            "log": lambda: proxy.download_log(log_id=LONG_LOG_ID, completed_event=done),
            "log without data": lambda: proxy.download_log(log_id=1, completed_event=done),
            "buffered": lambda: proxy.download_log_buffered(log_id=LONG_LOG_ID, completed_event=done),
            "ftp list": lambda: ftp.list_directory("log"),
            "ftp start": lambda: ftp.list_directory("log"),
        }[name]
        if name != "ftp start":
            await ftp._init_parser()  # takes seconds itself
        task = asyncio.ensure_future(operation())
        await asyncio.sleep(1.5 if name != "ftp start" else 0.3)
        assert not task.done()
        if name != "buffered":
            assert proxy._mav_lock.locked()

        took = await drone.land_arrives_after(line)
        print(f"{name}, {line}: the landing arrived after {took * 1000:.0f} ms")
        assert took < 1.0
        with pytest.raises(LongOperationRefusedError):
            await asyncio.wait_for(task, 1)

        # Nothing half-open here or in PX4.
        assert not done.is_set() and not target.exists()
        assert not proxy._download_lock.locked()
        await asyncio.sleep(0.2)
        stats = drone.sim.stats()
        assert stats["waiting"] == 0, "PX4 still sends the file"
        if name == "ftp":
            assert FTP_BURST in stats["ftp"]
            assert stats["ftp"][-2:] == [FTP_TERMINATE, FTP_RESET]
        elif name in ("log", "buffered"):
            assert stats["received"]["LOG_REQUEST_END"] == 1

        if name != "ftp":
            return
        # And the next download works.
        await drone.say("disarmed")
        await drone.say(f"status {mav.LEAF_STATUS_LANDED}")
        await ftp.download_ulog("log/small.ulg", tmp_path / "small.ulg", done)
        assert (tmp_path / "small.ulg").read_bytes() == b"x" * 1000


@pytest.mark.asyncio
async def test_a_running_one_stops_when_px4_goes_silent(tmp_path):
    async with Drone() as drone:
        await drone.ftp._init_parser()
        task = asyncio.ensure_future(
            drone.ftp.download_ulog("log/big.ulg", tmp_path / "big.ulg", threading.Event()))
        await asyncio.sleep(0.5)
        drone.sim.command("px4 off")
        with pytest.raises(LongOperationRefusedError, match="PX4 is silent"):
            await asyncio.wait_for(task, 6)
        assert not drone.proxy._download_lock.locked()


def test_a_waiting_ftp_operation_does_not_keep_the_link(proxy):
    """With the locks taken in the other order it did, and a log download and an
    FTP operation could each wait for the other for ever."""
    parser = _BlockingParser.__new__(_BlockingParser)
    parser._log, parser.master, parser.proxy = proxy._log, proxy.master, proxy
    parser.ftp = SimpleNamespace(cmd_list=lambda _args: SimpleNamespace(return_code=0), list_result=[])
    with proxy._download_lock:  # as a log download does
        waiting = threading.Thread(target=parser._ls, args=("log",))
        waiting.start()
        time.sleep(0.2)
        free = proxy._mav_lock.acquire(timeout=0.5)
        if free:
            proxy._mav_lock.release()
    waiting.join(5)
    assert free, "the FTP operation keeps the link while it waits"
