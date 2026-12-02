# GM-02AKR · Codex bound-turn snapshot audit

`GM-02AKR_CODEX_BOUND_TURN_SNAPSHOT_RECONCILIATION = BLOCKED`

`GM-02AK_CODEX_BOUND_TURN_EVENT_RECONCILIATION = BLOCKED`

Codex 0.160.0 的历史读取可以反复返回同一组终态字段，同时遗漏最终正文。Native automatic completion 在本阶段停止。后续由独立 upstream capability gate 审计能提供完整终态读、固定版本或稳定 replay/cursor 的候选协议。

## 固定基线

| Git 对象 | Commit | Tree |
| --- | --- | --- |
| #323 固定 AJ | `e79099dda7d5106f9cc6bf67783daf7d8a7c6d30` | `82183568bf3d5bacd914c8f8be7ad8eb7cafd1bc` |
| #325 feature head，也是 AKR 的直接父提交 | `f8fda9102868b8bcfc0837f58240c193ed1ab28b` | `74d3dc9d9ea7db3dc1f7398f7d6a51a47e82c8c4` |
| #325 test merge | `175494aec031ffb952af8cebd268879a63556833` | `74d3dc9d9ea7db3dc1f7398f7d6a51a47e82c8c4` |
| #326 CI-only head | `c2a8acab303c49162a1896879e66a4394c7cbaea` | `974f12937c845076753c59f11ad58b17b5c9cbc3` |
| #326 CI-only test merge | `0551fad52a53974820c7eae92eb39af8a4eacf04` | `974f12937c845076753c59f11ad58b17b5c9cbc3` |

已核对远端 PR head、本地 Git tree 和 parent。#325 feature head 的直接父提交是固定 AJ。#326 基于 #325，只改 Python CI runner 一行，未纳入 AKR 功能继承链。上游使用真实 `codex-cli 0.160.0` 生成实验性及稳定协议 schema，并核对官方 tag 指向 `a956835d020762cb2b570053af06f643a11c0ecc`。 [归汀 #325](https://github.com/joehyun06-ui/Tidal_Echo/pull/325) · [Codex 0.160.0](https://github.com/openai/codex/releases/tag/rust-v0.160.0)

## 固定版读接口

| RPC 或字段 | 协议和实现提供的事实 | 终态门槛 |
| --- | --- | --- |
| `thread/resume` | 恢复并订阅现有 thread。可核对 `thread.id`、history mode 和 turn ID。归汀请求最近一页、降序、`itemsView=summary`。 | 这一页可截断。summary 只保留展示所需条目。返回值没有完整性收据、固定历史版本或 freshness 证明。 |
| `thread/read(includeTurns=true)` | 返回明确的 thread 元数据。Legacy 重建 rollout；paginated 走兼容的完整历史水合。 | 分页 turn 和 items 读取未固定在共同 revision。Legacy reader 跳过无法解析的行，调用方拿不到解析错误总数。 |
| `thread/turns/list` | 返回 turn ID、status、可选时间和 items view。Paginated `full` 先读 turn shell 再逐页读 items。 | `Full` 的范围是当前投影中可用的 items。若线程在本地不 active，API 可把 `inProgress` 映射为 `interrupted`，该状态可能没有显式持久终止边界。 |
| `thread/items/list` | 可以按 thread 和 turn 过滤。返回 `turnId`、item ID/type，按 created ordinal 分页，附可选起止时间。部分工具 item 有自己的 status。 | 结束页只表示本次投影读完。完成时间可以缺失，也没有应有 item 数量、稳定组合清单或投影水位。单条工具成功或失败不证明整轮所有工具都已收齐。 |
| 实验性 `thread/timeline/list` | 对 paginated thread 返回 rollout 投影。普通 item 和 turn 边界可见 `turnId`，voice realtime 条目没有普通 turn 的归属字段。排序键为 `(position, kind, id)`。 | `position` 可有正常空洞，cursor 可以定位页边界但没有 snapshot generation，也没有原始记录完整性、跨页一致性或最后正文承诺。 |
| `thread/searchOccurrences` 与线程清单 | 查询可见投影中的匹配文本或列出 thread 元数据。固定版请求表没有独立的 `turn/read` 或 sealed final-output RPC。 | 无法绕开相同的历史投影局限。 |

