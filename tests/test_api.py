"""Tests for the Electra cloud API client."""

import asyncio
import builtins
import json
from json import JSONDecodeError

import pytest
from aiohttp import ClientError

from electrasmart.api import (
    ElectraAPI,
    ElectraApiError,
    WriteOutcome,
    WriteRegistry,
    WriteResult,
)
from electrasmart.api.const import SETTLE_DELAY
from electrasmart.device import ElectraAirConditioner
from electrasmart.event import ElectraEvent


def _device_record(device_type: str = "A/C") -> dict:
    return {
        "id": "1234123456",
        "name": "Living Room AC",
        "mac": "aa:bb:cc:dd:ee:ff",
        "manufactor": "Electra",
        "deviceTypeName": device_type,
    }


def _device() -> ElectraAirConditioner:
    return ElectraAirConditioner(_device_record())


def _device_with_state() -> ElectraAirConditioner:
    """A device carrying the operation state a telemetry answer brings."""
    device = _device()
    device.update_operation_states(
        {
            "commandJson": {
                "OPER": json.dumps(
                    {
                        "OPER": {
                            "TURN_ON_OFF": "ON",
                            "AC_MODE": "COOL",
                            "SPT": "22",
                            "SHABAT": "OFF",
                        }
                    }
                ),
                "DIAG_L2": json.dumps({"DIAG_L2": {"O_ODU_MODE": "COOL"}}),
            },
            "timeDelta": 5,
        }
    )
    return device


class _FakeResponse:
    """Stands in for the aiohttp response."""

    def __init__(self, payload=None, json_error: Exception | None = None) -> None:
        self._payload = payload
        self._json_error = json_error

    async def json(self, content_type=None):
        if self._json_error is not None:
            raise self._json_error
        return self._payload


class _FakeSession:
    """Stands in for the aiohttp client session, recording what was sent."""

    def __init__(self, response=None, error: Exception | None = None) -> None:
        self._response = response
        self._error = error
        self.requests: list[dict] = []

    async def post(self, url=None, json=None, headers=None):
        self.requests.append({"url": url, "json": json, "headers": headers})
        if self._error is not None:
            raise self._error
        return self._response


def _api_without_sid(monkeypatch, writes: WriteRegistry | None = None) -> ElectraAPI:
    """An API object whose session ID lookup never reaches the network."""
    api = ElectraAPI(  # type: ignore[arg-type]
        websession=None,
        imei="2b95000012345678",
        token="a-token",
        writes=writes,
    )

    async def _get_sid(force: bool = False) -> None:
        return None

    monkeypatch.setattr(api, "_get_sid", _get_sid)
    return api


def _api_returning(monkeypatch, response) -> tuple[ElectraAPI, list]:
    """An API object answering `response`, plus the payloads it sent."""
    api = _api_without_sid(monkeypatch)
    sent: list[dict] = []

    async def _send_request(payload: dict) -> dict:
        sent.append(payload)
        return response

    monkeypatch.setattr(api, "_send_request", _send_request)
    return api, sent


def _api_with_send_request(monkeypatch, response) -> tuple[ElectraAPI, list]:
    """An API object answering `response`, with the real session ID lookup."""
    api = ElectraAPI(  # type: ignore[arg-type]
        websession=None, imei="2b95000012345678", token="a-token"
    )
    sent: list[dict] = []

    async def _send_request(payload: dict) -> dict:
        sent.append(payload)
        return response

    monkeypatch.setattr(api, "_send_request", _send_request)
    return api, sent


def _api_with_a_held_write(monkeypatch, response) -> tuple:
    """An API object whose write request is not answered until the test says so.

    Returns the API, an event that is set once the request has gone out, and the
    event that releases its answer.
    """
    api = _api_without_sid(monkeypatch)
    sent = asyncio.Event()
    answered = asyncio.Event()

    async def _send_request(payload: dict) -> dict:
        sent.set()
        await answered.wait()
        if isinstance(response, Exception):
            raise response
        return response

    monkeypatch.setattr(api, "_send_request", _send_request)
    return api, sent, answered


def _telemetry(oper: dict[str, str], diag: dict[str, str]) -> dict:
    return {
        "commandJson": {
            "OPER": json.dumps({"OPER": oper}),
            "DIAG_L2": json.dumps({"DIAG_L2": diag}),
        },
        "timeDelta": 5,
    }


def test_send_request_posts_to_the_api_endpoint() -> None:
    session = _FakeSession(
        _FakeResponse({"status": 0, "data": {"sid": "a-session-id"}})
    )
    api = ElectraAPI(websession=session)  # type: ignore[arg-type]

    result = asyncio.run(api._send_request({"cmd": "GET_DEVICES"}))

    assert result == {"status": 0, "data": {"sid": "a-session-id"}}
    assert session.requests == [
        {
            "url": "https://app.ecpiot.co.il/mobile/mobilecommand",
            "json": {"cmd": "GET_DEVICES"},
            "headers": {"user-agent": "Electra Client"},
        }
    ]


def test_send_request_reports_a_timeout_as_an_api_error() -> None:
    session = _FakeSession(error=builtins.TimeoutError("too slow"))
    api = ElectraAPI(websession=session)  # type: ignore[arg-type]

    with pytest.raises(ElectraApiError) as err:
        asyncio.run(api._send_request({"cmd": "GET_DEVICES"}))

    assert "time out" in str(err.value)


def test_send_request_reports_a_client_error_as_an_api_error() -> None:
    session = _FakeSession(error=ClientError("connection reset"))
    api = ElectraAPI(websession=session)  # type: ignore[arg-type]

    with pytest.raises(ElectraApiError) as err:
        asyncio.run(api._send_request({"cmd": "GET_DEVICES"}))

    assert "ClientError" in str(err.value)


def test_send_request_reports_invalid_json_as_an_api_error() -> None:
    session = _FakeSession(
        _FakeResponse(json_error=JSONDecodeError("bad", "<html>", 0))
    )
    api = ElectraAPI(websession=session)  # type: ignore[arg-type]

    with pytest.raises(ElectraApiError) as err:
        asyncio.run(api._send_request({"cmd": "GET_DEVICES"}))

    assert "invalid response" in str(err.value)


