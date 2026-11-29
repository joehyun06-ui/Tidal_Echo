# GM-02B-1 · Non-production lifecycle storage adapter

功能父提交固定为 [#248](https://github.com/joehyun06-ui/Tidal_Echo/pull/248) 的
`e2d5424b7182e7bb9a176c811f497f49f3ac2083`。本阶段以 GM-02B-0 审计为设计输入。
历史 #203 只用于检视边界。生命周期状态机本体、runtime writer、业务 schema 和启动路径沿用父树。

| 能力 | 值 |
|---|---|
| `cross_store_atomic` | `False` |
| `production_supported` | `False` |
| `runtime_dispatch_supported` | `False` |
| `real_g3_verified` | `False` |

## 与当前 GM-02A 对接

`Lifecycle` 仍拥有独立 synthetic fixture 的转移语义。由于固定版本直接在私有 fixture 内执行 SQL，adapter 通过公开输出的 **checkpoint** 边界保存证据。测试驱动真实的 GM-02A `closeout`、`reentry`、`reentry_delta`、`safe_commit_point` 和 `reconcile`，把输出提交到另一个含真实 RELAY_TABLE_DDL / version schema 的临时 SQLite，随后通过新的 repository 进程或连接读回。fixture DB 的 authority 表或底层 journal 不进入 canonical DB。adapter 可以恢复 checkpoint 和 receipt，后续 phase 仍由 synthetic 状态机产生。

| 当前 GM-02A 值 | Codec v1 映射 |
|---|---|
| `Target` | conversation / owner / window / epoch 原字段，解码恢复同 dataclass |
| `Snapshot` | pending / active_state / recent_anchors / summary_candidates，单独编码时保留 tuple，closeout 的 JSON 列表接口仍为 list |
| `SourceRef` | cursor / event / revision / sha256，单独编码还原同 dataclass。package 保留原有字典序列及游标，顺序、连续性、唯一事件与引用类型均核验 |
| closeout | 严格保留 Snapshot、completion_state、turn_digest、tool_boundary、conversation_id、window_id、context_epoch、closeout_id、candidate、source_cursor、created_at、schema_version |
| reentry 与 delta | 保留 closeout 共有字段、previous_window/epoch、候选 window/context_epoch、source_refs、source_cursor、context_budget、version。核验 closeout 绑定及完整 package hash |
| `reconcile` | 保留 id / kind / request_hash / phase / crossed / evidence / candidate / old_window / last_confirmed_phase / mutation_boundary_crossed / reconcile_only / final_receipt，按 GM-02A 的三种 phase 校验组合 |
| final receipt | epoch / id / window / version / created_at，核验对应候选、包版本及 epoch 变化。历史 close/prepare 对账中的 final 可以编码，存储层拒绝用历史观察覆盖当前状态 |

严格 UTF-8 JSON，版本和字段显式冻结，BLOB 上限 256 KiB。拒绝 duplicate key、非有限数、未知 phase/version、布尔整数、失配请求和非法 cursor/ref。SQL 端先限制 stored checkpoint 及 binding 的类型和字节长度，再交给 decoder。持久化保留派生候选及必要哈希/引用。这里的 SHA-256 只作内容及请求身份核验。

## Canonical SQLite 与独立 JSON 观察

- 调用方显式提供 **临时、已存在、单一文件库**的 connection factory，开库方式由调用方负责。默认 `enabled=False`，拒绝工作且不调用工厂。无环境变量、默认路径、startup hooks 或自动安装。
- fixture 显式安装三个命名空间表，保存 metadata、当前 state、按 conversation/request_id 锁定的持久 receipts。拒绝缺失、部分、未知版本与 owned schema 漂移。空表 rollback 只删除这三张表，有任一 state 或 receipt 时拒绝。既有数据及 migrations 不参与安装回滚。
- `observe`、`load`、`reconcile` 在 query-only 事务下读。写事务内针对 canonical validation 临时设置 query_only，只执行直接 SQL 查询。JSON root 必须 live 且有显式 provider，SQL root 不可本身为 alternative。selected version 必须与当前值一致，存在真实 edge 链归属于 root。每条引用及 scoped high-water 只验证既有可见 user/voice/reply，拒绝删除、redaction、scope 移动和异常游标。canonical 验证不调用可能补写数据的 version-list 或 status helpers。
- `save` 使用 `BEGIN IMMEDIATE`，重读边界证据、核验 expected lifecycle revision、写 state 和 receipt，再 commit 一次。异常回滚两者。重复的 request_id 由持久 receipt 回读原持久化结果，更换 digest 或原 mutation 数据则拒绝。历史 receipt 不包含可发送内容。这里的 committed 指存储事务，UNKNOWN fixture 操作仍保持 UNKNOWN。
- synthetic switch 若已确认无副作用，可保存同一候选的新 package 观察及后续连续 delta。`UNKNOWN_POST_BOUNDARY` 不允许退回 prepare 或切换候选。
- JSON reader 限制普通文件、1 MiB、叶子 symlink、POSIX owner/私有访问和稳定读入，使用 strict JSON。tombstone 不可重新匹配 live row，root/selected 必须同 provider，无默认 provider。输出只含 ID、provider、文件身份和 digest。调用方控制实验目录，权限结论限定在平台能够验证的范围。这个 reader 是观察者，生产 owner 和 Codex 历史 pin 仍需各自的可信证据提供者。
- SQL 提交前再次观察 JSON 身份/哈希。已观测到改变即回滚。提交后另一次观察若改变或不可验证，返回 `committed_authority_changed_reconcile_required`。此时只读核对已提交 receipt，不能返回陈旧 checkpoint 作为可用状态。第二次读无法排除最后一次观察后的文件替换。
- selection A→B→A 反例保留。可检测的最终选择或 edge 漂移会被拒绝。当前 selected version 无单调 revision，两个观察的端点相同无法证明中间没有切换。canonical message high-water 也不等于 API、Codex 或 G3 已消费游标。

## 验收和余下门槛

故障测试覆盖 state/receipt 中间回滚、进程退出后的回执恢复、重复请求和散列冲突、生命周期 revision、版本/edge/消息漂移、JSON 前后变化与观察后竞态、schema/codec 损坏、空表回滚、关闭状态、独立 SQLite 写锁和并发 CAS。持久性结论限定在合成 fixture 的进程重启环境。

GM-00C 与 GM-01B 仍是生产 gate。API 和 Codex 的可靠持久 consumed cursor 仍未解决。GM-02B-1 的适用范围是合成 canonical SQLite 与独立观察的 JSON authority，Production HOLD 保持。
