import numpy as np, pandas as pd

t = pd.read_csv("app/data/table.csv")
rows = []
for _, r in t.iterrows():
    ts = pd.read_csv(r["file_path"], usecols=["accel_time_list"])[
        "accel_time_list"
    ].values
    dur = ts[-1] - ts[0]
    rows.append(
        (
            r["user_id"],
            r["label"],
            len(ts),
            dur,
            len(ts) / dur if dur > 0 else np.nan,
            np.diff(ts).max() if len(ts) > 1 else np.nan,
        )
    )

out = pd.DataFrame(rows, columns=["user", "label", "n", "dur", "hz", "max_gap"])
out["group"] = np.where(out["user"] >= 21, "elder", "young")
print(out.groupby("group")[["hz", "dur", "max_gap"]].describe().T)
print("fall files without timestamp:", ((t.label == 1) & t.start_time.isna()).sum())
