import pandas as pd
from pathlib import Path

ROOT = Path("app/data")
DATA = ROOT / "50Hz"

ts = pd.read_csv(ROOT / "fall_timestamps.csv").drop_duplicates("filename")

rows = []
seen = set()
for mov_dir in sorted(DATA.iterdir()):
    if not mov_dir.is_dir():
        continue
    code = mov_dir.name
    label = 1 if code.startswith("F") else 0
    for f in sorted(mov_dir.glob("*_accel.csv")):
        parts = f.stem.split("_")
        user, trial = parts[0], parts[1]
        key = f"{code}/{user}_{trial}"
        if key in seen:  # <-- dedupe raw files
            continue
        seen.add(key)
        rows.append(
            {
                "user_id": int(user.lstrip("Uu")),
                "movement_code": code,
                "trial": trial,
                "label": label,
                "key": key,
                "file_path": str(f),
            }
        )

table = pd.DataFrame(rows)
table = table.merge(ts, left_on="key", right_on="filename", how="left")
table["has_timestamp"] = table["start_time"].notna()
table.to_csv("app/data/table.csv", index=False)

print("rows:", len(table))
print(table.groupby(["label", "has_timestamp"]).size())
print("young ADL:", len(table[(table.label == 0) & (table.user_id < 20)]))
print("elder ADL:", len(table[(table.label == 0) & (table.user_id > 20)]))