[固定版请求表](https://github.com/openai/codex/blob/a956835d020762cb2b570053af06f643a11c0ecc/codex-rs/app-server-protocol/src/protocol/common.rs) · [thread schema](https://github.com/openai/codex/blob/a956835d020762cb2b570053af06f643a11c0ecc/codex-rs/app-server-protocol/src/protocol/v2/thread.rs#L1671) · [turn items view](https://github.com/openai/codex/blob/a956835d020762cb2b570053af06f643a11c0ecc/codex-rs/app-server-protocol/src/protocol/v2/thread_data.rs#L411) · [读取与状态归一化](https://github.com/openai/codex/blob/a956835d020762cb2b570053af06f643a11c0ecc/codex-rs/app-server/src/request_processors/thread_processor.rs#L3218) · [timeline 查询及排序](https://github.com/openai/codex/blob/a956835d020762cb2b570053af06f643a11c0ecc/codex-rs/thread-store/src/local/thread_history/realtime.rs#L20)

Paginated 原始 rollout 先落盘，SQLite 视图随后投影，投影错误可以只记日志，导致查询落后。固定版投影会跳过坏行、无法解码的记录和缺失 ordinal 区间，可以在同一投影中继续处理后面的终止记录。终止记录的原始 `last_agent_message` 与投影出来的 agent item 分属两处，RPC 未返回两者的匹配收据。分页 cursor 缺少可跨查验的 revision 或签名，读多次相同值无法排除长期缺口。 `thread/revert` 能改变可见历史。跨页、恢复及重启也缺少针对已绑定 turn 的固定终态版本。 [写入与投影](https://github.com/openai/codex/blob/a956835d020762cb2b570053af06f643a11c0ecc/codex-rs/thread-store/src/local/live_writer.rs#L327) · [投影跳过异常](https://github.com/openai/codex/blob/a956835d020762cb2b570053af06f643a11c0ecc/codex-rs/thread-store/src/local/thread_history_materialization.rs#L145) · [终止与 item 投影](https://github.com/openai/codex/blob/a956835d020762cb2b570053af06f643a11c0ecc/codex-rs/app-server-protocol/src/protocol/thread_history_projection.rs#L21) · [历史变更](https://github.com/openai/codex/blob/a956835d020762cb2b570053af06f643a11c0ecc/codex-rs/thread-store/src/local/revert_thread.rs)

### 真实 pinned CLI 反例

使用全新的临时 Codex home 和合成 rollout。对照组有相同 thread/turn ID、user item、两个 `final_answer` item 和最后的终止记录。故障组只把第二个 final item 的 rollout 行替换为坏行，终止记录仍指向该 item 的正文。真实 0.160.0 将两份测试数据都迁移到 paginated history，再通过 stdio 读取。每组在同一进程读两次 timeline，随后启动新进程读取同一历史。零 `thread/start`、`turn/start`、新 thread ID 或新 turn ID。实验只使用测试数据。 [可重复测试](../backend/tests/test_codex_0160_contract.py)

| 真实读取 | 正常合成历史 | 损坏合成历史 |
| --- | --- | --- |
| `thread/read(includeTurns=true)` | 匹配 thread/turn，`completed`，有实际最后一项 | 匹配 thread/turn，`completed`，只保留较早的 final item |
| `thread/turns/list(itemsView=full)` | `completed`、`full`、`nextCursor=null`，有实际最后一项 | 同样的终态和分页字段，只保留较早的 final item |
| `thread/items/list(turnId=…)` | 匹配 turn，实际最后一项可读 | 匹配 turn，`nextCursor=null`，实际最后一项缺失 |
| `thread/timeline/list` | 末尾有最后一项和 `turnCompleted` | 末尾有较早一项和 `turnCompleted`，`nextCursor=null` |
| 重复读取、重连和进程重启 | fixture 中的 turn、items、timeline 相同 | 相同的缺项结果重复出现 |

本地未取得独立 `thread/resume` 实测结果。该请求在当前执行环境的 AGENTS 文件读取阶段遇到 bwrap 的 NETLINK_ROUTE 限制。resume 的结论来自固定版本 schema 和实现，其他四个 RPC 均有真实二进制结果。健康历史上的排序和 item ID 重复稳定，仍无法证实缺项历史的完整性或所有 bound turn 的终态稳定性。

AK 的事件 ID、连续 sequence、可恢复 event cursor 和 realtime delta 到持久位置的映射继续缺失。上述反例完全从独立请求读取，无需将通知与历史拼接。

## 归汀终态门禁

- 基础与 canary worker 共用观察路径。notifications 仅进入临时观察队列，通过原有身份与 epoch 检查，可唤醒独立历史读取。通知状态、文本及 usage 均不用于写入终态。断流等待超时后走同一历史观察，观察路径不执行 interrupt。
- 匹配当前 bound turn 的 terminal 历史观察写入 `dispatch_uncertain`，error category 为 `codex_bound_snapshot_unverified`，释放 lease，排除自动 recovery claim。现有 `callback_pending` 历史行也不能重放 callback。无匹配 turn、读取失败或非终态保留既有状态。
- 暂停写入在同一个 SQLite 写事务内复核当前 claim/lease、active session、session/thread/attempt/workspace、turn ID 和唯一绑定。覆盖 stale result、旧 owner、lease expiry 和 takeover。COMMIT 返回不明确时，现存 lease 或已持久化暂停记录决定后续读取。
- 现有 job 行表达暂停结果、thread/turn、claim 计数和写入时间。上游 verifier 为空，canonical digest、已验证 terminal status 及 reconciliation receipt 未生成。没有 schema 变更。已暂停行无法被后到的重复或不同 payload 覆盖。

## 故障矩阵

上游 fake SQLite 独立记录调用与交付次数。本地 native DB 是真实临时 SQLite。这里的读计数是实际 `thread/resume` 请求。创建计数顺序是 `thread/start` / thread creates / `turn/start` / turn creates。**保持**是 `in_progress`，**暂停**是 `dispatch_uncertain` 和上述固定错误类别。每个已执行编号都检查 job 与 session、assistant message ID 及四个创建计数。 [故障测试](../backend/tests/test_gm_02akr_bound_turn_snapshot.py)

| # | 场景 | 创建计数 | 通知交付 | 历史读 | Canonical digest | Reconciliation 结果 | Callback pending | Job | Session |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | 通知完整，历史已终态 | 0/0/0/0 | 4 | 1 | 无 | 暂停写入 | 否 | 暂停 | active |
| 2 | 丢中间 delta，历史已终态 | 0/0/0/0 | 3 | 1 | 无 | 暂停写入 | 否 | 暂停 | active |
| 3 | 完全断流，历史已终态 | 0/0/0/0 | 0 | 1 | 无 | 暂停写入 | 否 | 暂停 | active |
| 4 | 通知重复 | 0/0/0/0 | 4 | 1 | 无 | 暂停写入 | 否 | 暂停 | active |
| 5 | 通知乱序 | 0/0/0/0 | 4 | 1 | 无 | 暂停写入 | 否 | 暂停 | active |
| 6 | 提前到达的 terminal | 0/0/0/0 | 1 | 1 | 无 | 历史仍进行中 | 否 | 保持 | active |
| 7 | 非终态历史 | 0/0/0/0 | 0 | 1 | 无 | 历史仍进行中 | 否 | 保持 | active |
| 8 | 终态且缺最终正文 | 0/0/0/0 | 0 | 1 | 无 | 暂停写入 | 否 | 暂停 | active |
| 9 | 终态且表面完整 | 0/0/0/0 | 0 | 1 | 无 | 暂停写入，直调旧 promotion 也拒绝 | 否 | 暂停 | active |
| 10 | 相同历史重复读取 | 0/0/0/0 | 0 | 2 | 无 | 相同观察仍无 authority | 否 | 暂停 | active |
| 11 | 同一 identity 不同 payload | 0/0/0/0 | 0 | 2 | 无 | 输入有差异，无 canonical 写入 | 否 | 暂停 | active |
| 12 | 首个历史页缺 bound turn | 0/0/0/0 | 0 | 1 | 无 | 找不到匹配 turn | 否 | 保持 | active |
| 13 | 历史 item 顺序变化 | 0/0/0/0 | 0 | 2 | 无 | 顺序变化不能打开门禁，运行时未消费 timeline | 否 | 暂停 | active |
| 14 | 后续 turn 含 final item | 0/0/0/0 | 0 | 1 | 无 | 只观察 bound turn，未借用后续正文 | 否 | 暂停 | active |
| 15 | 错 thread | 0/0/0/0 | 0 | 1 | 无 | RPC identity 拒绝 | 否 | 保持 | active |
| 16 | 错 turn | 0/0/0/0 | 0 | 1 | 无 | bound turn identity 拒绝 | 否 | 保持 | active |
| 17 | stale claim | 0/0/0/0 | 0 | 0 | 无 | 读取前拒绝 | 否 | 保持 | active |
| 18 | 读取时 lease expiry | 0/0/0/0 | 0 | 1 | 无 | 同事务拒绝写入 | 否 | 保持 | active |
| 19 | takeover 后旧 owner 返回 | 0/0/0/0 | 0 | 1 | 无 | 同事务拒绝写入 | 否 | 保持 | active |
| 20 | 暂停写入前硬退出 | 0/0/0/0 | 0 | 1 | 无 | 子进程退出，写入未发生 | 否 | 保持 | active |
| 21 | 暂停 COMMIT 失败 | 0/0/0/0 | 0 | 1 | 无 | 回滚，原 lease 留存 | 否 | 保持 | active |
| 22 | 暂停 COMMIT 成功、ACK 丢失 | 0/0/0/0 | 0 | 1 | 无 | 持久暂停抑制重领 | 否 | 暂停 | active |
| 23 | 服务重启后重复进入 worker | 0/0/0/0 | 0 | 1 | 无 | 独立进程读到暂停，未产生新历史读 | 否 | 暂停 | active |
| 24 | 四 worker 并发返回同一历史 | 0/0/0/0 | 0 | 4 | 无 | 一次写暂停，另外三个被 lease 拒绝 | 否 | 暂停 | active |
| 25 | 有 terminal 通知但无可核对历史 | 0/0/0/0 | 1 | 1 | 无 | 无匹配历史 | 否 | 保持 | active |
| 26 | 已验证后重复 terminal | — | — | — | 无 | 已验证前置状态不可达 | 否 | — | — |
| 27 | 已验证后重复相同读取 | — | — | — | 无 | 已验证前置状态不可达 | 否 | — | — |
| 28 | 已验证后出现 payload 冲突 | — | — | — | 无 | 已验证前置状态不可达 | 否 | — | — |
| 补充 | 暂停后重复通知、相同与冲突输入 | 0/0/0/0 | 2 | 1 | 无 | 无新读或写，暂停结果一致 | 否 | 暂停 | active |
| 补充 | 重连后投递新 epoch 的通知 | 0/0/0/0 | 2 | 1 | 无 | 旧 epoch 丢弃，正常暂停 | 否 | 暂停 | active |
| 补充 | 旧 `callback_pending` 行恢复 | 0/0/0/0 | 0 | 1 | 无 | 改为暂停，callback 未调用 | 否 | 暂停 | active |
| 补充 | 读取期间 session 绑定改变 | 0/0/0/0 | 0 | 1 | 无 | 同事务拒绝旧绑定 | 否 | 保持 | active，新 thread binding |

## 能力标志

`cross_store_atomic`、`production_supported`、`all_writers_integrated`、`http_integrated`、`native_integrated`、`runtime_dispatch_supported`、`real_g3_verified`、`automatic_switch_ready`、`runtime_consumption_verified`、`external_cleanup_supported`、`g3_delete_supported`、`version_creation_integrated`、`runtime_selection_confirmed`、`automatic_recovery_supported`、`upstream_idempotency_supported` 均为 `False`。

Production HOLD。GM-00C 与 GM-01B 独立设卡。
