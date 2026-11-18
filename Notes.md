# Data notes (Week 1)

- 41 volunteers, 8 fall files + 16 ADL files each = 984 files (328 fall, 656 ADL).
- Each CSV is blocked by sensor: acc, acg, gyro, hrt (heart rate, 3-ish rows), mgm. Use only the acc block.
- Column `a` is constant 3.0 in acc rows (meaning: verify). Ignore it.
- Timestamps `t` are unusable. Rate is unknown: paper implies 20 samples = 5 s (about 4 Hz, unverified). All plots use row index.
- Acc rows per file: min 18, median about 440-540, max 5758. Window = 20 rows (paper's setting).
- user31 fall files 1, 3, 4, 6 have a stray dot in the filename; handled by the loader.
- ADL id to activity mapping: not found in the files (verify in paper).
- Fall example: user1 fall peak about 20 at row 16, second peak about 10 at row 18; walking-like ADL stays under 3.
- Acc unit: verify.

- user1 fall: peaks about 20 (row 16) and about 10 (row 18); tail (last 40 rows) mean 0.1, std 0.027 vs pre-impact std 0.54 and ADL std 0.47. Values look gravity-removed (rest is about 0). Unit: verify. Other falls: not checked yet.

- Median window peak by fall type: 7: 19.1, 5: 25.1, 2: 30.7 (the weakest, and the most missed); other types 57-91. Hypothesis: weak types are the "soft" falls (verify in Table 1).

> primary good enough model goal: 75% of falls caught, under 10% of ADL files with a false alarm.