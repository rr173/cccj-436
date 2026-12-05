# RailGuard — consist-protection service

A local Python service for passenger-crew ("客运值乘") staff when a tourist
train splits/joins cars mid-journey, or when equipment fails. It re-plans seat
protection for the still-unrun part of the trip, preserves facts already
confirmed at the platform, issues standby vouchers ("候补凭证") for passengers
it cannot protect, and survives restarts.

Pure standard library (no third-party packages). Python 3.8+.

Since 1.1 it also handles **post-journey refunds and reconciliation**
(行程结束后的退款办理与对账): clerks register paid orders, record versioned
fulfillment conclusions (original train ridden / connection fulfilled /
not fulfilled / pending), and the service allocates refund balances across
the original payment flows with hard occupancy guards. Out-pay is simulated
by an **independent, separately restartable local refund terminal**
(`railguard.refund_terminal`). No real payment channel is involved.

## Refund quick start (two local processes)

```bash
# terminal 1: the independent simulated payout side (own state dir)
python3 -m railguard.refund_terminal serve --root ./terminal-state \
        --host 127.0.0.1 --port 8766

# terminal 2: RailGuard HTTP service, pointed at the refund terminal
python3 -m railguard.cli serve --root ./state --host 127.0.0.1 --port 8765 \
        --refund-terminal-url http://127.0.0.1:8766
# (the URL also defaults to $RAILGUARD_REFUND_TERMINAL_URL or
#  http://127.0.0.1:8766)
```

The one-command reproducible walkthrough (starts both processes itself on
ephemeral ports, restarts them, and asserts every rule below):

```bash
python3 scripts/refund_demo.py                 # fresh temp workdir
python3 scripts/refund_demo.py --workdir ./demo-run --keep
```

The script covers **both terminal outcomes after a lost result reply with a
late supplementary ride report** — payout-then-correction (money already
out, flagged for finance review, no clawback) and cancel-then-correction
(quota released and reused) — plus cancel-before-instruction, restarts of
both services, order-local idempotency and a concurrency burst. It prints
`通过 N / N 项检查` and writes `summary.json` into the workdir; exit code is
0 only when every check passes.

Refund tests: `python3 -m unittest tests.test_refunds -v`
(all tests: `python3 -m unittest discover -s tests -p "test_*.py"`).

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

## Post-journey refunds and reconciliation

The refund ledger lives in the same state root as the train service
(`<root>/__refund_ledger__/state.json`, checksummed atomic snapshot plus an
audit `events.jsonl`) and is fully restart-safe. It never moves money
itself: it issues fixed **payment instructions** to the independent refund
terminal and converges their results by querying it by instruction number.

### Money and registration rules

* All amounts are integer **fen**. A segment's 实收 `amount` is `>= 0`; a
  payment flow's `amount` is `> 0`.
* An order contains `segments[]` — each `{pid, train_id, origin, dest,
  amount}` (origin/dest are stop `seq`s; when `train_id` matches a RailGuard
  train the stops/names are validated and enriched) — and `payments[]` in
  original payment order, each `{payment_id?, amount, method?, memo?}`.
* `sum(segment amounts) == sum(payment amounts)` else `AMOUNT_MISMATCH`.
* `(pid, train_id, origin, dest)` is unique inside an order
  (`DUPLICATE_SEGMENT`); the same passenger interval on a different train is
  a different segment.
* `order_id` is supplied or auto-generated; re-registering the same id is
  `ORDER_EXISTS`.

### Versioned fulfillment conclusions

Each segment starts at `pending` (待核, version 0). A conclusion POST
records one of:

| status | meaning | refundable? |
| --- | --- | --- |
| `pending` | 待核 / not yet verified | no |
| `original_ridden` | 原车已乘 | no (fulfilled) |
| `connection_fulfilled` | 接续已履行 — the connection completed the interval | no (fulfilled) |
| `not_fulfilled` | 未履行, verified | **yes (the only state)** |

