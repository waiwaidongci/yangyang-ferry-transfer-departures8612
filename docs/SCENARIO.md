# 离岛轮渡换乘操作演示

在新数据库中运行 `python3 -m service --db state/demo.sqlite3 demo`。输出包含逐步的动作名和结构化结果。下表按顺序列出动作与每步预期响应。

| 步骤 | 动作 | 预期响应字段 |
| --- | --- | --- |
| 1 | `find-journeys` | status |
| 2 | `create-schedule` | release |
| 3 | `upload-schedule` | accepted |
| 4 | `set-transfer-rule` | version |
| 5 | `publish-schedule` | sailings |
| 6 | `find-journeys` | keys |
| 7 | `find-journeys` | keys |
| 8 | `ingest-notices` | applied |
| 9 | `find-journeys` | keys |
| 10 | `ingest-notices` | applied |
| 11 | `find-journeys` | keys, suppressed |
| 12 | `ingest-notices` | applied |
| 13 | `find-journeys` | keys, release |
| 14 | `explain-connection` | eligible, rule_version |
| 15 | `bulletin` | selected_sequences |
| 16 | `enroll-trial` | enrolled, groups |
| 17 | `record-outcomes` | applied |
| 18 | `record-punctuality` | applied |
| 19 | `trial-report` | reported_on_time, direct_priority |
| 20 | `find-journeys` | ordering, keys |
| 21 | `record-outcomes` | applied |
| 22 | `trial-report` | direct_priority, comparison |
| 23 | `find-journeys` | group, ordering, keys |
| 24 | `find-journeys` | group, ordering, keys |
