## Week 1 progress (Nov 16-22)

Done: repo + README, data checks, fall vs ADL plot, 20-row windows (6 simple features),
split by volunteer (8 test volunteers), baseline random forest.

Baseline (threshold 0.5, untuned, 8 unseen volunteers):
- Falls caught: 40 of 64
- False alarms: 95 of 8,024 normal windows; 12 of 128 normal files had at least one
- 82 of 95 false-alarm windows come from ADL 4

Issues: timestamps unusable, sampling rate unverified (using rows); ADL id names not
found in files; heart rate is a tiny block inside each file, not separate files.

Next (Week 2): look at false alarms by activity, missed falls by type, improve the
model and threshold, severity rules, agent function with 3 tests.

Questions for the meeting: confirm the rate and ADL names in the paper; confirm
using file-level and window-level counts.