Every conclusion is appended to `conclusion_history` with its version,
status, `basis` (required 依据), optional `evidence[]`, staff and timestamp.
A correction must send `base_version` equal to the current
`conclusion_version`; a stale write is refused with
`CONCLUSION_VERSION_STALE` (HTTP 409) and adds no record. A segment finished
by a connection counts as fulfilled even if the original train did not run
it.

`GET /refunds/orders/<id>/segments/<sid>/evidence` returns **advisory**
cross-check material from the existing plan: actual `history` seats on the
interval, current `seatmap` seats, matching vouchers (including `used`),
relevant events and derived facts. A seat assignment, a connection promise
or "no seat allocated" can never by itself establish fulfillment — the
clerk's versioned conclusion with basis is the only decision.

### Refund requests, allocation and occupancy

`POST /refunds/orders/<id>/requests` with
`{"ref_no": "<order-local number>", "segments": ["S1", "S2", ...]}`
processes the selected segments **in request order**. For each segment the
refundable balance is

```
balance = segment.amount - sum(instructions accounting=refunded)
                        - sum(instructions accounting=occupied)
```

The balance is then split across payment flows walked in **original payment
order**, filling each flow's available amount
(`flow.amount - occupied - refunded`); one refund can span several flows and
each allocation becomes one immutable instruction
`{instruction_id, segment_id, payment_id, amount}` — the amount, original
flow and segment are fixed at acceptance. Creating instructions occupies
**both** the segment and the flow quota until the result is finally known.
The allocate-and-record critical section is locked in-process and persisted
atomically, so concurrent applications cannot over-refund (losers get
`NO_REFUNDABLE_BALANCE`).

**Order-local idempotency:** `ref_no` is unique per order. Re-posting the
same `ref_no` with the same ordered segment content returns the original
request and its live progress (`"replayed": true`, same instruction ids);
the same number with different content is refused `REF_NO_CONFLICT` (409)
with both content lists in `detail`.

### The independent refund terminal

`railguard/refund_terminal.py` is a separate stdlib HTTP service with its own
persistent state (`--root`), restartable independently of RailGuard:

| method | path | operation |
| --- | --- | --- |
| GET | `/health` | liveness |
| POST | `/instructions` | 受理/register `{instruction_id, amount, memo?}` (idempotent; amount mismatch -> 409) |
| POST | `/instructions/<id>/pay` | 模拟出款 |
| POST | `/instructions/<id>/cancel` | 撤销 (creates a tombstone if the instruction is unknown) |
| GET | `/instructions/<id>` | 按指令号查实结果 |
| GET | `/instructions` | all instructions |

An instruction has exactly one terminal state, `paid` or `cancelled`;
whichever of pay/cancel completes first wins and the second terminal
operation is `409 TERMINAL_FINAL` (with `detail.current_state`). A cancel may
arrive before the original instruction: the terminal stores a cancel
tombstone (`cancel_pending`); the late `POST /instructions` is registered
already `cancelled` (`cancel_before_arrival: true`) and any later pay is
refused. Pay/cancel retries on an already-terminal record are idempotent
replays. Terminal state is written atomically and survives restarting the
terminal process.

### Reconciliation, corrections and lost replies

RailGuard never assumes a reply arrived. `POST /refunds/orders/<id>/reconcile`
(and the automatic sync inside a conclusion correction) for every open
instruction: (1) retries the idempotent accept if dispatch never succeeded;
(2) delivers a pending cancel; (3) queries the terminal by instruction number
and applies the result idempotently:

* terminal `paid`      -> local accounting `refunded` (占额转为已退);
* terminal `cancelled` / cancel tombstone -> `released` (占额释放, quota
  becomes available again);
* terminal `accepted`  -> stays `occupied` (在途).

Reconciliation after a RailGuard restart works because the ledger and all
instruction ids are persisted; repeated reconcile never double-books and
never rewrites `paid` as `cancelled`.

When a correction makes a segment lose refund eligibility (to
`original_ridden` / `connection_fulfilled`), the service stops further
issuance for that segment and requests cancellation of every related
instruction whose result is still unknown:

* cancel confirmed -> occupancy released only then; if the segment is later
  corrected back to `not_fulfilled` (a new version based on the current one),
  the released quota can be used by a new request (old instructions remain as
  `released` history);