def test_generate_new_token_asks_the_api_to_send_a_code() -> None:
    session = _FakeSession(_FakeResponse({"status": 0, "data": {"res": 0}}))
    api = ElectraAPI(websession=session)  # type: ignore[arg-type]

    result = asyncio.run(api.generate_new_token("0501234567", "2b95000012345678"))

    assert result == {"status": 0, "data": {"res": 0}}
    assert session.requests[0]["json"] == {
        "pvdid": 1,
        "id": 99,
        "cmd": "SEND_OTP",
        "data": {"imei": "2b95000012345678", "phone": "0501234567"},
    }


def test_validate_one_time_password_asks_the_api_to_check_the_code() -> None:
    session = _FakeSession(_FakeResponse({"status": 0, "data": {"res": 0}}))
    api = ElectraAPI(websession=session)  # type: ignore[arg-type]

    result = asyncio.run(
        api.validate_one_time_password("1234", "2b95000012345678", "0501234567")
    )

    assert result == {"status": 0, "data": {"res": 0}}
    assert session.requests[0]["json"] == {
        "pvdid": 1,
        "id": 99,
        "cmd": "CHECK_OTP",
        "data": {
            "imei": "2b95000012345678",
            "phone": "0501234567",
            "code": "1234",
            "os": "android",
            "osver": "M4B30Z",
        },
    }


def test_get_sid_without_a_response_raises(monkeypatch) -> None:
    """An answer with no body must not be read as a session ID."""
    api, _ = _api_with_send_request(monkeypatch, None)

    with pytest.raises(ElectraApiError) as err:
        asyncio.run(api._get_sid())

    assert "Failed to retrieve sid" in str(err.value)


def test_fetch_devices_ignores_devices_that_are_not_air_conditioners(
    monkeypatch,
) -> None:
    api, _ = _api_returning(
        monkeypatch,
        {
            "status": 0,
            "data": {
                "devices": [
                    _device_record(),
                    _device_record(device_type="SENSOR"),
                ]
            },
        },
    )

    asyncio.run(api.fetch_devices())

    assert [ac.name for ac in api.devices] == ["Living Room AC"]


def test_fetch_devices_raises_when_the_api_reports_a_failure(monkeypatch) -> None:
    api, _ = _api_returning(monkeypatch, {"status": 1, "data": {}})

    with pytest.raises(ElectraApiError):
        asyncio.run(api.fetch_devices())


def test_fetch_devices_surfaces_a_telemetry_failure(monkeypatch) -> None:
    """A failing telemetry task must reach the caller as an API error.

    The tasks run in a TaskGroup, which wraps whatever they raise in an
    ExceptionGroup; the API error has to survive that wrapping.
    """
    api, _ = _api_returning(
        monkeypatch,
        {"status": 0, "data": {"devices": [_device_record()]}},
    )

    async def _get_last_telemtry(ac) -> None:
        raise ElectraApiError("Failed to get AC operation state")

    monkeypatch.setattr(api, "get_last_telemtry", _get_last_telemtry)

    with pytest.raises(ElectraApiError):
        asyncio.run(api.fetch_devices())


def test_fetch_devices_surfaces_an_unexpected_telemetry_failure(monkeypatch) -> None:
    """Anything that is not an API error is re-raised as it is."""
    api, _ = _api_returning(
        monkeypatch,
        {"status": 0, "data": {"devices": [_device_record()]}},
    )

    async def _get_last_telemtry(ac) -> None:
        raise ValueError("unexpected")

    monkeypatch.setattr(api, "get_last_telemtry", _get_last_telemtry)

    with pytest.raises(ExceptionGroup) as err:
        asyncio.run(api.fetch_devices())

    assert not isinstance(err.value.exceptions[0], ElectraApiError)


def test_get_last_telemetry_raises_when_the_api_reports_a_failure(
    monkeypatch,
) -> None:
    api, _ = _api_returning(monkeypatch, {"status": 1, "data": {}})

    with pytest.raises(ElectraApiError):
        asyncio.run(api.get_last_telemtry(_device()))


def test_get_last_telemetry_updates_the_device(monkeypatch) -> None:
    api, _ = _api_returning(
        monkeypatch,
        {
            "status": 0,
            "data": _telemetry({"AC_MODE": "COOL", "SPT": "22"}, {"I_RAT": "22"}),
        },
    )
    device = _device()

    asyncio.run(api.get_last_telemtry(device))

    assert device.get_mode() == "COOL"
    assert device.get_sensor_temperature() == 22


def test_set_state_sends_the_operation_state(monkeypatch) -> None:
    api, sent = _api_returning(monkeypatch, {"status": 0, "data": {"res": 0}})
    device = _device()

    result = asyncio.run(api.set_state(device))

    assert result.outcome is WriteOutcome.ACCEPTED
    assert result.response == {"status": 0, "data": {"res": 0}}
    assert sent[0]["cmd"] == "SEND_COMMAND"
    assert sent[0]["data"] == {
        "id": "1234123456",
        "commandJson": json.dumps({"OPER": {}}),
    }


def test_set_state_puts_the_state_back_when_the_cloud_refuses_it(
    monkeypatch,
) -> None:
    """A refused write does not stay in the state the device carries.

    The whole state goes out with every command, so a value the cloud refused
    would be sent again by the next write, whichever command that is.
    """
    api, sent = _api_returning(monkeypatch, {"status": 0, "data": {"res": 1}})
    device = _device_with_state()
    device.set_temperature(25)
    device.set_shabat_mode(True)

    result = asyncio.run(api.set_state(device))

    assert result.outcome is WriteOutcome.REFUSED
    assert json.loads(sent[0]["data"]["commandJson"])["OPER"]["SPT"] == "25"
    assert device.get_temperature() == 22
    assert device.get_shabat_mode() is False


def test_set_state_keeps_the_change_when_the_cloud_takes_it(monkeypatch) -> None:
    """An accepted write becomes the state a later refusal puts back."""
    api, _ = _api_returning(monkeypatch, {"status": 0, "data": {"res": 0}})
    device = _device_with_state()
    device.set_temperature(25)

    assert asyncio.run(api.set_state(device)).outcome is WriteOutcome.ACCEPTED

    assert device.get_temperature() == 25

    # The state the cloud took is the one the next refused write goes back to,
    # not the one from before it.
    api, _ = _api_returning(monkeypatch, {"status": 0, "data": {"res": 1}})
    device.set_temperature(27)
    device.set_shabat_mode(True)

    asyncio.run(api.set_state(device))

    assert device.get_temperature() == 25
    assert device.get_shabat_mode() is False


