# Verification Log

## 2026-12-11: 2026 calendar missing a race (round-number shift)

### Method

All checks were read-only. Jolpica's calendar, results, qualifying, sprint results and
driver standings for 2026 were downloaded and compared with `f1_engine.db`. Each of our
race rows was matched to Jolpica by **name and date**, and its stored positions were then
compared driver by driver against every Jolpica round.

### Confirmed: the shift

Jolpica has 23 rounds and we have 22. The missing race is R16, "Bahrain Grand Prix in
Malaysia" (Sepang International Circuit, 2026-10-04).

| Our row | Our race (name/date) | Results actually stored | Stored top 3 | Correct top 3 |
|---|---|---|---|---|
| R16 | Singapore, 10-11 | Jolpica R16 (Sepang) | VER ANT HAM | VER LEC ANT |
| R17 | United States, 10-25 | Jolpica R17 (Singapore) | VER LEC ANT | ANT LEC VER |
| R18 | Mexico City, 11-01 | Jolpica R18 (United States) | ANT LEC VER | VER HAM ANT |
| R19 | Brazil, 11-08 | Jolpica R19 (Mexico City) | VER HAM ANT | NOR VER HAD |
| R20 | Las Vegas, 11-22 | Jolpica R20 (Brazil) | NOR VER HAD | VER NOR PIA |
| R21 | Qatar, 11-29 | Jolpica R21 (Las Vegas) | VER NOR PIA | ANT RUS PIA |
| R22 | Abu Dhabi, 12-06 | Jolpica R22 (Qatar) | ANT RUS PIA | VER PIA ANT |

All seven rows hold the previous race's data. The real Abu Dhabi results are not stored.

Sprint results are also affected. Sprint detection in `_fetch_2026_round` is keyed by
round number against the 22-round fallback calendar, so the Singapore sprint was never
fetched (Jolpica has 22 sprint rows for it, we have none).

### Rounds 1-15: not entirely clean

All 15 were compared (not just spot-checked).

- Rounds 1-5, 7-11 and 15 match Jolpica.
- **R6 Monaco is stale.** A post-race amendment was never picked up, because the sync only
  rechecks the last 3 rounds. Stored vs current: GAS 3 vs 7, HAD 4 vs 3, PIA 5 vs 4,
  LAW 6 vs 5, LIN 7 vs 6.
- **R12, R13, R14 hold a phantom row for HAD.** HAD is not in Jolpica's results, but a
  leftover `generated` placeholder row (and its fantasy points: 45, -10, 2) remains.
- The same placeholder problem exists for OCO in our R19-R22 (inside the re-sync range).

### Drivers missing from the `drivers` table

`store_2026_round` skips unknown driver codes without logging anything.

- HIR (Hirakawa, Haas): Jolpica R19, P10, 1 championship point.
- CAM (Camara, Haas): Jolpica R20-R23, 0 points.

### What depends on race results

| Data | Computed by | Stored? |
|---|---|---|
| `fantasy_points` | `seed.store_2026_round` using `core/scoring.py` | yes, per driver and race |
| `fantasy_points.xp_score` | `seed.compute_xp_scores`: last 3 rows per driver, written on the latest only | yes |
| `driver_circuit_profiles` | `seed.seed_circuit_profiles`: full rebuild, average points per driver and circuit type, all seasons | yes |
| Standings progression/value, driver xP and form, transfers, team, points | route handlers, at request time | no |
| Title odds | `routes/simulator.py`: last 5 rows by round; championship points come live from Jolpica | 1 hour in memory |
| `sync_logs` | sync scripts | independent of results |

### Hazards for the fix

1. `compute_xp_scores` and several routes use `race_id` as chronological order. A newly
   inserted race gets the highest id and would be treated as the latest race.
2. `seed.py` matches races by round number and deletes rounds missing from its 22-round
   fallback calendar. Re-running it would undo the fix.
3. A failed Jolpica fetch makes the sync store `generated` (invented) results.

### Championship points before the fix

Computed from `race_pos` and `sprint_pos` with the F1 points tables: 16 of 25 drivers
differ from Jolpica's `driverStandings`.

### Found during the fix (not visible in the first pass)

- **R14 had a duplicate row:** ANT's result was stored twice (ids 921 and 943, identical),
  adding 25 points and a win. The first comparison keyed rows by driver and hid it.
- **R4 Miami:** Jolpica has since cleared HAD's qualifying times, so the Q2/Q3 flags
  change. No points change.

### Phase 2: data repair (applied to `f1_engine.db`)

Backup taken first: `f1_engine.db.bak-20261211-125034`. Rehearsed on a copy.