* payout already completed before the correction -> the occupancy converts to
  `refunded` and the segment's `review_amount` flags the amount that is
  currently no longer refundable for **finance review**; the system does not
  auto-claw it back and creates no new instructions.

### Refund HTTP API

| method | path | meaning |
| --- | --- | --- |
| GET | `/refunds/orders` | list orders with totals |
| POST | `/refunds/orders` | register a paid order |
| GET | `/refunds/orders/<order_id>` | full ledger: segments (latest conclusion, `refunded`/`inflight`/`released`/`review_amount`/`eligible_balance`), payment flows, requests with progress, instructions and the `correspondence` rows linking 站间 ↔ 原流水 ↔ 退款指令 ↔ 终态 |
| GET | `/refunds/orders/<order_id>/requests/<ref_no>` | one request + progress |
| POST | `/refunds/orders/<order_id>/conclusions` | record/correct a conclusion (`segment` id or natural key, `status`, `basis`, `base_version`) |
| POST | `/refunds/orders/<order_id>/requests` | submit a refund; same `ref_no`+content replays |
| POST | `/refunds/orders/<order_id>/reconcile` | query terminal and converge all open instructions |
| GET | `/refunds/orders/<order_id>/segments/<seg_id>/evidence` | advisory plan/voucher cross-check |

Refund errors reuse the `{"ok": false, "error": {"code", ...}}` envelope;
conflicts (`ORDER_EXISTS`, `REF_NO_CONFLICT`, `CONCLUSION_VERSION_STALE`,
`SEGMENT_NOT_REFUNDABLE`, `NO_REFUNDABLE_BALANCE`, `DUPLICATE_SEGMENT`)
return HTTP 409, missing orders/segments/requests 404, validation problems
400. A terminal outage is recorded per instruction in the reconcile `report`
(`errors[]`) and leaves occupancy intact for the next reconcile.

### Manual curl example