@pytest.mark.parametrize("response", [None, {"status": True, "data": {"res": 0}}])
def test_set_state_keeps_the_change_when_the_answer_is_unreadable(
    monkeypatch, response
) -> None:
    """An answer that says nothing cannot tell whether the write landed.

    Putting the state back would revert a change the cloud may well have taken,
    so an unreadable body - one that never arrived, or one whose code is not a
    code this contract defines - is left alone for the caller to reconcile. A
    code of the wrong shape is not a refusal: nothing in it says the cloud
    turned the write down.
    """
    api, _ = _api_returning(monkeypatch, response)
    device = _device_with_state()
    device.set_temperature(25)

    result = asyncio.run(api.set_state(device))

    assert result.outcome is WriteOutcome.UNREADABLE
    assert result.response == response
    assert device.get_temperature() == 25


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        ({"status": 0, "data": {"res": 0}}, WriteOutcome.ACCEPTED),
        ({"status": 0, "data": {"res": 1}}, WriteOutcome.REFUSED),
        ({"status": 1, "data": {"res": 0}}, WriteOutcome.REFUSED),
        # A refusal at the top level needs no per-request code to be one.
        ({"status": 1}, WriteOutcome.REFUSED),
        # A code that is not one this contract defines is not a refusal.
        ({"status": True, "data": {"res": 0}}, WriteOutcome.UNREADABLE),
        ({"status": 0, "data": {"res": True}}, WriteOutcome.UNREADABLE),
        ({"status": "0", "data": {"res": 0}}, WriteOutcome.UNREADABLE),
        ({"status": 0}, WriteOutcome.UNREADABLE),
        ({"status": 0, "data": {}}, WriteOutcome.UNREADABLE),
        ({"status": 0, "data": None}, WriteOutcome.UNREADABLE),
        ({"status": 0, "data": {"res": 0, "res_desc": "done"}}, WriteOutcome.ACCEPTED),
        (None, WriteOutcome.UNREADABLE),
        ([], WriteOutcome.UNREADABLE),
        ("refused", WriteOutcome.UNREADABLE),
    ],
)
def test_the_outcome_is_read_out_of_the_answer(response, expected) -> None:
    """The one classification both the library and its callers act on."""
    result = WriteResult.from_response(response)

    assert result.outcome is expected
    assert result.response == response


def _api_answering_each_call(
    monkeypatch, responses: list[dict | None], writes: WriteRegistry | None = None
) -> tuple[ElectraAPI, list[dict], list[bool]]:
    """An API object answering every call with the next response.

    Returns the API, the payloads it sent, and which session ID lookups were
    forced renewals.
    """
    api = ElectraAPI(  # type: ignore[arg-type]
        websession=None, imei="2b95000012345678", token="a-token", writes=writes
    )
    sent: list[dict] = []
    renewals: list[bool] = []

    async def _send_request(payload: dict) -> dict:
        sent.append(dict(payload))
        return responses[min(len(sent) - 1, len(responses) - 1)]

    async def _get_sid(force: bool = False) -> None:
        renewals.append(force)
        if force:
            api._sid = "renewed-sid"

    monkeypatch.setattr(api, "_send_request", _send_request)
    monkeypatch.setattr(api, "_get_sid", _get_sid)
    return api, sent, renewals


def test_a_successful_request_does_not_renew_the_session_id(monkeypatch) -> None:
    api, sent, renewals = _api_answering_each_call(
        monkeypatch, [{"status": 0, "data": {"devices": []}}]
    )

    asyncio.run(api.fetch_devices())

    assert len(sent) == 1
    assert renewals == [False]


def test_a_refused_request_is_replayed_with_a_renewed_session_id(monkeypatch) -> None:
    """A session ID the cloud no longer accepts heals itself."""
    api, sent, renewals = _api_answering_each_call(
        monkeypatch,
        [
            {"status": 1, "data": {}},
            {"status": 0, "data": {"devices": [_device_record()]}},
        ],
    )

    asyncio.run(api.fetch_devices())

    assert [payload["cmd"] for payload in sent[:2]] == ["GET_DEVICES", "GET_DEVICES"]
    assert [payload["sid"] for payload in sent[:2]] == [None, "renewed-sid"]
    # One forced renewal for the replay, the rest are ordinary lookups.
    assert renewals == [False, True, False]
    assert [ac.name for ac in api.devices] == ["Living Room AC"]


def test_a_refused_request_that_cannot_be_renewed_reports_the_refusal(
    monkeypatch,
) -> None:
    """The lockout protection refuses a second token validation.

    The original answer is what the caller gets then: a renewal error would
    hide why the request failed in the first place.
    """
    api = ElectraAPI(  # type: ignore[arg-type]
        websession=None, imei="2b95000012345678", token="a-token"
    )
    sent: list[dict] = []

    async def _send_request(payload: dict) -> dict:
        sent.append(dict(payload))
        return {"status": 1, "data": {}}

    async def _get_sid(force: bool = False) -> None:
        if force:
            raise ElectraApiError("a session ID was requested less than 5 minutes ago")

    monkeypatch.setattr(api, "_send_request", _send_request)
    monkeypatch.setattr(api, "_get_sid", _get_sid)

    with pytest.raises(ElectraApiError) as err:
        asyncio.run(api.fetch_devices())

    assert "Failed to fetch devices" in str(err.value)
    assert len(sent) == 1


def test_an_unreadable_body_is_returned_without_a_retry(monkeypatch) -> None:
    """A body this client cannot read is not a stale session ID."""
    api, sent, renewals = _api_answering_each_call(monkeypatch, [None])

    result = asyncio.run(api._send_request_with_sid({"cmd": "GET_DEVICES"}))

    assert result is None
    assert len(sent) == 1
    assert renewals == [False]


