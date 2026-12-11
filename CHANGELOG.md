# Changelog

## 2.5.0

- New: `ElectraAirConditioner.current_mode_at` is when the cloud last reported
  `current_mode`, on the clock `time.monotonic()` reads, or `None` when no poll
  has reported one. It is the moment to pass to `last_confirmed_mode()` for a
  mode a device holds: a caller that passes a moment of its own - a poll, or the
  moment it built the device - asks about a read the mode did not come from, and
  telemetry that arrived after it is then the newer of the two without being seen
  as it. A poll that catches the unit off and idle reports no mode, so the last
  one seen is kept with the moment it was seen rather than looking freshly
  observed.

- New: a mode the registry lends a device, through `_apply_remembered_mode()`, is
  not an observation of the cloud and leaves `current_mode_at` as it was. A
  caller reading that moment therefore knows whether the mode it holds is what
  the unit was seen in or what it was told, which is what tells an older
  remembered mode from a newer one the cloud reported.

## 2.4.0

- New: `last_confirmed_mode()` takes an optional `since`, a moment on the clock
  `time.monotonic()` reads, and answers the mode the unit resumes to only when a
  write confirmed it after that moment. A caller that read the state of a unit -
  a setup that fetched its devices - has two modes to weigh: the one the read
  reported, and the one an accepted write of its own confirmed. It asks with the
  moment it read, and keeps the mode it read unless the account's is newer. A
  mode confirmed before the read is not newer than it, whatever the registry
  still holds; a write that confirmed no mode - a fan, or the value a unit
  reports while it is off - leaves the answer where it was rather than moving it
  past what the caller read. Without `since` the answer is the mode itself, as
  before.

## 2.3.0

- New: the mode a unit resumes to is kept for the account, not on the device
  object that happens to hold it. A device built again for the same unit - a
  re-fetch, or a reload that builds a new object - starts with no mode of its
  own, so a mode a command accepted was lost and the unit resumed a stale one.
  `WriteRegistry.remember_confirmed_mode()` keeps the mode the last accepted
  write confirmed, by device id, and `last_confirmed_mode()` answers it, so the
  value outlives both the device object and the client that wrote it. A fetch
  hands it to a device whose own telemetry reports no mode, which is the state
  an off and idle unit is in; a device the telemetry does report a mode for
  keeps it.

## 2.2.1

- New: `state_is_settled()` takes an optional `since`, a moment on the clock
  `time.monotonic()` reads. It asks whether the state the API served at that
  moment already had every write of the device applied, which is what a caller
  that read the cloud then - a setup that fetched its devices, say - has to know:
  a write sent at or after it, or one whose lag had not passed by then, means
  what it read can be missing that write. A caller can now ask about the moment
  it read rather than counting the commands of its own that ran while it did.
  Without `since` the question is about now, as before.

## 2.2.0

- New: the client says when the state it serves has caught up with a write.
  `state_is_settled()` is False while a write of a device is outstanding and
  while the API is still serving the state from before one it has answered - it
  keeps doing that for `SETTLE_DELAY`, which the library owns from here, so a
  caller no longer has to know that window itself. `settle()` waits for a
  device's write to be answered and for that lag to pass, so what a fetch
  returns after it is the state the write left behind.
- New: `WriteRegistry` is the account's record of the writes whose outcomes have
  not been taken, and `ElectraAPI` takes one as its `writes` argument. A write
  belongs to the account rather than to the client that sent it, so a caller
  that replaces its client hands the same registry to the new one and the new
  client answers for the write - which is what an integration does instead of
  keeping the client that sent it alive to ask about it later. A client built
  without a registry keeps one of its own.
- New: `settle_pending_writes()` waits for every write in the registry to be
  answered and to land. A caller that is about to hand the account to another
  client - or to drop this one - settles here first, so nothing is left in
  flight or lagging behind for the one that follows.

## 2.1.1

- Fixed: a write could be forgotten while it was still outstanding. Writes of
  one device share a single slot, and the older of two writes that overlapped
  cleared that slot as it finished without checking whose it was, so
  `has_pending_write()` reported no write pending while the newer write was
  still awaiting its answer - the one state a caller must not build the next
  command on. The slot is now cleared only by the write it holds.

## 2.1.0

