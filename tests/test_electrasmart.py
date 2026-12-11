"""Regression tests for the fixes on top of pyElectra 1.2.4."""

import asyncio
import json

import pytest

from electrasmart.api import (
    ElectraAPI,
    ElectraApiError,
    ElectraIntruderLockoutError,
)
from electrasmart.device import ElectraAirConditioner


def _device_record() -> dict:
    return {
        "id": "1234123456",
        "name": "Living Room AC",
        "regdate": "2023-01-01 00:00:00",
        "model": "HTPC-12",
        "mac": "aa:bb:cc:dd:ee:ff",
        "sn": "SN123",
        "manufactor": "Electra",
        "deviceTypeName": "A/C",
        "status": "1",
        "deviceToken": "some-token",
    }


def _telemetry(raw_temp: int) -> dict:
    return {
        "commandJson": {
            "OPER": json.dumps({"OPER": {"TURN_ON_OFF": "ON", "SPT": "22"}}),
            "DIAG_L2": json.dumps(
                {"DIAG_L2": {"I_RAT": str(raw_temp), "O_ODU_MODE": "COOL"}}
            ),
        },
        "timeDelta": 5,
    }


def test_device_without_device_token_does_not_crash() -> None:
    """The deviceToken field is optional on some units."""
    record = _device_record()
    del record["deviceToken"]

    ac = ElectraAirConditioner(record)

    assert ac.token == ""


def test_device_with_device_token() -> None:
    ac = ElectraAirConditioner(_device_record())
    assert ac.token == "some-token"


def test_raw_x256_temperature_is_normalized() -> None:
    """Raw 5632 == 22 °C; the ×256 left-shift must be undone."""
    ac = ElectraAirConditioner(_device_record())
    ac.update_operation_states(_telemetry(5632))
    assert ac.get_sensor_temperature() == 22


def test_already_normalized_temperature_is_left_alone() -> None:
    """Some units report the value already normalized; don't shift it again."""
    ac = ElectraAirConditioner(_device_record())
    ac.update_operation_states(_telemetry(22))
    assert ac.get_sensor_temperature() == 22


def test_negative_raw_x256_temperature_is_normalized() -> None:
    """An encoded -1280 is -5 °C, and it reaches the room temperature too."""
    ac = ElectraAirConditioner(_device_record())
    ac.update_operation_states(_telemetry(-1280))
    assert ac.get_sensor_temperature() == -5


def test_missing_telemetry_leaves_no_temperature() -> None:
    ac = ElectraAirConditioner(_device_record())
    assert ac.get_sensor_temperature() is None


def test_incomplete_telemetry_is_skipped() -> None:
    """Devices that answer with an empty commandJson must not raise."""
    ac = ElectraAirConditioner(_device_record())

    for payload in (
        {},
        {"commandJson": None, "timeDelta": 5},
        {"commandJson": {"OPER": None, "DIAG_L2": None}, "timeDelta": 5},
        {"commandJson": {"OPER": "", "DIAG_L2": ""}, "timeDelta": 5},
    ):
        ac.update_operation_states(payload)

    assert ac.get_sensor_temperature() is None
    assert ac._oper_data == {}


def _telemetry_for(
    oper: dict[str, str], diag: dict[str, str], time_delta: int = 5
) -> dict:
    return {
        "commandJson": {
            "OPER": json.dumps({"OPER": oper}),
            "DIAG_L2": json.dumps({"DIAG_L2": diag}),
        },
        "timeDelta": time_delta,
    }


def _legacy_telemetry(ac_mode: str, odu_mode: str) -> dict:
    """Telemetry for a unit with no ``TURN_ON_OFF`` field.

    On these units ``AC_MODE`` carries the power state and ``O_ODU_MODE`` keeps
    reporting the mode the unit was last running in, even while it is off.
    """
    return _telemetry_for({"AC_MODE": ac_mode, "SPT": "22"}, {"O_ODU_MODE": odu_mode})


def _legacy_off_telemetry(odu_mode: str = "COOL") -> dict:
    return _legacy_telemetry("STBY", odu_mode)


def test_legacy_unit_turn_on_restores_the_last_mode() -> None:
    """Turning a legacy unit on must not fall back to a hard-coded mode."""
    ac = ElectraAirConditioner(_device_record())
    ac.update_operation_states(_legacy_off_telemetry())
    assert not ac.is_on()

    assert ac.turn_on() is True

    assert ac.is_on()
    assert ac.get_mode() == "COOL"
    assert json.loads(ac.get_operation_state())["OPER"]["AC_MODE"] == "COOL"


def test_legacy_turn_on_restores_a_mode_set_outside_this_library() -> None:
    """A mode last set from the Electra app must be visible to turn_on()."""
    ac = ElectraAirConditioner(_device_record())
    ac.update_operation_states(_legacy_off_telemetry(odu_mode="HEAT"))

    assert ac.get_last_mode() == "HEAT"
    assert ac.turn_on() is True
    assert ac.get_mode() == "HEAT"


