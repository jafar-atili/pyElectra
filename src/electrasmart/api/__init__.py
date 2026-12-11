from __future__ import annotations

import builtins
from asyncio import Task, TaskGroup, create_task, shield, sleep
from datetime import UTC, datetime
from functools import partial
from json import JSONDecodeError, loads
from logging import getLogger
from time import monotonic
from typing import Any

from aiohttp import ClientError, ClientSession

from electrasmart.device import ElectraAirConditioner
from electrasmart.event import ElectraEvent, validate_time

from .const import (
    DELAY_BETWEEM_SID_REQUESTS,
    SETTLE_DELAY,
    SID_EXPIRATION,
    STATUS_SUCCESS,
    Attributes,
)
from .outcome import WriteOutcome, WriteResult

logger = getLogger(__name__)


class ElectraApiError(Exception):
    pass


class ElectraIntruderLockoutError(ElectraApiError):
    """The account is locked out by the vendor.

    The cloud refuses to hand out a session ID until the account signs in
    again, which only the one-time-password flow does. Retrying cannot clear
    it, so callers should surface this as an authentication problem instead.
    """


class WriteRegistry:
    """What an account keeps between the clients that write to it.

    A write outlives the client that sent it: the cloud can apply a request
    whose answer was lost, and a caller that builds another client - a Home
    Assistant entry reloading, say - still has to know what became of it, and
    the state the API serves for its device lags behind it either way. One
    registry per account, handed to every client the caller builds, is what
    carries that across: the client that follows answers for the writes of the
    one it replaced.

    It keeps the mode the last accepted write confirmed for the same reason:
    that outlives the device object a caller built for the unit, and not only
    the client that wrote it. See ``last_confirmed_mode()``.

    A caller that keeps none gets a registry of its own with its client, which
    is what a caller that never replaces one needs.
    """

    def __init__(self) -> None:
        # The writes whose answer is still outstanding, by device id -
        # including the ones whose caller gave up.
        self._pending: dict[Any, Task[WriteResult]] = {}
        # When the last write of each device was answered, by device id, on the
        # monotonic clock: the API serves the state from before a write for
        # SETTLE_DELAY after its answer. See ``is_settled()``.
        self._settled_at: dict[Any, float] = {}
        # When the last write of each device was sent, by device id, on the same
        # clock: it is what says whether a write can still be missing from a
        # state a caller read at a moment of its own. See ``is_settled()``.
        self._sent_at: dict[Any, float] = {}
        # The mode the unit resumes to, by device id: the mode the last write
        # the cloud accepted left it in. It is the account's state rather than
        # the device object's, so a device built again for the same unit - a
        # re-fetch, or a reload that builds a new object - carries it instead of
        # starting with no mode and resuming a stale one. See
        # ``last_confirmed_mode()``.
        self._last_mode: dict[Any, str] = {}
        # When that mode was confirmed, by device id, on the same clock as the
        # two above: a caller that read the state of a unit at a moment of its
        # own asks whether this is newer than what it read. See
        # ``last_confirmed_mode()``.
        self._last_mode_at: dict[Any, float] = {}

    def remember_confirmed_mode(self, device_id: Any, mode: str) -> None:
        """Remember the mode a write the cloud accepted left the unit in.

        The mode the unit resumes to outlives the device object a caller built
        for it: the object is re-fetched, or built anew after a reload, with no
        mode of its own, so the account keeps the last accepted one here. It is
        the mode the cloud confirmed - a real mode, never the value a unit
        reports while it is off - so a write that turns a unit off leaves the
        remembered one alone.

        The moment is kept with it, so a caller holding a state it read can ask
        whether this mode is newer than what it read - see
        ``last_confirmed_mode()``.
        """
        self._last_mode[device_id] = mode
        self._last_mode_at[device_id] = monotonic()

    def last_confirmed_mode(
        self, device_id: Any, *, since: float | None = None
    ) -> str | None:
        """Return the mode the unit was last accepted to resume to, if known.

        Not the question ``ElectraAirConditioner.get_last_mode()`` answers: that
        is the last mode the unit was SEEN running in, on the object the caller
        holds. This is the one an accepted write confirmed, and it outlives both
        the device object and the client that sent the write.

        ``since`` is a moment of the caller's own, on the same clock
        ``is_settled()`` takes, and asks for the mode only when a write confirmed
        it AFTER that moment. A caller that read the state of a unit asks with
        the moment it read it, to know which of the two modes is the newer: one
        confirmed before the read is not, whatever the registry still holds - and
        a write that confirmed no mode, a fan or the value a unit reports while
        it is off, leaves this answer where it was rather than moving it.

        The moment to pass for a mode a device holds is
        ``ElectraAirConditioner.current_mode_at``, which is when the cloud
        reported it. A caller that passes the moment of a poll of its own, or the
        moment it built the device, is asking about a read that is not the one
        the mode came from - telemetry can arrive after it, and the mode it
        reports is then the newer of the two.
        """
        if since is not None and self._last_mode_at.get(device_id, 0.0) <= since:
            return None

        return self._last_mode.get(device_id)

    async def write(self, device_id: Any, task: Task[WriteResult]) -> WriteResult:
        """Take a write a client just sent, and wait for what came of it.

        The task is kept while its answer is outstanding - including after the
        caller that sent it gives up, which is why it is shielded here - and
        forgotten once the outcome has been taken. It is forgotten only when the
        slot still holds it: writes of one device that overlap - a newer one
        having taken the slot - must not be erased by an older one finishing, or
        the newer write would look absent while it is still awaiting its answer.
        """
        self._pending[device_id] = task
        self._sent_at[device_id] = monotonic()
        task.add_done_callback(partial(self._finished, device_id))

        return await self._await(device_id, task)

    def _finished(self, device_id: Any, task: Task[WriteResult]) -> None:
        """Note when a write was answered, and mark its outcome as taken.

        A write nobody asks about - a caller that gave up on it, and no
        reconciliation after that - would otherwise fail as "exception was never
        retrieved" in the loop's log. Taking it here only marks it seen: awaiting
        the task later still raises whatever it failed with.

        The time is what ``is_settled()`` counts the API's lag from, so it is
        recorded for every write, asked about or not.
        """
        self._settled_at[device_id] = monotonic()
        if not task.cancelled():
            task.exception()

    def has_pending(self, device_id: Any) -> bool:
        """Return whether a write of this device is still waiting for an answer.

        A request that has not answered is still a request the cloud may apply,
        so a device with one is not a device to build the next command on. A
        write whose answer has arrived but was never taken is no longer pending;
        ``take()`` still returns it.
        """
        task = self._pending.get(device_id)
        return task is not None and not task.done()

    async def take(self, device_id: Any) -> WriteResult | None:
        """Return what came of a write of this device nobody has taken yet.

        A write stays askable while it is outstanding and once it has finished:
        a caller that was cancelled, or that stopped waiting on a timeout of its
        own, still learns what the cloud made of it - waiting for the answer
        when it has not arrived yet. It fails with what the write failed with, so
        an unresolved request ends here as ``ElectraApiError`` once the session
        gives up on it, and ``None`` means there is no such write.

        What the answer means for the state of the device is ``is_settled()``'s
        to say, not this method's.
        """
        task = self._pending.get(device_id)
        if task is None:
            return None

        return await self._await(device_id, task)

    async def _await(self, device_id: Any, task: Task[WriteResult]) -> WriteResult:
        """Wait for a write's outcome without letting this caller stop the write.

        A caller that gives up - its own cancellation, or a timeout it imposed -
        must not stop the request: the cloud may still apply it, and the answer
        it gives is what the next command has to be built on. The task is
        shielded for that, and forgotten once it has produced its outcome.

        A write is forgotten only when the slot still holds it: writes of one
        device that overlap - a newer one having taken the slot - must not be
        erased by an older one finishing, or the newer write would look absent
        while it is still awaiting its answer.
        """
        try:
            return await shield(task)
        finally:
            if task.done() and self._pending.get(device_id) is task:
                self._pending.pop(device_id, None)

    def is_settled(self, device_id: Any, since: float | None = None) -> bool:
        """Return whether the state the API serves for this device is current.

        False while a write of it is still waiting for an answer, and while the
        API is still serving the state from before a write it has answered -
        what a fetch in either time brings back is the state that write
        replaced, not the one it left.

        ``since`` asks the same of a moment of the caller's own, on this clock:
        whether the state the API served then already had every write of the
        device applied. A caller that read the cloud at that moment is asking
        whether what it read can be missing a write, and a write sent at or
        after it, or one whose lag had not passed by then, means it can. It is
        ``None`` by default, which asks about now.
        """
        if self.has_pending(device_id):
            return False

        settled_at = self._settled_at.get(device_id)
        if settled_at is None:
            return True

        if since is None:
            return monotonic() - settled_at >= SETTLE_DELAY

        if self._sent_at.get(device_id, 0.0) > since:
            # A write went out after that moment: whether the cloud had applied
            # it by then is not something this can tell, and assuming it had
            # would build a command on a state that may predate it.
            return False

        return since - settled_at >= SETTLE_DELAY

    async def settle(self, device_id: Any) -> WriteResult | None:
        """Wait for a device's write to be answered and for the API to catch up.

        Returns what came of the write, or ``None`` when the device has none -
        once the state the API serves for it is the one the write left behind.
        What a fetch returns after this is that state, so a caller can read the
        device back, or build its next command on what it carries, without
        guessing a window of its own.
        """
        result = await self.take(device_id)
        settled_at = self._settled_at.get(device_id)
        if settled_at is not None:
            await self._wait(settled_at)

        return result

    async def settle_all(self) -> None:
        """Wait for every write in this registry to be answered and to land.

        A caller that is about to hand the account to another client - or to
        drop this one - settles here first: a write still in flight would have
        no one left to report it, and the state the API serves for its device is
        the one from before it until it has had ``SETTLE_DELAY`` to be applied.
        After this returns, a client built in this one's place reads the state
        every write left behind, and has nothing of it to ask about.
        """
        for task in list(self._pending.values()):
            try:
                await shield(task)
            except ElectraApiError as err:
                # The request died without an answer, which leaves the state of
                # its device as unresolved as it was.
                logger.debug("A write was never answered: %s", err)

        await self._wait(max(self._settled_at.values(), default=0.0))

    async def _wait(self, settled_at: float) -> None:
        """Wait out what is left of the API's lag behind a settled write."""
        deadline = settled_at + SETTLE_DELAY
        if deadline > monotonic():
            await sleep(deadline - monotonic())


