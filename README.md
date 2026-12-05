# RailGuard — consist-protection service

A local Python service for passenger-crew ("客运值乘") staff when a tourist
train splits/joins cars mid-journey, or when equipment fails. It re-plans seat
protection for the still-unrun part of the trip, preserves facts already
confirmed at the platform, issues standby vouchers ("候补凭证") for passengers
it cannot protect, and survives restarts.

Pure standard library (no third-party packages). Python 3.8+.

## Run

```bash
# HTTP JSON service (state goes in --root)
python3 -m railguard.cli serve --root ./state --host 127.0.0.1 --port 8765

# or drive it locally
python3 -m railguard.cli create --root ./state --doc data/train_a.json
python3 -m railguard.cli event  --root ./state --doc-id train-A \
        --events '[{"kind":"station_confirm","pid":"p1","stop":1,"seat":[1,1]}]'
python3 -m railguard.cli plan   --root ./state --doc-id train-A
```

Tests (stdlib `unittest`): `python3 -m unittest tests.test_service -v`

## Data model

* **Stops** are ordered by consecutive integer `seq`. Each stop's
  `seat_graph` describes the seats physically present on the leg *departing*
  from that stop.
* **Leg k** runs from stop k to stop k+1. A ticket `(origin, dest)` is aboard
  on legs `origin .. dest-1` only. A group member not riding a leg therefore
  reserves nothing there — the "different segments never share a seat" rule
  falls out of the model.
* **Seat** = `[car, number]`. Companion adjacency = same car, consecutive
  numbers.
* **Wheelchair**: `seat_graph.wheelchair` maps `"<car>:<number>"` (per car) or
  `"<number>"` (all cars) to `true`. A wheelchair passenger must hold an
  adapted seat on every leg.

Document fields: `doc_id`, `stops`, `passengers`
(`pid, origin, dest, group, wheelchair`), `seat_accepts` (stop list where a
re-seat was pre-accepted), `groups` (`adjacent` default true; a group with a
wheelchair member always requires adjacency), `current_stop`, `connection`.

## Priorities (lexicographic, higher wins)

1. **Boarded passengers' remaining complete journeys** — confirmed aboard at
   the platform.
2. **Confirmed continuation promises** — hunting/connection commitments.
3. **All other ticketed passengers' complete journeys.**
4. **Fewest seat changes** (including changes away from the previously issued
   plan).
5. **Most legs seated** (partial protection) as a last tie-break.

The solver is a deterministic branch-and-bound over groups ("units"); equal
optima are all acceptable. Report data names the exact unprotected legs,
the **earliest unguaranteed stop**, and **vouchers** whose legs exactly match
the unfulfilled blocks.

## Hard constraints

* capacity and seat existence per leg (a repair or uncoupled car removes the
  seat from that leg's graph);
* wheelchair passengers on adapted seats, companions adjacent;
* group riders on any shared leg sit in one car with consecutive numbers;
* a passenger may only change seat at its first unexecuted leg or an
  **explicitly accepted** stop (a repair that destroys the held seat is an
  exception: the crew must hand over there);
* a boarded / connection-committed seat is **pinned** and cannot be taken by
  another passenger's reshuffle (it is *reserved*, independent of search
  order). Pins release at the next accepted change point.

## Fact model and events

Events are append-only. Each submission re-derives facts and re-plans the
unexecuted part; the snapshot is written atomically.

| event | effect |
| --- | --- |
| `arrive` | train reached a stop; earlier legs become immutable history |
| `station_confirm` | passenger physically aboard from this stop (`seat` optional) |
| `absence` | passenger not aboard; legs in the gap lose protection |
| `seat_accept` / `seat_reject` | explicit re-seat acceptance (a later reject removes the point) |
| `repair` | seat withdrawn from this stop onward |
| `consist_change` | cars coupled/uncoupled from this stop onward |
| `rebook` | replacement ticket endpoints for unexecuted legs |
| `terminate` | route ends here; legs beyond get continuation vouchers |
| `connection_confirm` | voucher holder committed to a connecting train (tier 1 + pin) |
| `connection_consume` | voucher actually used: those legs are removed from protection here |
| `release` | staff override dropping a voucher |

* **Actual history**: seats on legs already run are stored as `history` with
  their source (`previous_plan`, `crew_observed`) and never re-planned.
  Confirmed seats before the current stop are frozen.
* **Idempotency**: repeat `event_id` is ignored. **Optimistic concurrency**:
  `base_version` is checked against the document version; stale submissions
  are refused with `STALE_PLAN`.
* **Simultaneous submissions** (different staff devices) are all kept. Where
  two reports race on one `(pid, stop)`, the newest wins for presence /
  acceptance, both stay in the log, and the plan reports the conflict code
  (`ACCEPT_REJECT_RACE`, `CONFIRM_ABSENCE_RACE`, duplicates).
* **No double protection**: legs covered by a *used* voucher are excluded from
  this train's protection, so the original segment is never guaranteed twice.

## HTTP API

| method | path | meaning |
| --- | --- | --- |
| GET | `/health` | liveness |
| GET | `/trains` | list train ids |
| POST | `/trains` | create from a document |
| GET | `/trains/<id>` | snapshot (`doc_version`, `plan_version`, plan) |
| GET | `/trains/<id>/doc` | validated document |
| GET | `/trains/<id>/plan` | issued plan (seatmap, boards, per_stop, history, vouchers, handovers, protection, unprotected, facts) |
| GET | `/trains/<id>/plan/history` | actually-ridden seats |
| GET | `/trains/<id>/events` | append-only event log |
| POST | `/trains/<id>/events` | `{"events":[...], "atomic":bool}` or bare event/list |
| POST | `/trains/<id>/replan` | recompute the unexecuted part |

Errors are `{"ok": false, "error": {"code", "message", "detail"}}`.

Plan fields of note:

* `seatmap` — `pid -> {leg: [car, number]}` for still-unrun legs only.
* `boards` — per stop, who boards with which seat (platform checklist).
* `history` — seats actually ridden.
* `handovers` — boarded/committed passengers who must be handed a new seat at
  a named stop, with old/new seat, reason (`seat_withdrawn`/`re-seat`) and
  whether an acceptance exists.
* `vouchers` — standby credentials per unfulfilled contiguous block; a `used`
  one stays in the ledger with `status: "used"`.
* `protection` — per passenger tier, protectable/seated/unprotected legs.
* `unprotected` — unfulfilled passengers with the earliest unguaranteed stop.

## Restart recovery

`JsonStore` keeps `<root>/<doc>/state.json` (checksummed, written via temp
file + `os.replace`, guarded by an `flock`) and an `events.jsonl` audit log.
A restart reloads the snapshot; because the planner is deterministic and the
event log is appended before the snapshot, re-deriving reaches the same plan.
`RailService(root)` reconstructs everything.