def test_legacy_turn_off_writes_stby_but_keeps_the_mode_recoverable() -> None:
    ac = ElectraAirConditioner(_device_record())
    ac.update_operation_states(_legacy_telemetry("COOL", "COOL"))

    ac.turn_off()
    assert not ac.is_on()
    assert ac.get_mode() == "STBY"

    # The next poll reports STBY as AC_MODE, with O_ODU_MODE still COOL.
    ac.update_operation_states(_legacy_off_telemetry())
    assert ac.get_last_mode() == "COOL"


def test_a_poll_that_catches_the_unit_off_and_idle_keeps_the_last_mode() -> None:
    """The outdoor unit only runs on demand, so an idle poll must not erase it."""
    ac = ElectraAirConditioner(_device_record())
    # The unit runs in HEAT while the outdoor unit has not started.
    ac.update_operation_states(_legacy_telemetry("HEAT", "IDLE"))
    assert ac.get_last_mode() == "HEAT"

    ac.turn_off()
    # A later poll, with the unit off and the outdoor unit still idle, must not
    # overwrite the remembered mode with a placeholder.
    ac.update_operation_states(_legacy_off_telemetry(odu_mode="IDLE"))

    assert ac.get_last_mode() == "HEAT"
    assert ac.turn_on() is True
    assert ac.get_mode() == "HEAT"


def test_the_running_mode_is_read_from_ac_mode_and_not_only_the_odu() -> None:
    """A mode the outdoor unit never ran is still remembered from AC_MODE."""
    ac = ElectraAirConditioner(_device_record())
    ac.update_operation_states(_legacy_telemetry("DRY", "IDLE"))

    assert ac.get_last_mode() == "DRY"


def test_ac_mode_wins_over_a_stale_odu_mode() -> None:
    ac = ElectraAirConditioner(_device_record())
    ac.update_operation_states(_legacy_telemetry("HEAT", "COOL"))

    assert ac.get_last_mode() == "HEAT"


def test_legacy_turn_on_without_a_known_mode_reports_failure() -> None:
    """No usable previous mode -> callers must be able to fall back."""
    for odu_mode in ("IDLE", "OFF", "0", ""):
        ac = ElectraAirConditioner(_device_record())
        ac.update_operation_states(_legacy_off_telemetry(odu_mode=odu_mode))

        assert ac.get_last_mode() is None
        assert ac.turn_on() is False
        assert not ac.is_on()
        assert ac.get_mode() == "STBY"


def test_turn_on_off_unit_keeps_ac_mode_untouched() -> None:
    """Units with TURN_ON_OFF store the mode separately from the power flag."""
    ac = ElectraAirConditioner(_device_record())
    ac.update_operation_states(
        _telemetry_for(
            {"AC_MODE": "COOL", "TURN_ON_OFF": "OFF"}, {"O_ODU_MODE": "COOL"}
        )
    )
    assert not ac.is_on()

    assert ac.turn_on() is True

    assert ac.is_on()
    assert ac.get_mode() == "COOL"


def test_turn_on_is_a_noop_when_already_on() -> None:
    ac = ElectraAirConditioner(_device_record())
    ac.update_operation_states(_legacy_telemetry("COOL", "COOL"))
    oper_before = dict(ac._oper_data)

    assert ac.turn_on() is True
    assert ac._oper_data == oper_before


def test_turn_off_is_a_noop_when_already_off() -> None:
    ac = ElectraAirConditioner(_device_record())
    ac.update_operation_states(_legacy_off_telemetry())
    oper_before = dict(ac._oper_data)

    ac.turn_off()
    assert ac._oper_data == oper_before


def test_missing_odu_mode_does_not_break_the_update() -> None:
    """Not every unit reports O_ODU_MODE; that must not raise."""
    ac = ElectraAirConditioner(_device_record())
    ac.update_operation_states(_telemetry_for({"AC_MODE": "STBY"}, {}))

    assert ac.current_mode is None
    assert ac.current_mode_at is None
    assert ac.get_last_mode() is None
    assert ac.turn_on() is False


def test_a_poll_that_reports_no_mode_keeps_the_moment_of_the_last_one(
    monkeypatch,
) -> None:
    """The moment a mode was reported moves only when the cloud reports one.

    A unit that is off and idle reports no mode, and the last real one is kept
    along with when it was seen. A poll of that kind must not make the mode look
    more recently observed than it was: a caller asking whether a write of its
    own confirmed a newer mode would then be told no about one that is.
    """
    ac = ElectraAirConditioner(_device_record())
    clock = [1000.0]
    monkeypatch.setattr("electrasmart.device.monotonic", lambda: clock[0])

    ac.update_operation_states(_telemetry_for({"AC_MODE": "COOL"}, {}))

    assert ac.current_mode == "COOL"
    assert ac.current_mode_at == 1000.0

    clock[0] += 60.0
    ac.update_operation_states(_telemetry_for({"AC_MODE": "STBY"}, {}))

    assert ac.current_mode == "COOL", "the last mode seen is kept"
    assert ac.current_mode_at == 1000.0, "and so is when it was seen"