def test_set_state_replays_a_refused_command(monkeypatch) -> None:
    api, sent, _ = _api_answering_each_call(
        monkeypatch, [{"status": 1}, {"status": 0, "data": {"res": 0}}]
    )

    result = asyncio.run(api.set_state(_device()))

    assert result.outcome is WriteOutcome.ACCEPTED
    assert result.response == {"status": 0, "data": {"res": 0}}
    assert [payload["sid"] for payload in sent] == [None, "renewed-sid"]


def _events_answer(
    events, *, res: int = 0, status: int = 0, enabled: object = True
) -> dict:
    """A ``GET_EVENTS`` answer, with the event list stringified as the cloud does."""
    return {
        "status": status,
        "data": {
            "enabled": enabled,
            "events": events if isinstance(events, str) else json.dumps(events),
            "res": res,
        },
    }


def _timer(event_id: str = "a-timer-id") -> dict:
    return {
        "eventId": event_id,
        "time": "17:58",
        "days": 94,
        "enabled": False,
        "actionsJson": {"TURN_ON_OFF": "ON", "SPT": "21"},
    }


def test_get_events_asks_for_the_device_and_parses_the_timers(monkeypatch) -> None:
    api, sent, _ = _api_answering_each_call(monkeypatch, [_events_answer([_timer()])])

    events = asyncio.run(api.get_events(_device()))

    assert sent[0]["cmd"] == "GET_EVENTS"
    assert sent[0]["data"] == {"deviceId": "1234123456"}
    assert [event.event_id for event in events] == ["a-timer-id"]
    assert events[0].weekdays == (
        "monday",
        "tuesday",
        "wednesday",
        "thursday",
        "saturday",
    )
    assert events[0].actions == {"TURN_ON_OFF": "ON", "SPT": "21"}


def test_get_events_accepts_an_already_parsed_list(monkeypatch) -> None:
    api, _, _ = _api_answering_each_call(
        monkeypatch,
        [{"status": 0, "data": {"enabled": True, "events": [_timer()], "res": 0}}],
    )

    events = asyncio.run(api.get_events(_device()))

    assert [event.event_id for event in events] == ["a-timer-id"]


def test_get_events_is_empty_when_the_cloud_sends_no_list(monkeypatch) -> None:
    api, _, _ = _api_answering_each_call(monkeypatch, [_events_answer(None)])

    assert asyncio.run(api.get_events(_device())) == []


def test_get_events_raises_when_the_cloud_reports_a_failure(monkeypatch) -> None:
    api, _, _ = _api_answering_each_call(monkeypatch, [_events_answer(None, status=1)])

    with pytest.raises(ElectraApiError, match="Failed to get the events"):
        asyncio.run(api.get_events(_device()))


def test_get_events_raises_when_the_request_was_refused(monkeypatch) -> None:
    """Without a device id the cloud answers res 99 rather than an error."""
    api, _, _ = _api_answering_each_call(monkeypatch, [_events_answer(None, res=99)])

    with pytest.raises(ElectraApiError, match="res 99"):
        asyncio.run(api.get_events(_device()))


def test_create_event_leaves_the_id_out_and_reads_the_new_timer_back(
    monkeypatch,
) -> None:
    api, sent, _ = _api_answering_each_call(
        monkeypatch,
        [
            _events_answer([]),
            {"status": 0, "data": {"res": 0}},
            _events_answer([_timer()]),
        ],
    )
    new = ElectraEvent("", "17:58", 94, False, {"TURN_ON_OFF": "ON"})

    created = asyncio.run(api.create_event(_device(), new))

    set_event = sent[1]
    assert set_event["cmd"] == "SET_EVENT"
    assert set_event["data"]["deviceId"] == "1234123456"
    assert "eventId" not in set_event["data"]["event"]
    assert created.event_id == "a-timer-id"


def test_create_event_checks_the_time_before_calling_the_cloud(monkeypatch) -> None:
    api, sent, _ = _api_answering_each_call(monkeypatch, [])

    with pytest.raises(ValueError, match="HH:MM"):
        asyncio.run(
            api.create_event(_device(), ElectraEvent("", "24:00", 127, True, {}))
        )

    assert sent == []


def test_create_event_raises_when_the_new_timer_does_not_appear(monkeypatch) -> None:
    api, _, _ = _api_answering_each_call(
        monkeypatch,
        [
            _events_answer([]),
            {"status": 0, "data": {"res": 0}},
            _events_answer([]),
        ],
    )

    with pytest.raises(ElectraApiError, match="0 new events"):
        asyncio.run(
            api.create_event(_device(), ElectraEvent("", "17:58", 127, False, {}))
        )


def test_update_event_posts_the_existing_id(monkeypatch) -> None:
    api, sent, _ = _api_answering_each_call(
        monkeypatch, [{"status": 0, "data": {"res": 0}}]
    )

    asyncio.run(
        api.update_event(
            _device(), ElectraEvent("a-timer-id", "06:15", 127, True, {"SPT": "22"})
        )
    )

    assert sent[0]["data"]["event"] == {
        "eventId": "a-timer-id",
        "time": "06:15",
        "days": 127,
        "enabled": True,
        "actionsJson": {"SPT": "22"},
    }


def test_update_event_raises_when_the_save_is_refused(monkeypatch) -> None:
    api, _, _ = _api_answering_each_call(
        monkeypatch, [{"status": 0, "data": {"res": 99}}]
    )

    with pytest.raises(ElectraApiError, match="Failed to save the event"):
        asyncio.run(
            api.update_event(_device(), ElectraEvent("an-id", "06:15", 127, True, {}))
        )


def test_update_event_raises_when_the_cloud_reports_a_failure(monkeypatch) -> None:
    api, _, _ = _api_answering_each_call(
        monkeypatch, [{"status": 1, "data": {"res": 0}}]
    )

    with pytest.raises(ElectraApiError, match="Failed to save the event"):
        asyncio.run(
            api.update_event(_device(), ElectraEvent("an-id", "06:15", 127, True, {}))
        )


def test_delete_event_posts_the_event_id(monkeypatch) -> None:
    api, sent, _ = _api_answering_each_call(
        monkeypatch, [{"status": 0, "data": {"res": 0}}]
    )

    asyncio.run(api.delete_event(_device(), "a-timer-id"))

    assert sent[0]["cmd"] == "DELETE_EVENT"
    assert sent[0]["data"] == {"deviceId": "1234123456", "eventId": "a-timer-id"}