- New: a write whose answer has not arrived stays askable. `set_state()` keeps
  its request while it is outstanding - and after a caller that gave up has gone
  with it - so `has_pending_write()` says whether a device still has a write in
  flight, and `get_pending_write()` returns what the cloud made of it, waiting
  for the answer when it has not arrived yet. A cancelled caller no longer
  cancels the request, so the answer that eventually comes is not lost.

  This is the question a caller cannot answer for itself: the cloud can apply a
  request whose answer was lost, and a read of the telemetry cannot tell a write
  that landed late from one that never landed at all. A device with an
  outstanding write is therefore not a device to build the next command on.
  What is kept is this client's own writes: a caller that discards the client
  and builds another has no way to ask about a request the first one sent, so
  the question is bounded by the client's lifetime.

## 2.0.0

- **Breaking:** `set_state()` returns a `WriteResult` instead of the answer it
  received. The result carries what the cloud made of the write -
  `WriteOutcome.ACCEPTED`, `REFUSED` or `UNREADABLE` - and the answer it was
  read from, so a caller no longer has to repeat the classification this library
  already makes in order to decide whether to put the state back or to reconcile
  the write itself.

  The rule is the one this library already applied, with one difference: an
  answer whose code is not a code the contract defines - a boolean, a string, or
  a body that is not a mapping at all - is `UNREADABLE` rather than a refusal.
  Nothing in such an answer says the cloud turned the write down, and only a
  refusal puts the state back, so a caller reconciles an unreadable answer
  instead of having a value it may have written reverted underneath it.

- New: `ElectraAirConditioner.get_confirmed_mode()` returns the mode the cloud
  last confirmed the unit is in, or `None` when the state it confirmed carries
  no mode. `get_last_mode()` answers a different question - the last mode the
  unit was seen running in, which outlives telemetry that reports no mode (a
  unit that is off and idle omits it). A caller that has to know whether a mode
  change landed, and not merely what the mode was when the unit last ran, asks
  this one.

## 1.2.16

- Fixed: a write the cloud refused stayed on the device. Every command sends
  the whole operation state, so a value the cloud refused was carried by the
  next write - whichever command it belonged to - and could land later. The
  state is now put back to the one the cloud last confirmed: the state the last
  telemetry brought, or the one an accepted write was sent, which
  `mark_operation_state_confirmed()` records. A caller holding its own copy can
  put that back instead with the new
  `ElectraAirConditioner.restore_operation_state()`.

  Only a refusal puts the state back. An answer that never arrived cannot tell
  whether the cloud took the write, and undoing one it did take would revert a
  change the user made, so that state is left for the caller to reconcile.

## 1.2.15

- Fixed: a legacy unit (no `TURN_ON_OFF` field) could not restore the mode it
  was last running in once it had been off and idle. `get_last_mode()` read
  `DIAG_L2.O_ODU_MODE`, but that is the OUTDOOR unit's CURRENT mode and reads
  `IDLE` whenever the outdoor unit is not running - which is most of the time,
  since it only runs when the system calls for it. `AC_MODE` carries the mode
  only while the unit runs (it is overwritten with `STBY` on power-off). The
  last real mode seen is now kept: `update_operation_states()` only updates
  `current_mode` with a value from `MODE_VALUES`, reading it from `AC_MODE`
  first and `O_ODU_MODE` second, so a poll that catches the unit off and idle no
  longer erases it. `turn_on()` therefore restores the real mode instead of the
  caller falling back to COOL. Units with `TURN_ON_OFF` are unaffected - they
  keep the mode in `AC_MODE` and never consult this.

## 1.2.14

- New: `get_measurement_fault(field)` decodes the `DIAG_L2` sensor-health flags,
  and `get_indoor_coil_sensor_fault()` / `get_return_air_sensor_fault()` name the
  two of them this library can decode (`I_BAD_ICT` and `I_BAD_RAT`). The healthy
  value of these flags is not identical across models - `NORM` on one unit,
  `NORMAL` for `O_RLT_BAD` / `O_RGT_BAD` on another - so the comparison belongs
  here instead of in each caller. Both return `None` when the unit does not
  report the field, and `get_measurement_fault()` also returns `None` for a flag
  it has no observed sentinel for: `O_PROT_STAT` / `O_PROT_RESON` read `0` when
  healthy on some units, so a `NORM`-prefix test would report a permanent fault
  on those.

## 1.2.13

