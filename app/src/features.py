import numpy as np
import pandas as pd

# We use 40Hz as nominal, but the code below uses real timestamps
WINDOW_SEC = 3.0
STRIDE_SEC = 1.0


def load_signal(path):
    df = pd.read_csv(path)
    return (
        df["accel_time_list"].values,
        df[["accel_x_list", "accel_y_list", "accel_z_list"]].values,
    )


def extract_features(window_data, window_times):
    """
    window_data is a numpy array of shape (N, 3) -> N samples, 3 axes.
    window_times is a numpy array of shape (N,) -> real time values.
    Returns a 1D array of 18 features.
    """
    # Convert to 4 channels: x, y, z, and magnitude
    x, y, z = window_data[:, 0], window_data[:, 1], window_data[:, 2]
    mag = np.sqrt(x**2 + y**2 + z**2)
    signals = [x, y, z, mag]

    feats = []
    for sig in signals:
        feats.extend(
            [
                np.mean(sig),
                np.std(sig),
                np.max(np.abs(sig)),  # impact peak
                np.min(sig),  # downward spike
            ]
        )

    # Find the index corresponding to the last 1 second of real time
    t_end = window_times[-1]
    t_start_last_1s = t_end - 1.0
    last_1s_idx = np.searchsorted(window_times, t_start_last_1s)

    # Find the index corresponding to the first 2 seconds of real time
    t_start = window_times[0]
    t_end_first_2s = t_start + 2.0
    first_2s_idx = np.searchsorted(window_times, t_end_first_2s)

    # Safeguard against edge cases where indices are 0 or len
    last_1s_idx = max(1, last_1s_idx)
    first_2s_idx = min(len(window_times) - 1, first_2s_idx)

    # 1. Stillness (std of the last 1 second)
    stillness = np.std(mag[last_1s_idx:])

    # 2. Impact then quiet (max abs in first 2s minus max abs in last 1s)
    impact_first_2s = np.max(np.abs(mag[:first_2s_idx]))
    impact_last_1s = np.max(np.abs(mag[last_1s_idx:]))
    impact_then_quiet = impact_first_2s - impact_last_1s

    feats.extend([stillness, impact_then_quiet])
    return np.array(feats)


def build_dataset(table_path="app/data/table.csv"):
    table = pd.read_csv(table_path)
    X, y, users = [], [], []

    for _, row in table.iterrows():
        times, sig = load_signal(row["file_path"])

        # We need at least 3 seconds of data to make a window
        if len(times) == 0 or times[-1] - times[0] < WINDOW_SEC:
            continue

        start_time = times[0]
        end_time = times[-1]

        # Slide the window across the entire duration of the file
        current_start = start_time
        while current_start + WINDOW_SEC <= end_time:
            current_end = current_start + WINDOW_SEC

            # Find the exact sample indices for this time window
            idx_start = np.searchsorted(times, current_start)
            idx_end = np.searchsorted(times, current_end)

            window_data = sig[idx_start:idx_end]
            window_times = times[idx_start:idx_end]

            # Ensure window has enough samples to be valid
            if len(window_data) > 10:
                if row["label"] == 1 and pd.notna(row["start_time"]):
                    fs, fe = float(row["start_time"]), float(row["end_time"])
                    # Check overlap with the actual fall interval
                    label = 1 if (current_end > fs) and (current_start < fe) else 0
                else:
                    label = 0

                feats = extract_features(window_data, window_times)
                X.append(feats)
                y.append(label)
                users.append(row["user_id"])

            # Advance by exactly 1 second of real time
            current_start += STRIDE_SEC

    return np.array(X), np.array(y), np.array(users)