def test_delete_event_raises_when_the_delete_is_refused(monkeypatch) -> None:
    api, _, _ = _api_answering_each_call(
        monkeypatch, [{"status": 0, "data": {"res": 100}}]
    )

    with pytest.raises(ElectraApiError, match="Failed to delete the event"):
        asyncio.run(api.delete_event(_device(), "a-timer-id"))


def test_delete_event_raises_when_the_cloud_reports_a_failure(monkeypatch) -> None:
    api, _, _ = _api_answering_each_call(
        monkeypatch, [{"status": 1, "data": {"res": 0}}]
    )

    with pytest.raises(ElectraApiError, match="Failed to delete the event"):
        asyncio.run(api.delete_event(_device(), "a-timer-id"))


def test_get_events_enabled_reads_the_top_level_flag(monkeypatch) -> None:
    api, sent, _ = _api_answering_each_call(
        monkeypatch, [_events_answer([], enabled=True)]
    )

    assert asyncio.run(api.get_events_enabled(_device())) is True
    assert sent[0]["cmd"] == "GET_EVENTS"


def test_get_events_enabled_parses_a_flag_sent_as_a_string(monkeypatch) -> None:
    api, _, _ = _api_answering_each_call(
        monkeypatch, [_events_answer([], enabled="false")]
    )

    assert asyncio.run(api.get_events_enabled(_device())) is False


def test_get_events_enabled_is_false_when_the_cloud_omits_it(monkeypatch) -> None:
    api, _, _ = _api_answering_each_call(
        monkeypatch, [{"status": 0, "data": {"events": "null", "res": 0}}]
    )

    assert asyncio.run(api.get_events_enabled(_device())) is False


def test_set_events_enabled_writes_the_enable_key(monkeypatch) -> None:
    """The request key is ``enable``; every name its answers use is refused."""
    api, sent, _ = _api_answering_each_call(
        monkeypatch, [{"status": 0, "data": {"res": 0}}]
    )

    asyncio.run(api.set_events_enabled(_device(), False))

    assert sent[0]["cmd"] == "SET_DEVICE_EVENTS_FLAG"
    assert sent[0]["data"] == {"deviceId": "1234123456", "enable": False}


def test_set_events_enabled_raises_when_the_command_is_refused(monkeypatch) -> None:
    api, _, _ = _api_answering_each_call(
        monkeypatch, [{"status": 0, "data": {"res": 99}}]
    )

    with pytest.raises(ElectraApiError, match="Failed to set the events flag"):
        asyncio.run(api.set_events_enabled(_device(), False))


def test_set_events_enabled_raises_when_the_cloud_reports_a_failure(
    monkeypatch,
) -> None:
    api, _, _ = _api_answering_each_call(
        monkeypatch, [{"status": 1, "data": {"res": 0}}]
    )

    with pytest.raises(ElectraApiError, match="Failed to set the events flag"):
        asyncio.run(api.set_events_enabled(_device(), False))


def test_no_write_is_pending_before_one_is_sent(monkeypatch) -> None:
    api, _ = _api_returning(monkeypatch, {"status": 0, "data": {"res": 0}})

    assert not api.has_pending_write(_device())
    assert asyncio.run(api.get_pending_write(_device())) is None


def test_an_answered_write_leaves_nothing_pending(monkeypatch) -> None:
    api, _ = _api_returning(monkeypatch, {"status": 0, "data": {"res": 0}})
    device = _device()

    assert asyncio.run(api.set_state(device)).outcome is WriteOutcome.ACCEPTED

    assert not api.has_pending_write(device)
    assert asyncio.run(api.get_pending_write(device)) is None


def test_a_write_whose_caller_gave_up_stays_askable(monkeypatch) -> None:
    """The request outlives the caller that stopped waiting for it.

    The cloud can apply a write whose answer was lost, so a caller that gave up
    - a cancelled command, or a timeout of its own - must not stop the request:
    what it eventually answers is what the next command is built on.
    """
    api, sent, answered = _api_with_a_held_write(
        monkeypatch, {"status": 0, "data": {"res": 0}}
    )
    device = _device()

    async def _scenario() -> WriteResult | None:
        caller = asyncio.ensure_future(api.set_state(device))
        await sent.wait()
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller

        assert api.has_pending_write(device), "the write must outlive its caller"

        answered.set()
        return await api.get_pending_write(device)

    result = asyncio.run(_scenario())

    assert result is not None
    assert result.outcome is WriteOutcome.ACCEPTED
    assert not api.has_pending_write(device)
    assert asyncio.run(api.get_pending_write(device)) is None


def test_a_write_that_failed_after_its_caller_gave_up_reports_that(monkeypatch) -> None:
    """An unresolved write ends as the failure it met, not as silence.

    The session gives up on a request eventually, so a caller that comes back
    for the outcome is told the write failed rather than left waiting forever.
    """
    api, sent, answered = _api_with_a_held_write(monkeypatch, ElectraApiError("gone"))
    device = _device()

    async def _scenario() -> None:
        caller = asyncio.ensure_future(api.set_state(device))
        await sent.wait()
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller

        answered.set()
        with pytest.raises(ElectraApiError):
            await api.get_pending_write(device)

    asyncio.run(_scenario())

    assert not api.has_pending_write(device)


def test_a_finished_write_does_not_erase_a_newer_outstanding_one(monkeypatch) -> None:
    """An older write finishing leaves a newer one of the same device pending.

    Writes of one device share its slot, so a write must forget only its own
    entry: popping the slot blindly would make the newer, still-outstanding
    write look absent to `has_pending_write`.
    """
    api = _api_without_sid(monkeypatch)
    sent: asyncio.Queue = asyncio.Queue()
    released = [asyncio.Event(), asyncio.Event()]
    calls = {"n": 0}

    async def _send_request(payload: dict) -> dict:
        index = calls["n"]
        calls["n"] += 1
        sent.put_nowait(index)
        await released[index].wait()
        return {"status": 0, "data": {"res": 0}}

    monkeypatch.setattr(api, "_send_request", _send_request)
    device = _device()

    async def _scenario() -> bool:
        older = asyncio.ensure_future(api.set_state(device))
        assert await sent.get() == 0
        newer = asyncio.ensure_future(api.set_state(device))
        assert await sent.get() == 1

        released[0].set()
        await older  # the older write finishes while the newer is in flight

        pending = api.has_pending_write(device)

        released[1].set()
        await newer
        return pending

    assert asyncio.run(_scenario()), "the newer write is still awaiting its answer"