Start the two processes as in [Refund quick start](#refund-quick-start-two-local-processes),
and create the shipped sample train first (`python3 -m railguard.cli create
--root ./state --doc data/train_a.json`, or `POST /trains` with
`data/train_a.json`).  `examples/refund_order_train_a.json` matches that
train (segments p7 `3->4` = 1200 fen and p8 `1->3` = 2400 fen; flows P1
2000 + P2 1600):

```bash
# register (the shipped example payload)
curl -s -X POST localhost:8765/refunds/orders -H 'Content-Type: application/json' \
     -d @examples/refund_order_train_a.json
# conclude S1 (p7 Hillcrest->Oakfield) not fulfilled; current version is 0
curl -s -X POST localhost:8765/refunds/orders/ORD-EXAMPLE-1/conclusions \
     -H 'Content-Type: application/json' -d '{
  "segment":"S1","status":"not_fulfilled","basis":"clerk verified after journey","base_version":0}'
# refund S1 with an order-local number -> allocates P1 1200 (one instruction)
curl -s -X POST localhost:8765/refunds/orders/ORD-EXAMPLE-1/requests \
     -H 'Content-Type: application/json' -d '{
  "ref_no":"R1","segments":["S1"]}'
# simulate payout / cancel at the independent terminal (use the instruction id
# returned above or from GET /refunds/orders/ORD-EXAMPLE-1)
curl -s -X POST localhost:8766/instructions/INS-.../pay    -H 'Content-Type: application/json' -d '{}'
curl -s -X POST localhost:8766/instructions/INS-.../cancel -H 'Content-Type: application/json' -d '{"reason":"..."}'
# converge RailGuard (also enough after a restart / lost reply)
curl -s -X POST localhost:8765/refunds/orders/ORD-EXAMPLE-1/reconcile \
     -H 'Content-Type: application/json' -d '{}'
# inspect every correspondence (segments, flows, instructions, terminal state)
curl -s localhost:8765/refunds/orders/ORD-EXAMPLE-1 | python3 -m json.tool
```

The fully scripted, asserted version of this walkthrough — including the two
lost-reply terminal outcomes, restarts and the concurrency burst — is
`python3 scripts/refund_demo.py`.

## Tourist-train luggage seal handover (封签周转箱行李交接)

Since 1.2 RailGuard also tracks checked luggage moving in **sealed reusable
boxes** on tourist trains, including mid-route partial unloading, open-box
piece counts, shortages (缺件) and recovery.  It uses the same persistence
style as the refund ledger: one in-process lock serialises every mutation and
the whole luggage ledger is stored under the reserved id
`__luggage_ledger__` (atomic checksummed `state.json` + audit `events.jsonl`),
so every custody decision survives a restart.  Pure standard library.

### Custody model (the single hard invariant)

Every item always has **exactly one effective custody**:

| custody | meaning | manageable at a station? |
| --- | --- | --- |
| `registered` | loose stock confirmed piece-by-piece at the origin | yes (pack/deliver) |
| `loose` | piece-confirmed loose stock after a scan or recovery | yes (pack/deliver) |
| `sealed` | inside a sealed, not-yet-counted box | no |
| `in_transit` | its box is on an active dispatch | no |
| `pending_count` | box open, this manifest item not yet scanned | no |
| `missing` | count closed without it, open missing record | no |
| `delivered` | picked up by the passenger (terminal) | — |

Pending-count and missing items must be individually confirmed (scanned or
recovered) before they can be packed into a new box or handed to a passenger.
Whole-box receipt only proves the **box** arrived; it never establishes that a
particular item was inside.

### Seals, boxes and the count

* Each sealing gets an **independent seal id** (`SEAL-0001`, …); a box number
  may be reused only **after the count is closed** (`BOX_IN_USE` otherwise),
  so the seal id, not the box number, identifies a sealing and its manifest.
* Opening a seal puts every manifest item into `pending_count`.  Staff scan
  physically seen tags in batches: each manifest tag scanned immediately
  becomes loose stock at the opening station (it can be delivered or packed
  onward straight away), while the rest stay pending.
* A tag not on the manifest is recorded as an **anomaly**; the station does
  not gain custody of it and no item is created from the scan.
* Closing the count settles it against the original manifest: scanned tags
  are the found set, un-scanned manifest tags become **missing records**.  An
  item already re-packed and dispatched while the original box was still open
  still counts as *found* for the original sealing.
* Each missing record freezes, at declaration time, the **last station where
  the item was confirmed piece-by-piece** and every later handover
  (dispatches, whole-box receipts flagged `box_level_only`, the opening and
  the declaration).  Recovery appends to the live history but never rewrites
  that frozen conclusion.

### Dispatch, receipt and when a box must be opened

* A train service is registered with ordered stops; stations are identified
  by stop **name**.  A dispatch names a registered train, the seal and
  boarding/alighting stations.  Boarding must equal the box's current station
  (`BOARDING_MISMATCH`) and alighting must be strictly later on that train
  (`BAD_STOP_ORDER`); only the named destination may sign (`NOT_DESTINATION`).
* Receipt records two booleans: `seal_intact` and `seal_matches`.  An intact,
  matching box may keep its original seal and be re-carried.  It must still be
  opened first when it holds items claimable at the current station
  (`DUE_ITEMS_MUST_OPEN`).
* A damaged or non-matching seal may be taken over, but the box is flagged
  `must_open_before_forward`; any onward dispatch is refused
  (`SEAL_DAMAGED_MUST_OPEN`) until it has been opened and counted.
* Missing items are recovered separately against their open missing record
  (`POST /luggage/missing/recover`): the piece returns to loose stock at the
  station where it was found and the original missing trail is retained.
* Delivery is allowed once, from loose stock at the claim station, and only
  with the matching pickup credential (`CREDENTIAL_MISMATCH` is HTTP 403);
  a second delivery is `ALREADY_DELIVERED`.

### Idempotency and concurrency

Every mutating request carries a client-generated **`op_id`**.  The same id
with the same content returns the original result with `"replayed": true`;
the same id with different content is refused with `OP_ID_CONFLICT` (409).
All mutations run under one lock with an atomic snapshot write, so concurrent
scans, closes, re-packing and deliveries can never create two live custodies
for one item (losing calls get a clean domain error such as
`NOT_IN_LOOSE_STOCK`).

### Luggage HTTP API

All responses use the standard envelope; mutating calls are POST and require
`op_id` in the body.

| method | path | operation |
| --- | --- | --- |
| POST | `/luggage/trains` | register a train service with ordered named stops |
| GET | `/luggage/trains` | list train services |
| POST | `/luggage/items` | register a tag (origin, claim station, credential) |
| GET | `/luggage/items` | list items (optional `?station=`, `?custody=`) |
| GET | `/luggage/items/<tag>` | latest state + full append-only history |
| GET | `/luggage/items/<tag>/history` | just the item history |
| GET | `/luggage/stock/<station>` | piece-confirmed loose stock at a station |
| POST | `/luggage/items/<tag>/deliver` | credential-checked one-time delivery |
| POST | `/luggage/seals` | seal a box from a manifest of loose tags |
| GET | `/luggage/seals` / `/luggage/seals/<id>` | list / inspect a sealing (manifest, scans, anomalies, receipt, dispatches) |
| POST | `/luggage/seals/<id>/open` | open for a piece count |
| POST | `/luggage/seals/<id>/scan` | batch-scan seen tags (manifest entries + anomalies) |
| POST | `/luggage/seals/<id>/close` | close the count; un-scanned tags become missing |
| POST | `/luggage/dispatches` | dispatch a seal on a train between two stops |
| GET | `/luggage/dispatches` / `/luggage/dispatches/<id>` | list / inspect dispatches |
| POST | `/luggage/dispatches/<id>/receive` | destination receipt (intact/matching flags) |
| GET | `/luggage/missing` | list missing records (optional `?status=`, `?tag=`) |
| GET | `/luggage/missing/<id>` | one missing record with its frozen trace |
| POST | `/luggage/missing/recover` | recover a found piece against an open missing record |

Common error codes: `MISSING_OP_ID`, `OP_ID_CONFLICT`, `TAG_EXISTS`,
`TRAIN_NOT_FOUND`, `STOP_NOT_FOUND`, `BAD_STOP_ORDER`, `BOARDING_MISMATCH`,
`NOT_DESTINATION`, `BOX_IN_USE`, `NOT_IN_LOOSE_STOCK`, `SEAL_IN_TRANSIT`,
`SEAL_NOT_SEALED`, `SEAL_NOT_OPEN`, `DUE_ITEMS_MUST_OPEN`,
`SEAL_DAMAGED_MUST_OPEN`, `CREDENTIAL_MISMATCH` (403), `ALREADY_DELIVERED`,
`MISSING_ALREADY_RESOLVED`.  Conflicts return 409, unknown resources 404,
validation problems 400.

### curl walkthrough (the mid-route open / continue / shortage story)

Start the service as usual:

```bash
python3 -m railguard.cli serve --root ./state --host 127.0.0.1 --port 8765
```

```bash
# train with named, ordered stops
curl -s -X POST localhost:8765/luggage/trains \
     -H 'Content-Type: application/json' \
     -d @examples/luggage_train_t901.json
# three pieces registered at Kunming (L02 is claimable at Dali)
for t in 'L01 Lijiang PW-L01' 'L02 Dali PW-L02' 'L03 Lijiang PW-L03'; do
  set -- $t
  curl -s -X POST localhost:8765/luggage/items \
       -H 'Content-Type: application/json' \
       -d "{\"op_id\":\"reg-$1\",\"tag\":\"$1\",\"origin_station\":\"Kunming\",
            \"claim_station\":\"$2\",\"credential\":\"$3\"}"
done
# seal all three into BOX-A (independent seal id SEAL-xxxx)
curl -s -X POST localhost:8765/luggage/seals -H 'Content-Type: application/json' -d '{
  "op_id":"seal-1","box_no":"BOX-A","station":"Kunming",
  "seal_no":"SEAL-KM-77","tags":["L01","L02","L03"]}'
# ... use the returned seal id below
SID=SEAL-0001
# carry Kunming -> Dali and sign for an intact, matching box
curl -s -X POST localhost:8765/luggage/dispatches -H 'Content-Type: application/json' -d "{
  \"op_id\":\"dsp-1\",\"train_id\":\"T901\",\"seal_id\":\"$SID\",
  \"boarding_station\":\"Kunming\",\"alighting_station\":\"Dali\"}"
curl -s -X POST localhost:8765/luggage/dispatches/DSP-0001/receive \
     -H 'Content-Type: application/json' -d '{
  "op_id":"rcv-1","station":"Dali","seal_intact":true,"seal_matches":true}'
# L02 is due at Dali, so the box must be opened; scan in batches
curl -s -X POST localhost:8765/luggage/seals/$SID/open \
     -H 'Content-Type: application/json' -d '{"op_id":"open-1","station":"Dali"}'
curl -s -X POST localhost:8765/luggage/seals/$SID/scan \
     -H 'Content-Type: application/json' -d '{"op_id":"scan-1","station":"Dali","tags":["L02"]}'
curl -s -X POST localhost:8765/luggage/seals/$SID/scan \
     -H 'Content-Type: application/json' -d '{"op_id":"scan-2","station":"Dali","tags":["L01","GHOST"]}'
# L01 continues in a new box while the original is still being counted
curl -s -X POST localhost:8765/luggage/seals -H 'Content-Type: application/json' -d '{
  "op_id":"seal-2","box_no":"BOX-B","station":"Dali","tags":["L01"]}'
# close the original count: L03 is missing, L01/L02 are found
curl -s -X POST localhost:8765/luggage/seals/$SID/close \
     -H 'Content-Type: application/json' -d '{"op_id":"close-1","station":"Dali"}'
# inspect the shortage: last piece confirmation + later handovers
curl -s localhost:8765/luggage/missing/MISS-0001 | python3 -m json.tool
# recover L03 later, against its open missing record
curl -s -X POST localhost:8765/luggage/missing/recover \
     -H 'Content-Type: application/json' -d '{
  "op_id":"rec-1","missing_id":"MISS-0001","tag":"L03","station":"Lijiang"}'
```

The fully scripted, asserted version (it also covers damaged seals, box
reuse, idempotency conflict, a service restart and a concurrency burst, and
prints `通过 N / N 项检查` with a non-zero exit on any failure) is:

```bash
python3 scripts/luggage_demo.py
python3 scripts/luggage_demo.py --workdir ./luggage-demo --keep
```

Luggage tests: `python3 -m unittest discover -s tests -p "test_luggage.py" -v`.

## Restart recovery

`JsonStore` keeps `<root>/<doc>/state.json` (checksummed, written via temp
file + `os.replace`, guarded by an `flock`) and an `events.jsonl` audit log.
A restart reloads the snapshot; because the planner is deterministic and the
event log is appended before the snapshot, re-deriving reaches the same plan.
`RailService(root)` reconstructs everything.

The refund ledger uses the same store under the reserved id
`__refund_ledger__` (its own checksummed `state.json` + audit `events.jsonl`),
so a RailGuard restart reloads every order, conclusion version, request and
fixed instruction; calling `POST /refunds/orders/<id>/reconcile` afterwards
queries the terminal by instruction number and settles any result that was
processed but whose reply was lost. The refund terminal keeps
`<terminal-root>/terminal-state.json` with the same atomic/checksummed
writer and can be restarted independently without losing `paid`/`cancelled`
truth or cancel tombstones. `scripts/refund_demo.py` exercises both restarts
and both terminal outcomes end to end.

The luggage feature uses the same mechanism under the reserved id
`__luggage_ledger__`.  After a restart a fresh `LuggageService(root)` reloads
every item (with its full custody history), sealing and its count result,
dispatch receipt, and missing record including the trace frozen at
declaration; the operation-id ledger is reloaded too, so a retried request is
still recognised as a replay or an `OP_ID_CONFLICT`.
`scripts/luggage_demo.py` restarts the HTTP process and re-queries all of the
above.