1. `calendar_reconcile` created R16 (Sepang, circuit type `balanced`, new row id 47) and
   renumbered the old R16-R22 to R17-R23.
2. Deleted 154 `race_results` and 154 `fantasy_points` rows for 2026 R16-R23.
3. Deleted the duplicate ANT row (id 943).
4. `sync_results.py --recheck-all`: synced R16-R23, amended R4, R6 and R12-R14 (the last
   three drop HAD's placeholders), added HIR and CAM at price 0, rebuilt xP and profiles.

R6, R12-R14 and the two stand-ins were approved by the owner before the change.

| Count | Before | After |
|---|---|---|
| `races`, all seasons (2026 only) | 46 (22) | 47 (23) |
| `race_results`, all seasons (2026 only) | 968 (488) | 986 (506) |
| `fantasy_points` | 967 | 986 |
| `driver_circuit_profiles` | 72 | 75 |
| `drivers` | 24 | 26 |
| 2026 `generated` rows | 7 | 0 |
| 2026 rows with a sprint position | 103 | 116 |

2025 data is unchanged (same fingerprint of races, results and points before and after).
Circuit profiles were rebuilt from all seasons, as that code path always does.

### Phase 3: prevention

- The sync reconciles the calendar by date + name before storing anything, and creates
  missing races. A name/date disagreement fails the run without writing.
- The drift check compares name and date for every round.
- Sprint weekends come from the race row, not a round-number lookup.
- The sync no longer stores generated results; partial data is an error; 429s are retried.
- xP, form and value order by race date instead of row id.
- `seed.py` has the 23-round calendar, matches races by name, and cannot replace real
  results with placeholders. Re-seeding a copy of the repaired database changed nothing.
- Constructor xP in the optimizer no longer includes price-0 drivers.

### Verification

| Check | Result |
|---|---|
| `sync_results.py` by hand | exit 0 |
| `check_sync_drift.py --fix` by hand | exit 0 |
| (round, name, date) vs Jolpica | identical, 23 of 23 |
| Winners R16-R23 | all match |
| Drivers and quali/race/sprint positions, all 23 rounds | no differences |
| Championship points and wins, 25 drivers | all match `driverStandings` |
| Backend tests | 215 passed (195 before) |
| `seed.py` into an empty database | exit 0; 23 races for 2026, real results for R1-R7 |
| `systemctl status` for the two sync units (manual start, 13:45 IST) | both `status=0/SUCCESS` |
| App restarted (13:45 IST), live xP history order | rounds 19-23, correct |

### Open items

- Amendments older than the last 3 rounds are only caught by `--recheck-all`.
- Nothing prevents duplicate rows: `race_results` has no unique constraint on
  (race, driver). Adding one is a schema change and was not made. Likely cause of the
  duplicate (not proven): `sync_logs` 80 and 81 are two runs 0.3 s apart on 2026-09-14,
  the day after R14, each reporting one round synced. Both timers' services can start
  together, and nothing locks against concurrent runs.
- Title odds weight recent rounds by stored `xp_score`, falling back to raw points. The
  re-synced R16-R22 now use raw points, because xP is only written on the latest round.

## 2026-12-11: follow-ups (overlapping jobs, unique index, error messages)

### Why the two jobs ran at the same moment

Each timer had `Requires=<its service>`, so starting the timer started the job. At boot
both timers start, and both jobs with them. Confirmed with throwaway user units: with
`Requires=` the service ran as soon as the timer started, without it it did not.
The calendar schedules were never close (sync Tuesday 00:30 UTC, drift check daily
12:00 UTC), so they are unchanged.

Fix: remove `Requires=`, run both services under one `flock`, and order the drift check
after the sync.

### Unique index

`race_results` has no session-type column (one row holds quali, sprint and race), so the
index is on (`race_id`, `driver_id`). Checked for duplicates (0), backed up to
`f1_engine.db.bak-20261211-135137`, then created `uq_race_results_race_driver`.
986 rows before and after; a duplicate insert is refused.

The sync updates an existing row in place and upserts new ones, so a conflict becomes an
update and the points are recomputed.

`races` has no unique constraint. Two runs outside the lock could still both create a
newly added race, which the next run would report with the row to delete.

The updated unit files are not installed yet: that needs sudo.

### Stand-in prices (researched, not applied)

Prices are fixed round-1 prices typed into `DRIVER_PRICES` in `seed.py`. The official
feed (`fantasy.formula1.com/feeds/drivers/<round>_en.json`) lists both stand-ins:

| Driver | Debut price | Round 23 price | Selectable in the official game at round 23 |
|---|---|---|---|
| Hirakawa | $6.0M (R19) | $6.6M | no |
| Camara | $6.0M (R20) | $4.2M | yes |

Price 0 does not distort anything today: every value, optimizer, transfer and driver
list filters `price > 0`. On a scratch copy with both at $6.0M, Hirakawa ranked first
for value after one race, and the Haas card listed four drivers.

Also seen, unchanged: the feed marks Ocon unselectable from round 19 (the app still
offers Ocon), and its round-1 prices differ from `seed.py` for Lawson (6.5 vs 6.4),
Bortoleto (6.4 vs 6.5) and Bottas (5.9 vs 5.8).

## 2026-12-11: owner decisions applied

- Hirakawa and Camara stay at price 0.
- Ocon is unavailable: price 0 (`UNAVAILABLE_2026` in `seed.py`). The app has no
  per-round availability, so this is season-wide; it matches "from round 19" only because
  the season is over. Results and points from R1-18 stay stored. Effects: constructor xP
  counts only price > 0 drivers, so Haas now counts Bearman alone (6.90 to 6.10, value
  rank 4th to 5th of 11), and the Haas teammate comparison shows "Not enough data".
- Opening prices corrected to the official feed: Lawson 6.5, Bortoleto 6.4, Bottas 5.9.
- No stored value is computed from a price. `compute_xp_scores` only writes `xp_score`
  for price > 0 drivers, so Ocon's last one is frozen. Teams saved in a browser keep the
  old prices until the driver is picked again.
- Timer offset: not wanted.

## 2026-12-11: 2027 readiness

### Found while auditing team attribution

All 23 stored 2026 rounds were compared with Jolpica's per-round constructor. Three rows
differed: Lawson drove for Red Bull in R12-14 and was stored under Racing Bulls, because
the sync passed no team map and fell back to the driver's roster team. Points are
unaffected. `_result_changed` now includes the team, so a recheck corrects it.

Rehearsed with `--recheck-all` on a copy of production: 3 `race_results.constructor_id`
values change. Fantasy points, drivers, constructors, races and circuit profiles are
identical, and the drift check passes. Lawson's stored `xp_score` on R13-14 resets to 0, as
on any amended row; nothing displays those two values.

### Simulated 2027 (copies of the production database; Jolpica mocked for 2027 only)

| Case | Result |
|---|---|
| Jolpica current = 2027, nothing changed locally | 2027 calendar built, app moves, exit 1 once |
| Next run, before round 1 | "Calendar ready, no completed rounds", exit 0 |
| 2027 calendar not published | Stays on 2026, exit 1 on every run |
| Current still 2026, 2027 published, 8 weeks after the finale | Moves, exit 1 once |
| After round 1, prices still 2026's | 22 rows stored, team swaps followed, new driver added, exit 1 |
| Same with 2027 roster marked loaded | Exit 0 |
| Round 1 names an unknown team | Nothing stored for the round, exit 1, SQL printed |

The 2027 round-1 data was 2026 round 1 with the date moved, Hamilton and Hadjar swapping
teams and a new driver replacing Bottas.

### Behaviour changes visible before 2027

- Constructor figures count who raced in the team's latest race, so Haas is Bearman and
  Camara (was Bearman alone).
- Teammate comparison shows the latest season both drivers raced (2026, was fixed at 2025).
- `/api/sync/status` reports `sync_failing` when the latest run failed.
- Jolpica timeouts are retried twice. Response times of 0.4-5.6s were seen on one
  endpoint, and several requests exceeded the 15s timeout during testing.

## 2026-12-11: after the finale

Every page of the deployed site was opened in headless Chromium at 390px and 1280px: no
console errors or sideways overflow. Two faults were fixed:

- The progression chart heading read "Top 5 ()". The season is now unset by default and
  the heading printed it directly (introduced by PR #24; the API checks could not see it).
- Title odds showed "1 races remaining" after the finale. Remaining rounds now come from
  the round number in the same Jolpica standings as the points, not from calendar dates.

A simulated 2027 before round 1 showed two more, both fixed here:

- The standings views said the provider "may be temporarily down". There are no standings
  to fetch until round 1, and they now say so.
- Title odds took about 26 s on every visit once results without standings stopped being
  cached. The pre-season result is cached again (one slow visit an hour, as before).

Seen and not changed, both older:

- Chip Advisor: between the finale and the next season, "Get Recommendation" does nothing
  until a race is picked by hand, although the list appears to have round 1 selected.
- Title Race: the standings chart labels every other bar, so some drivers have no label.