class ElectraAPI:
    def __init__(
        self,
        websession: ClientSession,
        imei: str | None = None,
        token: str | None = None,
        writes: WriteRegistry | None = None,
    ) -> None:
        """Initialize the client.

        ``writes`` is the registry of the account this client writes to: a
        caller that builds another client for the same account - after a reload,
        say - hands it the same registry, so the client that follows answers for
        the writes this one sent. A caller that never replaces its client gets a
        registry of its own here.
        """
        self._base_url = "https://app.ecpiot.co.il/mobile/mobilecommand"
        self._sid = None
        self._imei = imei
        self._token = token
        self._sid_expiration = 0
        self._last_sid_request_ts = 0
        self._session = websession
        self._phone_number = None
        self._devices: list[ElectraAirConditioner] = []
        self._writes = WriteRegistry() if writes is None else writes

        logger.debug("Initialized Electra API object")

    @property
    def devices(self) -> list[ElectraAirConditioner]:
        return self._devices

    async def _send_request(self, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            resp = await self._session.post(
                url=self._base_url,
                json=payload,
                headers={"user-agent": "Electra Client"},
            )
            json_resp: dict[str, Any] = await resp.json(content_type=None)
        except builtins.TimeoutError as ex:
            raise ElectraApiError(
                f"Failed to communicate with Electra API due to time out: ({ex!s})"
            )
        except ClientError as ex:
            raise ElectraApiError(
                f"Failed to communicate with Electra API due to ClientError: ({ex!s})"
            )
        except JSONDecodeError as ex:
            raise ElectraApiError(f"Received invalid response from Electra API: {ex!s}")

        return json_resp

    async def generate_new_token(self, phone_number: str, imei: str) -> dict[str, Any]:
        payload = {
            "pvdid": 1,
            "id": 99,
            "cmd": "SEND_OTP",
            "data": {"imei": imei, "phone": phone_number},
        }

        return await self._send_request(payload=payload)

    async def validate_one_time_password(
        self, otp: str, imei: str, phone_number: str
    ) -> dict[str, Any]:
        payload = {
            "pvdid": 1,
            "id": 99,
            "cmd": "CHECK_OTP",
            "data": {
                "imei": imei,
                "phone": phone_number,
                "code": otp,
                "os": "android",
                "osver": "M4B30Z",
            },
        }

        return await self._send_request(payload=payload)

    def _sid_expired(self) -> bool:
        current_time = int(datetime.now(tz=UTC).timestamp())
        refresh_in = self._sid_expiration - current_time
        if refresh_in > 0:
            logger.debug("Should refresh in %s minutes", round(refresh_in / 60))

        if current_time < self._sid_expiration:
            return False
        else:
            self._sid = None
            return True

    async def _get_sid(self, force: bool = False) -> None:
        current_ts = int(datetime.now(tz=UTC).timestamp())
        if not force and not self._sid_expired():
            logger.debug("Found valid sid in cache, using it")
            return

        if self._last_sid_request_ts and current_ts < (
            self._last_sid_request_ts + DELAY_BETWEEM_SID_REQUESTS
        ):
            logger.debug(
                "Session ID was requested less than %s minutes ago! waiting in "
                'order to prevent "intruder lockdown"...',
                DELAY_BETWEEM_SID_REQUESTS // 60,
            )
            raise ElectraApiError(
                "Failed to retrieve SID: a session ID was requested less than "
                f"{DELAY_BETWEEM_SID_REQUESTS // 60} minutes ago, waiting in order "
                'to prevent an "intruder lockdown"'
            )

        payload = {
            "pvdid": 1,
            "id": 99,
            "cmd": "VALIDATE_TOKEN",
            "data": {
                "imei": self._imei,
                "token": self._token,
                "os": "android",
                "osver": "M4B30Z",
            },
        }

        # Recorded before the request: a rejected attempt counts against the
        # account's lockout just like an accepted one.
        self._last_sid_request_ts = current_ts

        resp = await self._send_request(payload=payload)

        if resp is None:
            raise ElectraApiError("Failed to retrieve sid")

        data = resp.get(Attributes.DATA) or {}
        if not data.get(Attributes.SID):
            description = data.get(Attributes.DESC)
            if description == Attributes.INTRUDER_LOCKOUT:
                raise ElectraIntruderLockoutError(
                    "Failed to retrieve SID due to Intruder lockout"
                )

            raise ElectraApiError(f"Failed to retrieve SID due to {description}")

        self._sid = data[Attributes.SID]
        self._sid_expiration = current_ts + SID_EXPIRATION
        logger.debug("Successfully acquired session id")

    async def _send_request_with_sid(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Send a request, replaying it once with a renewed session ID.

        The cloud reports a session ID it no longer accepts as a non-success
        status rather than as an error, which used to surface as a hard failure
        until some later call happened to refresh the SID. One renewal plus one
        replay turns that into a call that heals itself.

        A renewal is skipped when the token cannot be validated again — the
        account's lockout protection refuses a second ``VALIDATE_TOKEN`` inside
        ``DELAY_BETWEEM_SID_REQUESTS``, and an account that is locked out has to
        be signed in again by its owner — so the original answer is returned
        unchanged rather than masked by a second error.
        """
        await self._get_sid()
        payload["sid"] = self._sid

        resp = await self._send_request(payload=payload)
        if not isinstance(resp, dict) or resp.get(Attributes.STATUS) == STATUS_SUCCESS:
            # Nothing to retry: either the call went through or the body is not
            # an answer this client can read at all.
            return resp

        logger.debug("Request was refused, renewing the session id and retrying once")
        try:
            await self._get_sid(force=True)
        except ElectraApiError as ex:
            logger.debug("Could not renew the session id: %s", ex)
            return resp

        payload["sid"] = self._sid
        return await self._send_request(payload=payload)

    async def fetch_devices(self) -> None:
        logger.debug("About to Get Electra AC devices")

        payload = {"pvdid": 1, "id": 99, "cmd": "GET_DEVICES"}

        ac_list: list[ElectraAirConditioner] = []
        resp = await self._send_request_with_sid(payload)
        if resp[Attributes.STATUS] == STATUS_SUCCESS:
            devices = (resp.get(Attributes.DATA) or {}).get(Attributes.DEVICES)
            if devices is None:
                raise ElectraApiError(
                    "Failed to fetch devices: the Electra API returned no device list"
                )

            for ac in devices:
                if ac["deviceTypeName"] == "A/C":
                    electra_ac: ElectraAirConditioner = ElectraAirConditioner(ac)
                    logger.debug("Discovered A/C device %s", electra_ac.name)
                    ac_list.append(electra_ac)
                else:
                    logger.debug(
                        "Discovered non-AC device of type %s",
                        ac.get("deviceTypeName"),
                    )

            try:
                async with TaskGroup() as tg:
                    for ac in ac_list:
                        tg.create_task(self.get_last_telemtry(ac))
            except ExceptionGroup as exg:
                # TaskGroup wraps task failures in an ExceptionGroup; surface
                # the underlying API error so callers can catch ElectraApiError.
                for exc in exg.exceptions:
                    if isinstance(exc, ElectraApiError):
                        raise exc from exg
                raise

            for ac in ac_list:
                ac.update_features()

            self._devices = ac_list

        else:
            raise ElectraApiError(f"Failed to fetch devices {resp}")

    async def get_last_telemtry(self, ac: ElectraAirConditioner) -> None:
        logger.debug("Getting AC %s state", ac.name)

        payload = {
            "pvdid": 1,
            "id": 99,
            "cmd": "GET_LAST_TELEMETRY",
            "data": {"id": ac.id, "commandName": "OPER,DIAG_L2"},
        }

        resp = await self._send_request_with_sid(payload)
        if resp[Attributes.STATUS] != STATUS_SUCCESS:
            raise ElectraApiError(f"Failed to get AC operation state: {resp}")
        else:
            ac.update_operation_states(resp[Attributes.DATA])
            self._apply_remembered_mode(ac)

    def _apply_remembered_mode(self, device: ElectraAirConditioner) -> None:
        """Give a device the mode the unit resumes to, when it reports none.

        The mode the unit resumes to is the account's, kept in the registry, so
        a device built again for the same unit - a re-fetch, or a reload that
        builds a new object - carries it instead of starting with no mode and
        resuming a stale one. A device whose own telemetry reports a mode keeps
        it: the state the cloud serves has caught up with every write once it is
        settled, so what it reports is at least as fresh as the last write this
        remembers. A fetch taken before that - inside ``SETTLE_DELAY`` of an
        answered write - is serving the state from before it, and a caller that
        wants the mode a write left reads it after settling.

        What is put here is not an observation of the cloud, so
        ``current_mode_at`` is left as it was: a caller that finds a moment
        there is reading a mode the cloud reported, and one that finds none is
        reading a mode it was told - which is what tells the two apart.
        """
        if device.current_mode is None:
            device.current_mode = self._writes.last_confirmed_mode(device.id)

    async def set_state(self, device: ElectraAirConditioner) -> WriteResult:
        """Send the operation state of a device and report what came of it.

        A write the cloud refuses would leave the value the caller set on the
        device, and the whole state is sent by every command, so the next write
        - whichever command it belongs to - would carry it again. A refusal puts
        the device back to the state the cloud last confirmed, and an accepted
        write confirms the state it was sent, so what the device carries is what
        the cloud has.

        Only a refusal puts the state back. An answer that never arrived cannot
        tell whether the cloud took the write, and undoing one it did take would
        revert a change the user made, so the state is left for the caller to
        reconcile.

        The outcome and the answer it was read from are returned either way, so
        a caller that acts on a refusal itself - or on an answer it cannot read
        - has both without repeating the classification this method makes.

        The request stays askable while its answer is outstanding, and after a
        caller that gave up has gone with it: the cloud can apply a write whose
        answer was lost, so the next command of that device is expected to
        :meth:`settle` it - or ask :meth:`get_pending_write` what came of it -
        before it is built on what the device carries. What the write does to
        the device - a refusal putting its state back, an acceptance confirming
        it - happens when the answer arrives, whether or not a caller is still
        waiting for it.
        """
        task = create_task(self._write_operation_state(device))

        return await self._writes.write(device.id, task)

    def has_pending_write(self, device: ElectraAirConditioner) -> bool:
        """Return whether a write of this device is still waiting for an answer.

        A request that has not answered is still a request the cloud may apply,
        so a device with one is not a device to build the next command on. A
        write whose answer has arrived but was never taken is no longer pending;
        :meth:`get_pending_write` still returns it.

        The writes are the account's rather than this client's, so this reports
        what the registry holds, whoever sent it.
        """
        return self._writes.has_pending(device.id)

    async def get_pending_write(
        self, device: ElectraAirConditioner
    ) -> WriteResult | None:
        """Return what came of a write of this device that nobody has taken yet.

        A write stays askable while it is outstanding and once it has finished:
        a caller that was cancelled, or that stopped waiting on a timeout of its
        own, still learns what the cloud made of it - waiting for the answer
        when it has not arrived yet. It fails with what the write failed with, so
        an unresolved request ends here as ``ElectraApiError`` once the session
        gives up on it, and ``None`` means there is no such write.

        Only this account's writes are here, so a caller that keeps no registry
        between clients has no way to ask after replacing one -
        :meth:`settle_pending_writes` is what it settles them with first. What
        the answer means for the state of the device is :meth:`state_is_settled`'s
        to say, not this method's.
        """
        return await self._writes.take(device.id)

    def state_is_settled(
        self, device: ElectraAirConditioner, since: float | None = None
    ) -> bool:
        """Return whether the state the API serves for this device is current.

        False while a write of it is still waiting for an answer, and while the
        API is still serving the state from before a write it has answered -
        what a fetch in either time brings back is the state that write
        replaced, not the one it left.

        ``since`` asks the same of a moment of the caller's own, on the clock
        ``time.monotonic()`` reads: whether the state the API served then already
        had every write of the device applied. A caller that read the cloud at
        that moment - a setup that fetched its devices, say - is asking whether
        what it read can be missing a write, and a write sent at or after it, or
        one whose lag had not passed by then, means it can.
        """
        return self._writes.is_settled(device.id, since)

    async def settle(self, device: ElectraAirConditioner) -> WriteResult | None:
        """Wait for a device's write to be answered and for the API to catch up.

        Returns what came of the write, or ``None`` when the device has none -
        once the state the API serves for it is the one the write left behind.
        What a fetch returns after this is that state, so a caller can read the
        device back, or build its next command on what it carries, without
        guessing a window of its own.
        """
        return await self._writes.settle(device.id)

    async def settle_pending_writes(self) -> None:
        """Wait for every write of the account to be answered and to land.

        A caller that is about to hand the account to another client - or to
        drop this one - settles here first: a write still in flight would have
        no one left to report it, and the state the API serves for its device is
        the one from before it until it has had ``SETTLE_DELAY`` to be applied.
        After this returns, a client built in this one's place reads the state
        every write left behind, and has nothing of it to ask about.
        """
        await self._writes.settle_all()

    async def _write_operation_state(
        self, device: ElectraAirConditioner
    ) -> WriteResult:
        """Send the whole operation state and classify the answer."""
        payload = {
            "pvdid": 1,
            "id": 99,
            "cmd": "SEND_COMMAND",
            "data": {"id": device.id, "commandJson": device.get_operation_state()},
        }

        result = WriteResult.from_response(await self._send_request_with_sid(payload))
        if result.outcome is WriteOutcome.REFUSED:
            device.restore_operation_state()
        elif result.outcome is WriteOutcome.ACCEPTED:
            device.mark_operation_state_confirmed()
            # The mode the unit resumes to is the account's, so an accepted
            # write leaves it in the registry: the device object is replaced
            # on a re-fetch, and the mode must not go with it.
            mode = device.get_confirmed_mode()
            if mode is not None:
                self._writes.remember_confirmed_mode(device.id, mode)

        return result

    async def get_events(self, device: ElectraAirConditioner) -> list[ElectraEvent]:
        """Return the device's server-side timers.

        The cloud answers ``res: 99`` with a null event list when the request
        carries no device id, so that parameter is what makes this readable at
        all - a call without it looks exactly like an account with no timers.
        """
        data = await self._get_events_data(device)

        events = data.get("events")
        if isinstance(events, str):
            events = loads(events)

        return [ElectraEvent.from_api(event) for event in (events or [])]

    async def get_events_enabled(self, device: ElectraAirConditioner) -> bool:
        """Return whether the device's timers are enabled as a whole.

        This is the per-device switch in the Electra app: with it off, no event
        fires however each one is set. The cloud reports the same flag twice, as
        ``enabled`` in the ``GET_EVENTS`` answer and as ``enableEvents`` on the
        device record.
        """
        enabled = (await self._get_events_data(device)).get("enabled")
        if isinstance(enabled, str):
            return enabled.strip().lower() in ("true", "1", "on")
        return bool(enabled)

    async def set_events_enabled(
        self, device: ElectraAirConditioner, enable: bool
    ) -> None:
        """Enable or disable every timer on a device at once.

        The one command here whose request key differs from every name its
        answers use: it is written as ``enable``. Every other candidate key is
        refused outright, so a wrong one cannot land silently.
        """
        payload = {
            "pvdid": 1,
            "id": 99,
            "cmd": "SET_DEVICE_EVENTS_FLAG",
            "data": {"deviceId": device.id, "enable": enable},
        }

        resp = await self._send_request_with_sid(payload)
        data = resp.get(Attributes.DATA) or {}
        if resp.get(Attributes.STATUS) != STATUS_SUCCESS or (
            data.get(Attributes.RES) != STATUS_SUCCESS
        ):
            raise ElectraApiError(
                f"Failed to set the events flag of {device.name}: {resp}"
            )

    async def create_event(
        self,
        device: ElectraAirConditioner,
        event: ElectraEvent,
    ) -> ElectraEvent:
        """Add a timer and return it as the cloud stored it.

        The id is left out of the request on purpose: the cloud generates one,
        and an id of our own is rejected. The new event is then read back,
        because nothing else reports its id.
        """
        validate_time(event.time)
        known = {existing.event_id for existing in await self.get_events(device)}
        await self._set_event(device, event, include_id=False)

        created = [
            existing
            for existing in await self.get_events(device)
            if existing.event_id not in known
        ]
        if len(created) != 1:
            raise ElectraApiError(
                f"Failed to create the event for {device.name}: the cloud "
                f"answered with {len(created)} new events"
            )

        return created[0]

    async def update_event(
        self,
        device: ElectraAirConditioner,
        event: ElectraEvent,
    ) -> None:
        """Write a changed timer back, e.g. to enable it or move its time."""
        validate_time(event.time)
        await self._set_event(device, event, include_id=True)

    async def delete_event(
        self,
        device: ElectraAirConditioner,
        event_id: str,
    ) -> None:
        """Remove a timer by its event id."""
        payload = {
            "pvdid": 1,
            "id": 99,
            "cmd": "DELETE_EVENT",
            "data": {"deviceId": device.id, "eventId": event_id},
        }

        resp = await self._send_request_with_sid(payload)
        data = resp.get(Attributes.DATA) or {}
        if resp.get(Attributes.STATUS) != STATUS_SUCCESS or (
            data.get(Attributes.RES) != STATUS_SUCCESS
        ):
            raise ElectraApiError(f"Failed to delete the event {event_id}: {resp}")

    async def _get_events_data(self, device: ElectraAirConditioner) -> dict[str, Any]:
        """Fetch the ``GET_EVENTS`` answer, refusing either kind of failure.

        Both failures matter: a non-zero status is an error, while ``res: 99``
        is the answer to a request the cloud could not use at all.
        """
        payload = {
            "pvdid": 1,
            "id": 99,
            "cmd": "GET_EVENTS",
            "data": {"deviceId": device.id},
        }

        resp = await self._send_request_with_sid(payload)
        if resp.get(Attributes.STATUS) != STATUS_SUCCESS:
            raise ElectraApiError(f"Failed to get the events of {device.name}: {resp}")

        data = resp.get(Attributes.DATA) or {}
        if data.get(Attributes.RES) != STATUS_SUCCESS:
            raise ElectraApiError(
                f"Failed to get the events of {device.name}: the cloud answered "
                f"res {data.get(Attributes.RES)!r}"
            )

        return data

    async def _set_event(
        self,
        device: ElectraAirConditioner,
        event: ElectraEvent,
        include_id: bool,
    ) -> None:
        """Create or update one event: the single call the cloud offers for both.

        The event has to sit under an ``event`` key; the fields on their own, or
        under any other wrapper, are answered with ``res: 99``.
        """
        payload = {
            "pvdid": 1,
            "id": 99,
            "cmd": "SET_EVENT",
            "data": {
                "deviceId": device.id,
                "event": event.to_api(include_id=include_id),
            },
        }

        resp = await self._send_request_with_sid(payload)
        data = resp.get(Attributes.DATA) or {}
        if resp.get(Attributes.STATUS) != STATUS_SUCCESS or (
            data.get(Attributes.RES) != STATUS_SUCCESS
        ):
            raise ElectraApiError(
                f"Failed to save the event {event.event_id!r}: {resp}"
            )