def _api_returning(monkeypatch, response: dict) -> ElectraAPI:
    """An API object whose SID lookup and HTTP call both return canned data."""
    api = ElectraAPI(websession=None)  # type: ignore[arg-type]

    async def _get_sid(force: bool = False) -> None:
        return None

    async def _send_request(payload: dict) -> dict:
        return response

    monkeypatch.setattr(api, "_get_sid", _get_sid)
    monkeypatch.setattr(api, "_send_request", _send_request)
    return api


def test_fetch_devices_without_a_device_list_raises(monkeypatch) -> None:
    """A successful response with a null device list must not be iterated."""
    api = _api_returning(monkeypatch, {"status": 0, "data": {"devices": None}})

    with pytest.raises(ElectraApiError):
        asyncio.run(api.fetch_devices())


def test_fetch_devices_without_a_data_block_raises(monkeypatch) -> None:
    api = _api_returning(monkeypatch, {"status": 0, "data": None})

    with pytest.raises(ElectraApiError):
        asyncio.run(api.fetch_devices())


def test_fetch_devices_accepts_an_account_with_no_devices(monkeypatch) -> None:
    """An empty device list is not an error; it simply yields no devices."""
    api = _api_returning(monkeypatch, {"status": 0, "data": {"devices": []}})

    asyncio.run(api.fetch_devices())

    assert api.devices == []


def test_fetch_devices_discovers_an_ac(monkeypatch) -> None:
    api = _api_returning(
        monkeypatch, {"status": 0, "data": {"devices": [_device_record()]}}
    )

    asyncio.run(api.fetch_devices())

    assert [ac.name for ac in api.devices] == ["Living Room AC"]


def _sid_response(sid: str | None = None, res_desc: str | None = None) -> dict:
    return {"status": 0, "data": {"sid": sid, "res_desc": res_desc}}


def _api_with_responses(monkeypatch, responses: list) -> tuple[ElectraAPI, list]:
    """An API object answering with `responses` in order, plus what it sent.

    The last response is reused once the list runs out.
    """
    api = ElectraAPI(websession=None)  # type: ignore[arg-type]
    sent: list[dict] = []

    async def _send_request(payload: dict) -> dict:
        sent.append(payload)
        return responses[min(len(sent) - 1, len(responses) - 1)]

    monkeypatch.setattr(api, "_send_request", _send_request)
    return api, sent


def test_successful_sid_request_is_cached(monkeypatch) -> None:
    api, sent = _api_with_responses(monkeypatch, [_sid_response(sid="a-session-id")])

    asyncio.run(api._get_sid())

    assert api._sid == "a-session-id"

    asyncio.run(api._get_sid())

    assert len(sent) == 1


def test_intruder_lockout_raises_a_distinct_error(monkeypatch) -> None:
    """The vendor lockout must be distinguishable from a transient failure."""
    api, _ = _api_with_responses(
        monkeypatch, [_sid_response(res_desc="Intruder lockout")]
    )

    with pytest.raises(ElectraIntruderLockoutError):
        asyncio.run(api._get_sid())


def test_lockout_stops_further_sid_requests(monkeypatch) -> None:
    """Retrying into a lockout is what keeps the account locked out."""
    api, sent = _api_with_responses(
        monkeypatch, [_sid_response(res_desc="Intruder lockout")]
    )

    with pytest.raises(ElectraIntruderLockoutError):
        asyncio.run(api._get_sid())

    with pytest.raises(ElectraApiError) as err:
        asyncio.run(api._get_sid())

    assert not isinstance(err.value, ElectraIntruderLockoutError)
    assert len(sent) == 1


def test_a_rejected_sid_request_also_arms_the_delay(monkeypatch) -> None:
    """A request that failed for any other reason still counts as an attempt."""
    api, sent = _api_with_responses(
        monkeypatch, [_sid_response(res_desc="Something else")]
    )

    with pytest.raises(ElectraApiError):
        asyncio.run(api._get_sid())

    with pytest.raises(ElectraApiError):
        asyncio.run(api._get_sid())

    assert len(sent) == 1


def test_force_does_not_bypass_the_delay(monkeypatch) -> None:
    """`force` skips the cache, not the vendor's rate limit."""
    api, sent = _api_with_responses(monkeypatch, [_sid_response(sid="a-session-id")])

    asyncio.run(api._get_sid())

    with pytest.raises(ElectraApiError):
        asyncio.run(api._get_sid(force=True))

    assert len(sent) == 1


def test_sid_response_without_a_data_block_does_not_crash(monkeypatch) -> None:
    api, _ = _api_with_responses(monkeypatch, [{"status": 0, "data": None}])

    with pytest.raises(ElectraApiError):
        asyncio.run(api._get_sid())
