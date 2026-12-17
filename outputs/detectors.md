# Detector comparison

Scale 0.05. Thresholds chosen on dev drops [(101, 0.005), (102, 0.005)] (highest recall at <= 50 false alarms per 100k rows), then scored unchanged on 9 held-out drops (seeds 7, 21, 42 x defect rates 0.5%, 2%, 5%).

## Numeric outliers (injected: unit price x100)

| method | chosen | held-out recall | false alarms / 100k rows | worst-drop recall |
|---|---|---|---|---|
| p99_times_k | 3 | 24.8% | 48.5 | 3.5% |
| iqr_k | 3 | 90.9% | 5780.8 | 83.6% |
| log_mad_z | 4 | 34.9% | 75.9 | 3.7% |
| group_median_ratio | 5 | 100.0% | 0.0 | 100.0% |

## Category typos (injected: misspelled status and payment method)

| method | chosen | held-out recall | false alarms / 100k rows | rare valid value rejected |
|---|---|---|---|---|
| edit_distance | - | 25.5% | 5.4 | 0.00 |
| edit_plus_similarity | 0.75 | 25.5% | 5.4 | 0.00 |