def test_the_state_of_a_device_with_no_write_is_settled(monkeypatch) -> None:
    """A device nobody wrote to has nothing to catch up with."""
    api, _ = _api_returning(monkeypatch, {"status": 0, "data": {"res": 0}})

    assert api.state_is_settled(_device())


def test_the_state_is_not_settled_while_a_write_is_outstanding(monkeypatch) -> None:
    """What a fetch brings back while a write is out is the state it replaced."""
    api, sent, answered = _api_with_a_held_write(
        monkeypatch, {"status": 0, "data": {"res": 0}}
    )
    device = _device()

    async def _scenario() -> bool:
        caller = asyncio.ensure_future(api.set_state(device))
        await sent.wait()
        outstanding = api.state_is_settled(device)

        answered.set()
        await caller
        return outstanding

    assert not asyncio.run(_scenario())


def test_the_state_is_not_settled_until_the_api_has_caught_up(monkeypatch) -> None:
    """The API keeps serving the state from before a write for `SETTLE_DELAY`.

    The lag is the library's to know, so a caller asks whether the state has
    caught up rather than timing a window of its own.
    """
    api, _ = _api_returning(monkeypatch, {"status": 0, "data": {"res": 0}})
    device = _device()
    clock = [1000.0]
    monkeypatch.setattr("electrasmart.api.monotonic", lambda: clock[0])

    assert asyncio.run(api.set_state(device)).outcome is WriteOutcome.ACCEPTED
    assert not api.state_is_settled(device), "the answer has only just arrived"

    clock[0] += SETTLE_DELAY
    assert api.state_is_settled(device)


def test_the_state_is_settled_as_of_a_moment_the_caller_asks_about(monkeypatch) -> None:
    """A caller can ask whether the state it read at a moment of its own is current.

    A setup that fetched its devices asks about the moment it read them: a write
    sent after it, or one whose lag had not passed by then, means what it read
    can be missing that write - and neither is visible from the state of now.
    """
    api, _ = _api_returning(monkeypatch, {"status": 0, "data": {"res": 0}})
    device = _device()
    clock = [1000.0]
    monkeypatch.setattr("electrasmart.api.monotonic", lambda: clock[0])

    before = clock[0]
    assert api.state_is_settled(device, since=before), "nothing was written then"

    clock[0] += 10
    assert asyncio.run(api.set_state(device)).outcome is WriteOutcome.ACCEPTED

    assert not api.state_is_settled(device, since=before), "a write went out after it"
    assert not api.state_is_settled(device, since=clock[0] + SETTLE_DELAY - 1), (
        "the API still serves the state from before it"
    )
    assert api.state_is_settled(device, since=clock[0] + SETTLE_DELAY)


def test_a_confirmed_mode_is_not_newer_than_a_state_read_after_it(monkeypatch) -> None:
    """A mode confirmed before a caller read the state is not newer than it.

    A caller that read the state of a unit at a moment of its own asks with that
    moment, and keeps the mode it read: the account's memory is the newer answer
    only when a write confirmed a mode after the read. A write that confirmed no
    mode - a fan, or the value a unit reports while it is off - leaves it where
    it was rather than moving it past what the caller read.
    """
    writes = WriteRegistry()
    clock = [1000.0]
    monkeypatch.setattr("electrasmart.api.monotonic", lambda: clock[0])

    writes.remember_confirmed_mode("a-device", "HEAT")
    read_at = clock[0]

    assert writes.last_confirmed_mode("a-device", since=read_at) is None, (
        "confirmed as the state was read, so it is not newer than it"
    )
    assert writes.last_confirmed_mode("a-device") == "HEAT", (
        "without a moment to compare, it is the mode the unit resumes to"
    )

    clock[0] += 1.0
    writes.remember_confirmed_mode("a-device", "COOL")

    assert writes.last_confirmed_mode("a-device", since=read_at) == "COOL"
    assert writes.last_confirmed_mode("another-device", since=read_at) is None


def test_a_write_that_confirms_no_mode_leaves_the_answer_where_it_was(
    monkeypatch,
) -> None:
    """A mode confirmed after a read stands, whatever a later write confirms.

    The library records a mode only for a write the cloud accepted as one, so a
    write of anything else - a fan, or a unit turned off - does not move the
    moment the mode was confirmed, and a caller asking whether the mode is newer
    than what it read still gets it.
    """
    writes = WriteRegistry()
    clock = [1000.0]
    monkeypatch.setattr("electrasmart.api.monotonic", lambda: clock[0])

    read_at = clock[0]
    clock[0] += 1.0
    writes.remember_confirmed_mode("a-device", "HEAT")

    clock[0] += 60.0

    assert writes.last_confirmed_mode("a-device", since=read_at) == "HEAT"


def test_a_mode_the_cloud_reported_after_a_write_is_the_newer_one(monkeypatch) -> None:
    """A caller weighs the mode it holds by when the cloud reported it.

    The moment to ask with is the one the device carries - when the cloud
    reported the mode it holds - not the moment of a read of the caller's own: a
    poll of its own, or the moment the device was built, is not the read the mode
    came from, and telemetry that arrives after it is then the newer of the two
    without being seen as it.
    """
    writes = WriteRegistry()
    clock = [1000.0]
    monkeypatch.setattr("electrasmart.device.monotonic", lambda: clock[0])
    monkeypatch.setattr("electrasmart.api.monotonic", lambda: clock[0])

    writes.remember_confirmed_mode("1234123456", "HEAT")
    clock[0] += 60.0
    # The cloud reports a mode of its own after that write was confirmed.
    device = _device_with_state()

    assert device.current_mode == "COOL"
    assert device.current_mode_at == clock[0]
    assert (
        writes.last_confirmed_mode(device.id, since=device.current_mode_at) is None
    ), "the mode the cloud reported after the write is the newer of the two"

    clock[0] += 1.0
    writes.remember_confirmed_mode(device.id, "HEAT")

    assert (
        writes.last_confirmed_mode(device.id, since=device.current_mode_at) == "HEAT"
    ), "a mode confirmed after that read is the newer one"