- Fixed: the docstrings of `get_timer_mode()` / `set_timer_mode()` and the
  `event` module described `OPER.TIMER` as a unit-side indication that nothing
  drives. The app drives it: every timer enabled or disabled in the app's own UI
  moved that field and no other one, measured live, while the same change made
  over this API left it untouched. It is the app's "at least one timer is armed"
  note, and it goes stale for a client that changes timers over the API.
  Documentation only - no API change.

## 1.2.12

- New: the server-side timers are readable and writable. `OPER.TIMER` only says
  that one is set; the schedule itself lives in the account's events, and this
  release exposes them: `get_events(device)` returns `ElectraEvent` objects,
  `create_event(device, event)` adds one, `update_event(device, event)` writes a
  changed one back and `delete_event(device, event_id)` removes one. An event is
  a local `HH:MM` time, a weekday mask, an enabled flag and a partial `OPER` map
  (`actions`) applied when it fires.
  `GET_EVENTS` needs the device id in its data - without it the cloud answers
  `res: 99` with a null event list, which looks exactly like an account with no
  timers. `SET_EVENT` wants the event under an `event` key, and takes an omitted
  `eventId` as "create this" while a supplied one means "update this".
- New: `event.WEEKDAYS` / `weekdays_to_mask()` / `mask_to_weekdays()` for the
  `days` mask, whose bit 0 is Sunday through bit 6 Saturday and `127` every day,
  plus `validate_time()` for the `HH:MM` form the cloud expects.
- New: `get_events_enabled(device)` and `set_events_enabled(device, enable)` for
  the per-device switch that turns every timer off at once, which the Electra app
  offers next to the individual ones. Its request key is `enable` while its two
  answers call the same flag `enabled` and `enableEvents`.
- Fixed: `get_timer_mode()` and `set_timer_mode()` documented `OPER.TIMER` as the
  server-side timer. It is not: enabling or disabling an event, or the per-device
  events flag, leaves that field untouched (verified against the live cloud),
  while writing it is accepted, holds, and moves no other field. It is a
  unit-side indication with no schedule behind it, and the docstrings now say so.

## 1.2.11

- New: `set_ifeel_mode()` / `get_ifeel_mode()`, `set_sleep_mode()` /
  `get_sleep_mode()` and `set_timer_mode()` / `get_timer_mode()` read and write
  the `IFEEL`, `SLEEP` and `TIMER` flags in the `OPER` map — the three
  user-facing flags the other clients of this API already drive and this
  library never touched. iFeel follows the remote's sensor, sleep ramps the
  temperature while the room is asleep, and timer is the server-side schedule
  the Electra app sets. Each `get_` returns `None` for a unit that does not
  report the field and each `set_` leaves such a unit alone, the same rule
  `get_filter_clean_required()` follows.
- Fix: `set_turbo_mode()` and `set_shabat_mode()` wrote their field into the
  `OPER` map even for a unit that does not report it, and `get_turbo_mode()` /
  `get_shabat_mode()` indexed it — so such a unit got a `KeyError` out of the
  getter and carried a field it never sent in every command that followed. Both
  pairs now use the same helpers as the flags above: an absent field reads as
  `None` and the setters leave it alone. `get_shabat_mode()` feeds a preset in
  the Home Assistant integration, which now reads `None` as "no preset" instead
  of failing the poll.
- Fix: a request the cloud refuses is replayed once with a renewed session ID.
  A SID the cloud had stopped accepting came back as a non-success status, so
  the call failed until some later poll happened to refresh the token; one
  renewal plus one replay heals the call instead. The renewal is skipped when
  the token cannot be validated again — the vendor's lockout protection refuses
  a second `VALIDATE_TOKEN` within five minutes — and the original answer is
  returned rather than replaced by a renewal error.

## 1.2.10

- Fix: `get_measurement_temperature(field)` left an encoded negative reading
  as it came in, because only values above the 100 °C threshold were shifted.
  An encoded -1280 is -5 °C, and it is shifted now. This also fixes the room
  temperature, which is read through the same method.
- Change: `get_filter_clean_required()` returns `None` for a unit that does not
  report `CLEAR_FILT` at all, instead of `False`. A caller that creates an
  entity for the reminder can now tell "not reported" from "no reminder".

## 1.2.9

- Change: the `DIAG_L2` telemetry block is no longer discarded. It is kept as
  `ElectraAirConditioner.measurements`, so a caller can surface the fields this
  library does not read itself — the radio signal strength, the coil
  temperatures, the health flags and the bus counters.