def test_a_mode_seeded_from_the_registry_is_not_an_observation(monkeypatch) -> None:
    """A mode the registry lends a device is not one the cloud reported.

    A device the cloud reports no mode for is given the account's, so a unit it
    is told to resume carries it. That mode was not observed, so it carries no
    moment - and a caller reading the moment knows whether it holds what the unit
    was seen in or what it was told, which is what tells an older remembered mode
    from a newer mode the cloud reported.
    """
    writes = WriteRegistry()
    writes.remember_confirmed_mode("1234123456", "HEAT")
    api = _api_without_sid(monkeypatch, writes)

    async def _send_request(payload: dict) -> dict:
        return {
            "status": 0,
            "data": {
                "timeDelta": 0,
                "commandJson": {
                    "OPER": json.dumps(
                        {"OPER": {"TURN_ON_OFF": "OFF", "AC_MODE": "STBY"}}
                    ),
                    "DIAG_L2": json.dumps({"DIAG_L2": {}}),
                },
            },
        }

    monkeypatch.setattr(api, "_send_request", _send_request)
    device = _device()

    asyncio.run(api.get_last_telemtry(device))

    assert device.current_mode == "HEAT", "the unit resumes the account's mode"
    assert device.current_mode_at is None, "but the cloud did not report it"


def test_settle_waits_out_the_lag_and_reports_the_write(monkeypatch) -> None:
    """Settling a device waits for its write and for the API's lag behind it.

    What a fetch returns after `settle()` is the state the write left behind,
    which is what lets a caller read the device back without a window of its
    own - and without having to keep the client that sent the write.
    """
    api, sent, answered = _api_with_a_held_write(
        monkeypatch, {"status": 0, "data": {"res": 0}}
    )
    device = _device()
    clock = [1000.0]
    waits: list[float] = []

    async def _sleep(delay: float) -> None:
        waits.append(delay)
        clock[0] += delay

    monkeypatch.setattr("electrasmart.api.monotonic", lambda: clock[0])
    monkeypatch.setattr("electrasmart.api.sleep", _sleep)

    async def _scenario() -> WriteResult | None:
        caller = asyncio.ensure_future(api.set_state(device))
        await sent.wait()
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller

        answered.set()
        return await api.settle(device)

    result = asyncio.run(_scenario())

    assert result is not None
    assert result.outcome is WriteOutcome.ACCEPTED
    assert waits == [SETTLE_DELAY]
    assert api.state_is_settled(device)


def test_settling_a_device_with_no_write_does_not_wait(monkeypatch) -> None:
    """Nothing was written, so the state has nothing to catch up with."""
    api, _ = _api_returning(monkeypatch, {"status": 0, "data": {"res": 0}})
    waits: list[float] = []

    async def _sleep(delay: float) -> None:
        waits.append(delay)

    monkeypatch.setattr("electrasmart.api.sleep", _sleep)

    assert asyncio.run(api.settle(_device())) is None
    assert waits == []


def test_settling_every_write_waits_for_all_of_them(monkeypatch) -> None:
    """Handing the account over waits for every write this client sent.

    A client built in this one's place has no way to ask about them, so they are
    all answered - and their lag waited out - before it takes over.
    """
    api = _api_without_sid(monkeypatch)
    sent: asyncio.Queue = asyncio.Queue()
    released = [asyncio.Event(), asyncio.Event()]
    calls = {"n": 0}
    clock = [1000.0]
    waits: list[float] = []

    async def _send_request(payload: dict) -> dict:
        index = calls["n"]
        calls["n"] += 1
        sent.put_nowait(index)
        await released[index].wait()
        return {"status": 0, "data": {"res": 0}}

    async def _sleep(delay: float) -> None:
        waits.append(delay)
        clock[0] += delay

    monkeypatch.setattr(api, "_send_request", _send_request)
    monkeypatch.setattr("electrasmart.api.monotonic", lambda: clock[0])
    monkeypatch.setattr("electrasmart.api.sleep", _sleep)

    first = ElectraAirConditioner(_device_record())
    second = ElectraAirConditioner(_device_record() | {"id": "6543214321"})

    async def _scenario() -> None:
        writes = [
            asyncio.ensure_future(api.set_state(first)),
            asyncio.ensure_future(api.set_state(second)),
        ]
        assert {await sent.get(), await sent.get()} == {0, 1}
        for event in released:
            event.set()
        await asyncio.gather(*writes)

        await api.settle_pending_writes()

    asyncio.run(_scenario())

    assert waits == [SETTLE_DELAY]
    assert api.state_is_settled(first)
    assert api.state_is_settled(second)


def test_settling_every_write_reports_one_that_was_never_answered(monkeypatch) -> None:
    """A write that died without an answer does not stop the handover.

    Its device is left as unresolved as it was, which is what the caller that
    follows has to read back.
    """
    api, sent, answered = _api_with_a_held_write(monkeypatch, ElectraApiError("gone"))
    device = _device()
    clock = [1000.0]
    waits: list[float] = []

    async def _sleep(delay: float) -> None:
        waits.append(delay)
        clock[0] += delay

    monkeypatch.setattr("electrasmart.api.monotonic", lambda: clock[0])
    monkeypatch.setattr("electrasmart.api.sleep", _sleep)

    async def _scenario() -> None:
        caller = asyncio.ensure_future(api.set_state(device))
        await sent.wait()
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller

        answered.set()
        await api.settle_pending_writes()

    asyncio.run(_scenario())

    assert waits == [SETTLE_DELAY], "the state still lags behind the attempt"
    assert not api.has_pending_write(device)


def test_settling_every_write_without_writes_does_not_wait(monkeypatch) -> None:
    """A client that never wrote has nothing to hand over."""
    api, _ = _api_returning(monkeypatch, {"status": 0, "data": {"res": 0}})
    waits: list[float] = []

    async def _sleep(delay: float) -> None:
        waits.append(delay)

    monkeypatch.setattr("electrasmart.api.sleep", _sleep)

    asyncio.run(api.settle_pending_writes())

    assert waits == []