- Change: `get_measurement_temperature(field)` returns a telemetry temperature in
  Celsius, applying the same ×256 normalization the room temperature already went
  through. It returns `None` for a unit that does not report the field, or that
  reports something which is not a number, instead of raising.
- Change: the device record's firmware and hardware versions are parsed into
  `fm_version` and `hw_version`, next to the existing `serial_number`.
- Change: `get_filter_clean_required()` reads the `CLEAR_FILT` filter-cleaning
  reminder from `OPER`. A unit that does not report the field reads as having no
  reminder.
- Fix: a non-numeric `I_RAT`/`I_CALC_AT` value no longer raises `ValueError`
  mid-poll; the room temperature keeps the value it already had.
- Tests: coverage for the retained telemetry, the temperature normalization and
  its missing and non-numeric cases, the parsed versions and the filter reminder.

## 1.2.8

- Fix: a rejected request for a session ID did not count as an attempt, so the
  5-minute delay between `VALIDATE_TOKEN` requests never applied while the account
  was locked out — every retry went straight back to the API, forever. The
  timestamp is now recorded before the request rather than on success, and the
  delay raises an `ElectraApiError` instead of returning without a session ID and
  leaving the caller to send a request with `sid: null`.
- Change: an `Intruder lockout` answer now raises `ElectraIntruderLockoutError`, a
  subclass of `ElectraApiError`, so callers can tell the vendor lockout — which
  only signing in again clears — from a transient failure. The check is what the
  previously unused `Attributes.INTRUDER_LOCKOUT` constant was declared for.
- Fix: a `VALIDATE_TOKEN` response without a `data` object no longer raises
  `TypeError`.
- Tests: coverage for the lockout, both delay paths, the session ID cache and
  `force`.

## 1.2.7

- Fix: `fetch_devices()` raised `TypeError: 'NoneType' object is not iterable` when
  the API answered with `status: 0` and a null device list, so Home Assistant
  reported an unhandled traceback instead of a setup failure it could retry.
  The response is now checked, and a missing device list raises
  `ElectraApiError` — which the integration already turns into
  `ConfigEntryNotReady`. An account that legitimately reports an empty list still
  sets up with no devices, as before.
- Tests: coverage for a null device list, a missing data block, an account with no
  devices, and normal device discovery.

## 1.2.6

- Fix: `turn_on()` was a no-op on units that do not report a `TURN_ON_OFF`
  field. Those units encode the power state in `AC_MODE`, which `turn_off()`
  overwrites with `STBY`, so nothing was left to turn back on and the unit
  stayed off. `turn_on()` now restores the mode the unit was last running in,
  taken from the `O_ODU_MODE` telemetry field — which the cloud keeps reporting
  while the unit is off, and which also reflects modes last set from the Electra
  app or the infrared remote rather than by this library.
- Change: `turn_on()` now returns `bool`, `False` when the previous mode is
  unknown so callers can apply their own fallback instead of sending a silent
  no-op. Callers that ignore the return value are unaffected.
- Change: `O_ODU_MODE` is no longer required; a unit that omits it no longer
  raises `KeyError` during a telemetry update.
- Tests: coverage for both unit families, restoring a mode set outside this
  library, and the unknown-mode fallback.

## 1.2.5

- Fix: tolerate device records that omit `deviceToken`; `fetch_devices()` used to
  raise `KeyError: 'deviceToken'` and setup failed entirely (#20).
- Fix: normalize the ×256 left-shifted `I_RAT` / `I_CALC_AT` telemetry back to
  Celsius — current temperature was reported as 5,632 °C instead of 22 °C. Raw
  values that are already plausible room temperatures are left untouched.
- Fix: malformed `ElectraApiError` messages. Two call sites raised with
  `raise ElectraApiError("... %s", value)`, and "Recieved" is now "Received".
- Fix: catch `builtins.TimeoutError` instead of the deprecated `asyncio` alias.
- Change: per-device telemetry is fetched with `asyncio.TaskGroup`, and
  `ElectraApiError` is surfaced to callers instead of a bare `ExceptionGroup`.
- Change: the session ID (an authorization credential) and full device records
  are no longer written to debug logs.
- Change: requires Python >= 3.11.
- Tests: regression coverage for the deviceToken tolerance and both temperature
  paths; CI added (lint, mypy, tests on 3.11-3.13).

## 1.2.4

- Previous release, July 2024.