def test_a_write_is_answered_by_the_client_that_replaces_its_own(monkeypatch) -> None:
    """A write belongs to the account, not to the client that sent it.

    The cloud can apply a request whose answer was lost, and a caller that
    replaces its client - an entry reloading, say - still has to know what
    became of it. A client built with the same registry answers for it, and
    reports the state of that device as unsettled until it has.
    """
    writes = WriteRegistry()
    api = _api_without_sid(monkeypatch, writes=writes)
    sent = asyncio.Event()
    answered = asyncio.Event()

    async def _send_request(payload: dict) -> dict:
        sent.set()
        await answered.wait()
        return {"status": 0, "data": {"res": 0}}

    monkeypatch.setattr(api, "_send_request", _send_request)
    device = _device()

    async def _scenario() -> tuple[bool, WriteResult | None]:
        caller = asyncio.ensure_future(api.set_state(device))
        await sent.wait()
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller

        replacement = _api_without_sid(monkeypatch, writes=writes)
        settled = replacement.state_is_settled(device)

        answered.set()
        return settled, await replacement.get_pending_write(device)

    settled, result = asyncio.run(_scenario())

    assert not settled, "the write is still the account's to report"
    assert result is not None
    assert result.outcome is WriteOutcome.ACCEPTED


def test_a_client_built_without_the_registry_knows_nothing_of_the_write(
    monkeypatch,
) -> None:
    """Handing the registry over is what carries a write across clients.

    A client that is given none keeps its own, so a caller that wants a write
    followed past the client that sent it has to pass the registry on.
    """
    api, sent, answered = _api_with_a_held_write(
        monkeypatch, {"status": 0, "data": {"res": 0}}
    )
    device = _device()
    other = _api_without_sid(monkeypatch)

    async def _scenario() -> tuple[bool, WriteResult | None]:
        caller = asyncio.ensure_future(api.set_state(device))
        await sent.wait()
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller

        settled = other.state_is_settled(device)
        result = await other.get_pending_write(device)

        answered.set()
        assert await api.get_pending_write(device) is not None
        return settled, result

    settled, result = asyncio.run(_scenario())

    assert settled, "the other client has a registry of its own"
    assert result is None


def test_a_mode_a_write_accepted_survives_a_device_being_built_again(
    monkeypatch,
) -> None:
    """The mode the unit resumes to belongs to the account, not to one object.

    A device built again for the same unit - a re-fetch, or a reload that builds
    a new object - starts with no mode of its own, so a mode a write accepted
    would be lost and the unit would resume a stale one.
    """
    api, _, _ = _api_answering_each_call(
        monkeypatch,
        [
            {"status": 0, "data": {"res": 0}},
            {
                "status": 0,
                "data": _telemetry({"AC_MODE": "STBY"}, {"O_ODU_MODE": "IDLE"}),
            },
        ],
    )
    accepted = _device_with_state()
    accepted.set_mode("HEAT")

    assert asyncio.run(api.set_state(accepted)).outcome is WriteOutcome.ACCEPTED

    rebuilt = _device()
    asyncio.run(api.get_last_telemtry(rebuilt))

    assert rebuilt.get_last_mode() == "HEAT"


def test_a_mode_the_telemetry_reports_is_not_overridden_by_the_remembered_one(
    monkeypatch,
) -> None:
    """A unit that reports its own mode keeps it: that is fresher than a write."""
    api, _, _ = _api_answering_each_call(
        monkeypatch,
        [
            {"status": 0, "data": {"res": 0}},
            {
                "status": 0,
                "data": _telemetry({"AC_MODE": "COOL"}, {"O_ODU_MODE": "COOL"}),
            },
        ],
    )
    accepted = _device_with_state()
    accepted.set_mode("HEAT")

    assert asyncio.run(api.set_state(accepted)).outcome is WriteOutcome.ACCEPTED

    rebuilt = _device()
    asyncio.run(api.get_last_telemtry(rebuilt))

    assert rebuilt.get_last_mode() == "COOL"


def test_the_remembered_mode_outlives_the_client_that_wrote_it(
    monkeypatch,
) -> None:
    """It is the account's, so the client a reload builds carries it too."""
    registry = WriteRegistry()
    first, _, _ = _api_answering_each_call(
        monkeypatch, [{"status": 0, "data": {"res": 0}}], writes=registry
    )
    accepted = _device_with_state()
    accepted.set_mode("HEAT")

    assert asyncio.run(first.set_state(accepted)).outcome is WriteOutcome.ACCEPTED

    second, _, _ = _api_answering_each_call(
        monkeypatch,
        [
            {
                "status": 0,
                "data": _telemetry({"AC_MODE": "STBY"}, {"O_ODU_MODE": "IDLE"}),
            }
        ],
        writes=registry,
    )
    rebuilt = _device()
    asyncio.run(second.get_last_telemtry(rebuilt))

    assert rebuilt.get_last_mode() == "HEAT"


def test_an_accepted_turn_off_keeps_the_mode_the_unit_resumes_to(
    monkeypatch,
) -> None:
    """Turning a unit off writes ``STBY`` over ``AC_MODE``, which is not a mode.

    A unit without ``TURN_ON_OFF`` carries the power state in ``AC_MODE``, so
    the accepted turn-off must not be remembered as the mode to resume to.
    """
    api, _, _ = _api_answering_each_call(
        monkeypatch,
        [
            {"status": 0, "data": {"res": 0}},
            {"status": 0, "data": {"res": 0}},
            {
                "status": 0,
                "data": _telemetry({"AC_MODE": "STBY"}, {"O_ODU_MODE": "IDLE"}),
            },
        ],
    )
    unit = _device()
    unit.update_operation_states(
        _telemetry({"AC_MODE": "COOL", "SPT": "22"}, {"O_ODU_MODE": "COOL"})
    )
    unit.set_mode("HEAT")

    assert asyncio.run(api.set_state(unit)).outcome is WriteOutcome.ACCEPTED

    unit.turn_off()

    assert asyncio.run(api.set_state(unit)).outcome is WriteOutcome.ACCEPTED

    rebuilt = _device()
    asyncio.run(api.get_last_telemtry(rebuilt))

    assert rebuilt.get_last_mode() == "HEAT"
