# 备份耗时优化方案（输出功能零变更）

- 首次制定于 2026-12-10，2026-12-15 更新第 11 节的自然运行结果
- 范围：`backup.write`（备份写入）与 `backup.verify` / `backup.verify_delivery`（备份深复核）两条路径
- 状态：方案已按源码与 12/8、12/9 运行回执核验（见 §8）；2026-12-10 批判性审查后修订（见 §9）；C1–C4 已于 2026-12-10 下午实施（见 §10），C5 按 profile 门未实施；第 11 节已核对自然续办和完成情况，第 7.2 节完整性能门槛仍未通过
- 契约地位：现行备份核验契约仍为 [backup-verification-design.txt](backup-verification-design.txt)；本文记录分项设计与验收，现行约束归入核验契约
- 硬前提：四份 daily-workflow 备份是不同账户修订的独立恢复点，**不合并、不删除、不降低任何校验强度**

---

## 1. 目标与硬约束

### 1.1 目标

在不改变任何对外输出与审计语义的前提下，同时压缩两块耗时：

| 项目 | 12/9 实测 | 12/8 实测 | 目标（验收区间，非承诺） |
|---|---:|---:|---:|
| 备份写入（4 份合计） | 51.54 min | 69.09 min | ≤ 25 min |
| 备份深复核（主备份） | 42.47 min | 41.26 min | ≤ 20 min |
| 两项合计 | 94.01 min | 110.35 min | ≤ 45 min |

说明：报告发布时间（≈19:53）由 LLM 计划冻结时刻决定，与备份耗时无关；本方案缩短的是晚间尾段（必要运行 21:55/22:04 结束、22:00/22:15 巡检），不会提前报告。

### 1.2 硬约束（任何一条被破坏即方案失败）

1. 每晚仍产生四份独立备份：独立 SQLite 快照（`SQLITE_BACKUP_INDEPENDENT`）、独立配置副本、hardlink 证据、独立 manifest；保留策略（最近 30 份）不变。
2. 创建核验（`capture_seal`）与独立复核（`independent_verify`）都完整执行；`core / members / strategy / closure / final` 五个阶段一个不少；`READY` 的判定条件不变。
3. 所有 receipt 的语义不变：仍绑定 `verification_identity()`（验证器源码身份）与依赖文件的精确 `file_identity`；缓存命中必须重新核对全部依赖 stamp；任何字节、身份、规则变化都必须使缓存失效并回退全量校验。
4. `restore_backup` 恢复路径不变：恢复时仍逐字节校验每个成员与配置。
5. 对外产物不变：manifest / capture.json / delivery.json / journal 字段、报告、dashboard、runtime 日志事件契约均不改变。
6. workflow 阶段顺序、调度、预算切片契约（`MANUAL_BACKUP_SLICE_SECONDS=120`、`FROZEN_TAIL_SLICE_SECONDS=600`、60 分钟 invocation 预算）不变；本方案不改 `application/workflow.py` 的调度逻辑。
7. 篡改行为不变：改一个字节、换 inode、改验证器源码，必须产生与今天相同的失败/重验结果。

---

## 2. 实测基线（数据来源：`logs/runtime/2026-12-0{8,9}/`、`data/state/workflow/journal.json`）

### 2.1 12/9 晚间（session 2026-12-09，journal `evenings['2026-12-10']`）

五次 workflow invocation：19:05:52–20:05:53、20:15:02–21:15:10、21:30:05–21:55:49、22:00:03–22:00:29（25.9s 交付校验）、22:15:03–22:15:50（47.0s 巡检）。

**备份写入 51.54 min**（`backup.write` stage 合计）：

| 备份 | 写入耗时 | 语义 unit active（original+binding） | export | copy |
|---|---:|---:|---:|---:|
| 508ba246（语义执行靠后） | 15.52 min | 643.9 s | 131.7 s | 12.3 s |
| 1075f844（主备份，语义执行靠前） | 14.80 min | 26.4 s | 138.2 s | 15.0 s |
| 31fbbc2e（语义执行靠后） | 14.32 min | 542.8 s | 137.5 s | 14.3 s |
| 104db5bc（语义执行最先） | 6.91 min | 0.5 s | 134.3 s | 13.9 s |
| 合计 | 51.54 min | 1213.6 s ≈ 20.2 min | 541.7 s ≈ 9.0 min | 55.5 s ≈ 0.9 min |

注：capture（取样）顺序为 104db 19:19 → 508 19:21 → 31fb 19:36 → main 19:53；seal（证据归档）执行顺序为 main（19:53–20:20）→ 104db（20:04–20:29）→ 31fb/508 交替（20:29–20:56）。语义成本差异取决于**语义 unit 的执行时点**相对于其他备份 hardlink 的先后，见 §2.3。

写入侧 unit active 合计 30.18 min（22 个切片），**非 unit 时间 21.36 min**（主要是 `ledger_closure` 的行/文档/对象展开——closure 只调 `progress.completed()`，不计入 `unit_active_ms`——以及逐文件循环、检查点、retention、manifest）。

**备份深复核 42.47 min**（`backup.verify` 24.48 + `backup.verify_delivery` 17.99；两者调用同一个 `ledger.verify_backup_step`，只是阶段标签不同）：

- 主备份 1075f844 共 14 个 `independent_verify` 切片：20:57–21:15 的 11 个（81–116 s/片，`BACKUP_VERIFICATION_BUDGET_EXHAUSTED`）+ 21:30–21:55 的 3 个（595.2 s / 601.1 s / 268.6 s），21:55:41 READY。
- unit active 合计 27.87 min：`binding` 871.1 s ≈ 14.5 min、`original` 795.7 s ≈ 13.3 min、`member` 5.0 s、`core` 0.3 s。
- **非 unit 时间 14.60 min**，集中在 closure：601.1 s 的 closure 切片只有 49.4 s unit active；268.6 s 的收尾切片 unit active 为 0（含 1975 行 / 250.6 MB 的行前缀重哈希、文档/对象展开、`_check_graph`、final 发布）。
- 其余三份备份只有写入/交付回执，无独立深复核切片（与今天一致，保持不变）。

### 2.2 12/8 基线

- 写入 69.09 min；capture unit active 42.11 min（original 1151.1 s、binding 781.8 s、export 537.9 s、copy 55.9 s）。
- 深复核 41.26 min（`backup.verify` 41.18 + 最终交付回执 0.08）；unit active 27.45 min（binding 879.1 s、original 761.0 s）。

### 2.3 关键观察（根因线索）

1. **语义成本取决于执行时点**：12/9 语义 unit 最先执行的 104db 仅 0.5 s、主备份 26.4 s（前夜 receipt 尚有效）；而在 main/104db 完成 hardlink（源文件 ctime 已漂移）之后才执行语义 unit 的 508/31fb，分别花费 643.9 s / 542.8 s。每份备份创建 hardlink 会改变源文件 ctime，使后续执行的语义 receipt 失效，而现有 rebind 机制覆盖不足（§3 R1）。
2. **export 四份重复全量处理，但批次键互不相同**：134.3 / 138.2 / 131.7 / 137.5 s。实测四份 manifest 的 `market_snapshots` 批次元组 **0 个完全相同**；观测集合为嵌套子集（102,064 ⊂ 102,341 ⊂ 102,649 ⊂ 104,737，重叠 ≥97.4%）。原因是 `_evidence_inventory` 按位置把 snapshot 块与 256 观测块配对，观测总数随修订增长导致全部批次键漂移（§3 R4）。
3. **深复核每晚接近恒定**（41.26 → 42.47 min）：独立复核使用归档根命名空间，语义 receipt 不落盘、跨 invocation 全冷（§3 R3），只能靠进度游标复用已完成 unit。
4. 主备份写入第 1 切片 568.8 s 中 unit active 仅 26.4 s，其余 ≈542 s 是 closure 展开等非 unit 工作。

---

## 3. 根因分析（源码锚点均为 2026-12-10 当前代码）

### R1 ctime-only 身份漂移使语义 receipt 失效，rebind 覆盖不足

- hardlink 创建合法地改变源文件 ctime（`maintenance.py` `_backup_locked` 内注释："The verified hard link itself legitimately changes ctime of the live source"）。`file_identity = [dev, ino, size, mtime_ns, ctime_ns]`，ctime 变化即 receipt 依赖失效。
- `decision_evidence.py` `rebind_verified_dependencies(root, transitions, max_receipts=4096, max_bytes=64MB)`：
  - 只接收**当前切片** `VerifiedLinkBatch.transitions()`（`maintenance.py` `_backup_locked` 末尾调用）；早前切片/早前备份的迁移记录不可得。
  - 扫描预算 4096 份 receipt / 64 MB，而 `data/state/verification/` 实测已有 **72,985** 份 receipt（2026-12-10），结构性扫不完。
  - `_REBIND_KINDS = {frozen_plan_header, strategy_decision, strategy_index_binding, plan_decision, public_plan_summary, opaque_evidence_object, backup_archive_layout_v2}`，**不含 `backup_document_references`**（12,249 份投影 receipt、依赖合计 38.7 GB）。投影 receipt 一旦 ctime 漂移就永远冷掉，只能全文重读重投影。
- `decision_evidence.py` `_archive_same_bytes`：仅对 `strategy_decision / strategy_index_binding` 且处于 `archive_unit_files` 作用域时生效；每切片 rehash 预算 64 MB（`scope['archive_rehash_bytes']`），超出即放弃 → 全量重验。
- 实测依赖规模（2026-12-10 全库口径）：`strategy_index_binding` 608 份 / 19.49 GB，`strategy_decision` 913 份 / 25.64 GB，`archive_source_bytes` 2,566 份 / 26.19 GB，`opaque_evidence_object` 476 份 / 8.88 GB；>10 MB 的不同依赖对象 100 个 / 2.57 GB。

### R2 单一 128 项 LRU 混装昂贵证明与廉价批量证明

- `decision_evidence.py` `_VALIDATIONS`：所有 kind 共享 128 项 LRU（多处 `while len(_VALIDATIONS) > 128: popitem`）。
- 一次 closure 扫描产生数千 `opaque_evidence_object` / `backup_document_references` 条目，把 `strategy_index_binding`、`strategy_decision` 等昂贵语义证明挤出内存；`cached_validation` 未命中时虽可按 key 重读磁盘 receipt，但投影/大对象体仍需重新展开。
- `_BACKUP_MEMORY` 另限 8 份 / 4 MB（仅备份根证明的内存优化）。

### R3 大文档缓存作用域过窄；独立复核侧 receipt 不落盘

- `decision_evidence.py` `read_business_document`：
  - `_DOCUMENTS` 解析体缓存只收 **≤16 MB**（`_MAX_CACHE_BYTES//4`）的文档，总量 64 MB / 128 项；
  - 原始字节缓存 `_ARCHIVE_DOCUMENT_BYTES` 只存在于**单个 original/binding unit** 的 `archive_unit_files` 作用域内，收 (16 MB, 64 MB] 的文档，unit 结束即丢弃；
  - >64 MB 的文档（上限 `_MAX_DOCUMENT_BYTES=128MB`）任何缓存都不收，每次全量读。
- `ledger_closure` 的文档/对象展开不在 `archive_unit_files` 作用域内 → 大文档每个节点重读；`evidence_objects.verify` 对未命中 receipt 的对象做完整 zlib 解压 + 双哈希（stored+raw）。
- **独立复核命名空间隔离**：`_verify_archive` 以 `folder/'evidence'` 为 root 调 `strategy_integrity`；`_validation_key` 含 root，`_save_receipt` 要求 `scope['root'] == root`（scope root 是项目根）→ 复核侧语义 receipt **只存内存、从不落盘**（实测：所有备份 evidence 树下不存在 `data/state/verification` 目录）。跨 invocation 的 14 个切片之间只有进度游标可复用，每个 invocation 的语义/文档读取全冷。这是设计上的独立性保证，**本方案保留该隔离**，只在单 invocation 内做缓存优化。

### R4 市场证据导出跨备份全量重复：批次键漂移 + ctime 击穿（双重原因）

- `market/evidence.py` `evidence_manifest`：repository 级 `_verified_manifests` 缓存，key=(snapshot_ids, observation_ids≤16384)；复用条件是 `_index_stamp`（市场库+WAL）与 `_manifest_stamps` 全部相等。
- **批次键漂移（主因，2026-12-10 实证）**：`_evidence_inventory` 进度模式按位置配对 `snapshot_batches[index]` 与 `observation_batches[index]`（1 snapshot + 256 observations）。四份备份观测总数不同（102,064 / 102,341 / 102,649 / 104,737，嵌套子集），配对整体错位 → 四份 manifest 的批次元组 0 个相同 → **即使没有 ctime 漂移，跨备份缓存也永不命中**。每份备份都对 ≥97% 已验证过的观测源重复 `source()` 全量读取、解析、哈希与 disclosure blob 解压验证。
- **ctime 击穿（次因）**：`_manifest_stamps` 比较完整 stamp（含 ctime_ns）；前一份备份 hardlink 市场源对象后，同键复用（重试/续办场景）也会失效。
- 推论：只放宽 ctime 比较不能消除跨备份重复；必须增加**跨导出调用的已验证源记忆**（C4a），且**不得改变批次构造**——批次结构写入 manifest `market_snapshots`，属于对外产物。

### R5 逐行/逐文件记账与 closure 非 unit 开销

- 每份备份 ≈19k 进度 unit（copy ≈14.5k、member/format/semantic 等），`Progress.unit` 逐项写 `results` dict、逐项 guard；closure 行/文档/对象只 `progress.completed()`，其展开耗时全部落在非 unit 时间。
- 检查点 `_write_checkpoint` / `_bounded` 每次全量遍历 data；分段机制（`backup_progress_segments`）已存在但结果条目仍是逐项 dict。
- 独立复核每次续办都要重放 header/guard、行前缀（复核侧无 `_CAPTURE_ROW_HASHES`，设计如此，250 MB 重哈希 ≈秒级，不是主要成本）。

---

## 4. 优化设计（一套方案，五个组件；不是分阶段路线图）

设计原则：**验证事实只算一次，执行记账按批走**。所有组件共享同一条安全底线——缓存/日志只移动"已被字节级验证过的文件身份"，从不产生、升级或替代语义结论；任何不匹配立即回退今天的全量路径。

### C1 分区验证缓存（对应 R2）

- 位置：`ledger/decision_evidence.py`。
- 将 `_VALIDATIONS` 拆为两个独立有界分区：
  - **语义分区**：`strategy_index_binding`、`strategy_decision`、`plan_decision`、`frozen_plan_header`、`public_plan_summary`、`backup_document_references`。
  - **批量分区**：`opaque_evidence_object`、`archive_source_bytes`。
  - **其余 kind 的归属规则（审查补全）**：`backup_archive_layout_v2` 沿用现有 `_BACKUP_MEMORY` 专属机制（8 份/4MB），不落入上述两分区；`archive_captured_database` 及 reporting 侧动态 kind 归语义分区；**未列举 kind 必须有显式默认分区规则**，不得静默丢弃。
- 分区容量按**实测工作集**定标（审查修正）：独立复核侧 receipt 不落盘，LRU 驱逐即全文重读；一次复核的投影/文档工作集约 3–4k 项，原"1024 项"可能不足。语义分区以项数+字节双预算约束，容量参数化并在验收中按 `cache_hits/full_checks/bytes_read` 调优；批量分区独立上限。
- `cached_validation` / `remember_validation` / `validation_details` 的命中判定逻辑**一字不改**：仍逐项 `_stamp` 核对依赖、仍校验 kind/content_hash/validator、备份根证明仍走 `backup_proofs.current`。
- 实现须同步覆盖 `_VALIDATIONS` 的**全部写入/驱逐点**（cached_validation、remember_validation、_remember_backup_memory、rebind_verified_dependencies 内存回写与末尾裁剪），保持 `_BACKUP_MEMORY` 与分区的联动一致。
- `_DOCUMENTS`、`_DOCUMENT_STAMPS` 机制保持不变。
- 预期收益：单 invocation 内 closure 与语义 unit 不再互相驱逐；深复核 closure 非 unit 时间（14.6 min 的主体）与写入侧 closure 展开显著下降。
- 风险：内存占用上升 → 项数+字节双预算约束，验收测 peak RSS；`scope['touched']` 4096 上限下投影 kind 进入 rebind 优先队列可能挤占候选 → 保持"先用先占"顺序（strategy 阶段先于 closure），验收核对 priority_rebound。

### C2 验证作用域级大文档字节缓存（对应 R3）

- 位置：`ledger/decision_evidence.py`（`archive_unit_files` / `read_business_document`）、`ledger/backup_verification.py`（`Progress.unit` 的 original/binding 包装）。
- 把原始字节缓存从"单 unit 作用域"提升为"**verification_scope 作用域**"的有界 LRU：
  - key = (root, path, file_identity, content_hash)；命中前重新 `_stamp` 核对，身份变化即弃用；
  - 预算默认 256 MB（可配置，硬上限），覆盖 (16 MB, 128 MB] 文档；≤16 MB 文档仍走现有 `_DOCUMENTS` 解析体缓存；
  - `_UNIT_FILES` 的逐 unit 依赖守卫语义不变（`_unit_files` 冲突检测保留）。
- 同一 invocation 内，被多个决策/闭包节点共享的大对象（实测 100 个 >10 MB 对象）只展开一次。
- **不跨 invocation 持久化字节/语义**：独立复核的冷启动隔离（R3）原样保留；跨夜复用仍只走现有 receipt 机制。
- 预期收益：深复核 original 13.3 min、binding 14.5 min 中的重复展开部分，以及写入/复核 closure 的大文档重读。
- 风险：RSS 上升 → 预算硬上限 + 验收内存门；缓存投毒 → key 含完整身份与内容哈希，命中前重 stat，篡改测试覆盖。

### C3 已验证链接迁移日志 + 全覆盖 receipt rebind（对应 R1）

- 位置：`ledger/backup_links.py`（`VerifiedLinkBatch`）、`ledger/backup_checkpoint_links.py`、`ledger/decision_evidence.py`（`rebind_verified_dependencies` / `_archive_same_bytes` / `_REBIND_KINDS`）、`ledger/maintenance.py`（`_backup_locked` 末尾）。
- 新增**派生迁移日志**（derived state，可删除、可重建，不参与备份/恢复契约）：
  - 创建 writer 在每切片末尾、ledger 写锁内，把 `VerifiedLinkBatch` 中已验证的迁移记录（source、old/new 完整 identity、sha256、mode）原子追加到 `data/state/verification/link-journal/` 专用子目录（审查修正：不与扁平 receipt 目录混放，避免污染 `rebind_verified_dependencies.candidates()` 扫描与 receipt 清理；`backup_proofs.candidate_keys` 只扫 `backup-segments/`，互不干扰）；
  - 容量与保留期有界（按运行日滚动、总量上限数十 MB）；读取方以 stamp 守卫读原子替换的文件，容忍并发追加；
  - 崩溃语义：切片创建了链接但未及写日志即中断 → 该批迁移丢失，后续回退冷路径（正确但慢），与今天行为一致；
  - inode 复用风险由"完整 stamp + sha256 + 当前身份==记录 new"三重校验排除（与现有 `rebind` 接受规则一致）。
- **跨切片链式解析（审查补全）**：同一文件一晚可被四份备份连续 hardlink（stamp0→1→2→3→4），单条"当前身份==记录 new"只匹配最后一跳。rebind 须按 inode 做**有界链式归并**：从 receipt 依赖的 old stamp 出发，逐跳要求 sha256 相等、`stamp[:4]` 相等、mode 相等，沿日志追加序走到当前身份；**末跳必须满足现有全部接受规则**（`link_identity(source)==new`、当前身份==new）。链深有界（如 ≤64 跳），任一跳不满足即整体拒绝、回退冷路径。每一跳都曾是 writer 字节哈希+链接后 stat 验证过的迁移，信任级别与现有单跳 `permitted()` 相同，不引入新的信任来源。
- `rebind_verified_dependencies` 改为消费 **当前切片 transitions ∪ 日志（链式归并后）**；接受规则不变；扫描预算保留，但优先处理依赖与日志 inode 相交的 receipt（沿用 `scope['touched']` 优先机制）。
- **把 `backup_document_references` 加入 `_REBIND_KINDS`**：只移动依赖 file_identity，投影 details 原样保留，语义零变化。
- `_archive_same_bytes`：对日志已覆盖的 old→new 迁移，凭日志 witness 直接 rebind（writer 已做过字节哈希+链接后 stat 验证，与现有 `check_sealed_proof.verify_bytes` 使用 `archive_source_bytes` witness 的信任模型完全一致）；**日志未覆盖的变化仍走现有 rehash 路径与 64 MB 预算**。
- 预期收益：后执行语义 unit 的备份成本趋近最先执行者（0.5–26 s 量级），写入侧 ≈20 min 语义重算基本消除；投影 receipt 跨备份保持有效，写入 closure 非 unit 时间同步下降。
- 风险：日志被误信 → 接受规则与今天 `refresh_current`/`rebind` 完全同级，且只动身份不动语义；日志损坏/缺失 → 自动回退冷路径，正确性不变。

### C4 导出重复消除：跨调用已验证源记忆 + 注入式 ctime 容忍（对应 R4）

- 位置：`market/evidence.py`（`source` / `_manifest_stamps` / `evidence_manifest`）、`market/base.py` 与 `market/service.py`（可选参数，向后兼容）、`ledger/maintenance.py`（`_evidence_inventory` 调用方注入）。
- **C4a 跨导出调用的已验证源记忆（主要收益）**：repository 级有界记忆，key=(对象相对路径, 完整 file_identity, sha256)，value=该对象已验证的紧凑描述（files 条目、依赖列表、disclosure blob 验证结果）。`source()` 递归遍历时逐对象命中记忆即跳过重读/重解析/重哈希/重解压；任一对象身份或摘要变化即该对象回退全量。预算有界（项数+字节双上限，按 ~10 万观测源规模设计，验收测 RSS）。批次键是否相同不影响命中。
- **C4b 同键复用的 ctime 容忍（次要收益）**：`_manifest_stamps` 在 `stamp[:4]`（dev/ino/size/mtime）相等、mode 不变、且 ctime 漂移被**调用方注入的已验证迁移记录**（来自 C3 日志，同 sha256）覆盖时接受复用；否则维持全量重哈希。`_index_stamp`（市场库+WAL）检查不变。
- **分层约束（审查修正）**：market 属数据层，**不得读取 ledger 的迁移日志或导入 ledger 模块**（现行 market 无任何 ledger 依赖）。迁移记录由 ledger/application 调用方经 `evidence_manifest(..., verified_transitions=...)` 可选参数注入；缺省为 None 时行为与今天完全一致。
- **产物约束**：批次构造（1 snapshot + 256 observations 的位置配对）与 manifest `market_snapshots` 结构**一字不改**；导出 payload 的组装逻辑不变，只省重复验证。
- 预期收益：同一 invocation 内第 2–4 份备份 export 的重复源验证被记忆吸收（重叠 ≥97.4%），≈6.7 min 量级；实际以 `bytes_read`/计时实测为准。
- 风险：记忆投毒 → key 含完整身份+sha，命中前重 stat；市场文件真实修改 → mtime/size/sha 任一变化即拒绝；跨层污染 → 注入式接口保持 market 无 ledger 依赖；篡改测试覆盖。

### C5 批量进度记账（对应 R5，次要收益，先 profile 后实施）

- 位置：`ledger/backup_verification.py`（`Progress`、`_progress_shape`、`PROGRESS_SCHEMA`）、`ledger/maintenance.py`（`copy_members` 循环）、`ledger/backup_verification.py`（`ledger_closure` 行循环）。
- **收益预估修正（审查）**：实测逐项记账开销为秒级——member 循环 15k 项非 unit 开销 ≈3 s，检查点 ≈1 s/切片 × 36 切片；原"2–4 min"估计缺乏证据。改为**先以 cProfile/分段计时归因**，确认存在分钟级逐项开销再实施；预期收益下调为秒级至 ~1 min。写入/复核非 unit 时间的主体是 closure 展开，由 C1/C2/C3 负责，不是 C5。
- 逻辑 unit 键、守卫、失效规则保持不变，且必须满足以下**既有契约约束（审查补全）**：
  - `invalidate_changed` 按**单个 unit 键**粒度保留/作废结果——批量存储必须可逐键展开，不得整批连坐；
  - `_verify_archive.finish()` 要求 `set(results) == expected_units` 精确相等——批量记录加载后必须还原完整键集；
  - 切片让出语义不变：批内逐项 `before()` 预算检查，paused 时已完成项必须持久化、未完成项可续办；
  - workflow 续办契约不变：`units_this_call > 0`、`units_completed` 单调、`checkpoint_ms` 为 int（`workflow.py` 的 advanced/renew 判定依赖这些字段）。
- `PROGRESS_SCHEMA` 升版时，旧游标按现有 `InvalidProgress` 路径安全作废（冷重建，不影响备份本体）；`PendingCheckpointLinks._load` 的 schema 校验同步。
- 风险：进度格式变化 → 升版+拒绝旧游标是现有机制；部署窗口内无在途切片即可（§6）。

### 组件与成本块的对应关系

| 成本块（12/9） | 主责组件 |
|---|---|
| 写入语义 original+binding 20.2 min | C3（+C1 保持命中） |
| 写入 export 9.0 min | C4a（跨调用源记忆）；C4b 次要 |
| 写入非 unit 21.4 min（closure 展开为主） | C1+C2+C3（投影 rebind），C5 次要 |
| 复核 original 13.3 min / binding 14.5 min | C1+C2 |
| 复核非 unit 14.6 min（closure 展开/行扫描） | C1+C2，C5 次要 |

---

## 5. 明确不做的事

- 不合并/删除/减少四份备份，不改保留策略（30 份）。
- 不把 `capture_seal` 的证明直接当作 `independent_verify` 的结论；复核侧命名空间隔离与冷启动规则保留。
- 不跳过任何阶段、不减少任何校验项、不放宽 `READY` 判定。
- **不改 export 批次构造与 manifest `market_snapshots` 结构**（属对外产物；C4 只省重复验证）。
- 不让 market 数据层导入 ledger 或读取其日志（迁移记录一律调用方注入）。
- 不做多核并行验证（共享缓存/锁/检查点顺序风险大，收益不确定，留待本方案落地后另行评估）。
- 不改 workflow 调度、阶段顺序、预算切片参数。
- 不改 DB 存储格式、不把独立 SQLite 快照改成共享/克隆文件。
- 不改 restore 路径与对外产物 schema。

---

## 6. 验证器治理与部署约束（必须遵守的现有机制）

1. `verification_identity()`（`decision_evidence.py`）对 ≈40 个源文件做字节哈希；**任何对验证器源码的修改都会改变身份，使全部现有 receipt 失效**。
2. `sealed_rules()`（`common/validator_sources.py`，按阶段 AST 规则）与 `creation_rules()`（`ledger/archive_rules.py`，AST+stat）同理：改动会使对应阶段的进度游标按 `retained_progress` 规则部分/全部作废。
3. 项目已有评审等价机制：`ledger/validator_release.py` 的 `EQUIVALENT_VALIDATOR / REVIEWED_LINK_RULES / REVIEWED_SEALED_RULES / LOOKUP_COMPATIBLE_RULES`。本方案各组件若被评审确认"语义等价、仅缓存/身份移动/记账方式变化"，按现有流程登记等价哈希，使既有 receipt 延续；**未经评审登记则接受一个冷启动夜**（首夜全量重验，次夜起体现收益）。
4. `require_current()` 会在运行中检测源码变化并抛 `ReleaseChanged` → **部署只能在无 workflow invocation 在途时进行**（15 分钟 tick 间隙，确认无运行中进程/写锁）。
5. C5 的 `PROGRESS_SCHEMA` 升版会作废在途游标：部署前确认无未完成切片，或接受其冷重建（现有安全路径）。
6. 迁移日志、分区缓存、作用域字节缓存均为派生状态：删除只会变慢，不会改变任何校验结论；不进入 manifest、不进入恢复点。
7. **实施时的文档原位更新义务（审查补全）**：`backup-verification-design.txt`（rebind kinds、链式迁移、缓存分区、导出源记忆契约）与 `data-layout.md`（`link-journal/` 子目录用途、保留与清理规则）必须随实施同步更新；runtime 日志事件字段集、`validation_cache` 结果键集、`verification_progress` 字段集保持不变（数值随优化自然变化）。部署后 `verification_rules_digest` 等派生身份值变化属任何代码变更的正常结果，不是 schema 变更。

---

## 7. 验收与核验方案

### 7.1 单元/篡改测试（扩展现有测试文件）

| 测试文件 | 新增覆盖 |
|---|---|
| `tests/test_backup_cache_rebinding.py` | 日志 rebind 接受/拒绝矩阵：sha 不符、mode 不符、`stamp[:4]` 不符、inode 复用、source 锚点身份变化、日志缺失回退；**多跳链式归并（含四份备份连续 hardlink 场景）、链中一跳被篡改即整体拒绝**；`backup_document_references` 加入 rebind 后 details 不变 |
| `tests/test_backup_verification_resume.py` | 分区缓存下切片续办；语义证明不被批量条目驱逐；游标失效路径不变；**批内 paused 的已完成项持久化与续办** |
| `tests/test_segmented_backup_checkpoint.py` | 批量记账 schema 升版；旧游标安全作废；批内预算让出；**加载后键集与 expected_units 精确一致、invalidate_changed 逐键粒度** |
| `tests/test_backup_streaming_closure.py` | 作用域字节缓存命中/身份失效；closure 结果与冷路径逐字节一致 |
| `tests/test_market_evidence_manifest.py` | **跨调用源记忆命中/身份失效、批次键不同仍命中**；ctime-only 漂移 + 注入式 witness 接受；无 witness / mtime/size/sha 变化拒绝；**缺省参数行为与现行完全一致；market 无 ledger 依赖** |
| `tests/test_backup_checkpoint_links.py`、`tests/test_ledger_backup_objects.py` | 日志原子写入、容量/保留边界、与 `PendingCheckpointLinks` 协同、link-journal 子目录不干扰 receipt 扫描/清理 |
| 新增篡改套件 | 大对象翻转 1 字节必须失败；删除日志必须冷而正确；验证器源码变化必须拒绝旧 receipt；恢复路径逐字节校验不变 |

### 7.2 回归与计时验收

1. 全量跑备份相关测试子集（基线已绿：`test_backup_cache_rebinding + test_market_evidence_manifest` 78 通过；`test_backup_verification_resume + test_segmented_backup_checkpoint + test_backup_streaming_closure` 83 通过）。
2. 隔离回归（审查修正口径）：已封口的 12/8 四份备份做**隔离目录还原 + 现行规则独立复核**（封口备份不可也不需重新 capture）；另在隔离账本副本上执行**完整 capture→seal→独立复核周期**，对照 manifest/delivery/receipt 语义与基线一致，篡改用例全部按预期失败。
3. 生产晚间实测（部署后第 2 夜起），沿用基线口径：
   - `backup.write` / `backup.verify` / `backup.verify_delivery` stage elapsed；
   - `backup.delivery_progress` 的 `unit_active_ms`、`units_completed/reused/this_call`、切片数；
   - scope metrics：`cache_hits / full_checks / bytes_read / archive_semantic_reuses / backup_proof_*`；
   - peak RSS（内存门：相对当前增量 ≤512 MB，超出即回调 C2 预算）。
4. 验收门（全部满足才算通过）：
   - 四份备份全部 READY，独立复核完整执行，审计阶段/恢复点/产物 schema 与基线一致；
   - 篡改套件全绿；
   - 写入 ≤25 min、深复核 ≤20 min（区间目标，实测未达则按 metrics 定位残余成本，不得以削弱校验换时间）；
   - 22:00/22:15 巡检行为不变（仍执行、仍 COMPLETE）。

---

## 8. 方案核验记录（2026-12-10，只读核验）

1. **数据复算**：用 `logs/runtime/2026-12-0{8,9}/` 重新聚合，本文全部耗时数字与回执一致（写入 51.54/69.09；复核 stage 42.47/41.26；capture active 30.18/42.11；verify active 27.87/27.45；切片 22/14）。
2. **锚点核验**：`_VALIDATIONS` 128 LRU、`_BACKUP_MEMORY` 8/4MB、`_DOCUMENTS` ≤16MB/64MB/128、`_MAX_DOCUMENT_BYTES=128MB`、`_ARCHIVE_DOCUMENT_BYTES` 单 unit 作用域、`_CAPTURE_ROW_HASHES` 16384 仅创建侧、`_archive_same_bytes` 64MB/切片、`rebind_verified_dependencies` 4096/64MB 且仅当前切片 transitions、`_REBIND_KINDS` 不含 `backup_document_references`（该 kind 仅定义于 `backup_verification.py:846`）、`_manifest_stamps` 全 stamp 比较、`Progress`/`retained_progress`/`PROGRESS_SCHEMA=1`、`MANUAL_BACKUP_SLICE_SECONDS=120`/`FROZEN_TAIL_SLICE_SECONDS=600`、`validator_release` 等价机制、`require_current` 运行中源码守卫——均逐一在源码中确认。
3. **命名空间隔离实证**：遍历 `data/backups/ledger/*/evidence`，不存在任何 `data/state/verification` 目录 → 复核侧语义 receipt 确不落盘（R3 成立）。
4. **receipt 规模实测**：`data/state/verification/` 72,985 份；各 kind 数量与依赖字节见 §3 R1（>10MB 不同对象 100 个/2.57GB）。
5. **导出重复实证**：12/9 四份备份 export active 134.3/138.2/131.7/137.5 s，同一 invocation 内顺序发生（bd58505f），与 R4 机制吻合。
6. **语义成本与执行时点实证**：12/9 语义 unit 执行最早的 104db/main 为 0.5 s/26.4 s，在它们 hardlink 之后执行的 508/31fb 为 643.9 s/542.8 s，与 R1 机制吻合。
7. **基线测试**：上述两个测试子集 78+83 全部通过（未改任何源码）。
8. **产物影响核查**：本方案仅新增派生状态（迁移日志/缓存分区/作用域缓存）与内部记账格式；`runtime/identity.py` 身份证据只含 `src/**/*.py`、pyproject/uv.lock、launchers、configs/*.toml，本文档（docs/*.md）不影响运行时身份；manifest/delivery/journal/报告 schema 均无改动点。

结论（首轮锚点与数据核验）：方案引用与源码契约、运行回执一致；设计层面的对抗性审查与修订见 §9。

---

## 9. 批判性审查记录（2026-12-10 第二轮，重点：设计缺陷与输出影响）

首轮核验（§8）确认了锚点与数字属实；本轮对**设计本身**做对抗性审查，发现并已修订以下问题：

### F1（关键）C4 原设计无法兑现收益 —— 已重构

- 实证：四份 12/9 备份 manifest 的 `market_snapshots` 批次元组 **0 个完全相同**；观测集合为嵌套子集（102,064 ⊂ 102,341 ⊂ 102,649 ⊂ 104,737，重叠 ≥97.4%）。
- 机制：`_evidence_inventory` 按位置配对 snapshot 块与 256 观测块，观测总数随修订增长 → 批次键整体漂移 → `_verified_manifests` 按精确批次键缓存，**跨备份永不命中，与 ctime 无关**。
- 结论：原 C4（仅放宽 ctime 比较）拿不到声称的 ≈6.7 min。已重构为 **C4a 跨调用已验证源记忆（主）+ C4b 注入式 ctime 容忍（次）**，并明令禁止改批次构造（manifest 产物契约）。

### F2（架构违规）C4 原文让 market 读 ledger 日志 —— 已改为注入式

- 数据层不依赖其他业务层；现行 `market/*.py` 无任何 ledger 导入。原设计让 `market/evidence.py` 读 C3 日志违反分层。
- 修订：迁移记录由 ledger/application 调用方经可选参数 `verified_transitions` 注入；缺省 None 时行为与今天完全一致；`market/base.py` 契约向后兼容。

### F3（设计缺口）C3 跨切片链式迁移未定义 —— 已补全

- 同一文件一晚被四份备份连续 hardlink 产生 stamp0→1→2→3→4；原"当前身份==记录 new"只匹配末跳，早前 receipt 无法 rebind。
- 修订：有界链式归并（逐跳 sha256/`stamp[:4]`/mode 相等，末跳满足全部现有接受规则并锚定 live source）；任一跳不满足整体拒绝。日志移入 `link-journal/` 专用子目录（不污染 receipt 扫描/清理），stamp 守卫并发读，崩溃丢批回退冷路径。

### F4（完备性）C1 分区 kind 覆盖不全、容量欠定标 —— 已补全

- 原清单遗漏 `backup_archive_layout_v2`（`_BACKUP_MEMORY` 专属）、`archive_captured_database` 与 reporting 动态 kind；已补默认归属规则。
- 复核侧 receipt 不落盘 → LRU 驱逐即全文重读；一次复核工作集约 3–4k 项，原 1024 项上限可能不足；改为按实测工作集定标、项数+字节双预算、参数化调优。
- 明确须同步覆盖 `_VALIDATIONS` 全部写入/驱逐点，保持 `_BACKUP_MEMORY` 联动。

### F5（收益高估+约束缺失）C5 —— 已降级并补约束

- 实测逐项记账开销为秒级（member 循环 ≈3 s、检查点 ≈1 s/切片），原"2–4 min"无证据；改为先 profile 归因、预期秒级至 ~1 min。
- 补全硬约束：`invalidate_changed` 逐键粒度、`finish()` 键集精确相等、批内 paused 持久化续办、workflow 续办契约（`units_this_call`/`units_completed`/`checkpoint_ms`）。

### F6（表述精度）—— 已修正

- R4"四份备份的批次内容相同"为未核实断言，实证为假，已按 F1 改写。
- §7.2"对 12/8 四份备份执行 capture+verify 回归"不成立（封口备份不可重新 capture）；改为隔离还原+独立复核，另在隔离账本副本跑完整 capture→seal→复核周期。

### 输出功能影响评估（逐项）

| 输出/契约 | 影响 |
|---|---|
| manifest / capture.json / delivery.json / journal schema | 无变化；export 批次构造明令不改 |
| 报告 / dashboard / 云端发布 | 无变化（报告时刻由计划冻结决定） |
| 四份备份、独立 DB、保留 30 份、恢复点 | 无变化 |
| restore 逐字节校验 | 无变化（`file_hash` 路径不经过新缓存） |
| 金融事实 / 冻结计划 / 政策 | 无接触（全部改动在验证/缓存层） |
| runtime 日志事件字段集、`verification_progress`/`validation_cache` 键集 | 字段不变，数值随优化自然变化 |
| `verification_rules_digest` 等派生身份值 | 部署后变化，属任何代码变更的正常结果，非 schema 变更 |
| 新增磁盘材料 | 仅 `data/state/verification/link-journal/` 派生日志（可删除可重建，不入备份/恢复点），实施时同步更新 data-layout.md |
| 22:00/22:15 巡检、阶段顺序、调度预算 | 无变化 |

### 本轮新增实证

- 批次/观测集合分析：四份 12/9 manifest `market_snapshots` 逐批比对（0 相同批次；观测嵌套子集，重叠 ≥97.4%）。
- `backup_proofs.candidate_keys` 只扫 `backup-segments/` 子目录 → `link-journal/` 目录位置不干扰备份根清理。
- `market/*.py` 无 ledger 导入（分层现状确认）。
- `_VALIDATIONS` kind 全集枚举（含 reporting 侧动态 kind）→ 默认分区规则必要性。

审查结论：修订后的方案消除了 F1–F6；在"输出功能零变更"约束下未发现剩余冲突点。C4a 的收益量级（≈6.7 min）依赖 ≥97.4% 源重叠的实测事实，但仍以部署后 `bytes_read`/计时为验收依据。

---

## 10. 实施记录（2026-12-10 下午）

### 10.1 等价评审结论（§6 治理）

- 实施前验证器身份 `079dc1f0…`，现存 receipt 全部绑定该活身份；`validator_release` 的等价槽是 11/27 历史对（`e8a9638a→4782ed10`），与当前源码不匹配。
- 登记新等价需改写历史常量 `PRIOR_VALIDATOR` 或新增映射并自证约 10 处阶段哈希，超出本轮评审可承担的确证范围。
- **结论：按方案 §6.3 保守路径接受冷启动**。实施后最终身份 `79748ebd…`；旧 receipt/封口证明按既有规则失效并全量重验，正确性不变。实测冷重验已由 14:15 白天 tick 自动开始（12/9 主备份 core/members 完成，strategy 进行中），晚间运行沿用同一续办机制。

### 10.2 代码变更清单（仅验证/缓存层）

| 文件 | 变更 |
|---|---|
| `ledger/decision_evidence.py` | C1：`_VALIDATIONS` 保持单一 OrderedDict，新增分区配额驱逐（语义 2048 项/192MB，批量 512 项/48MB，未列举 kind 默认语义区）；全部 8 处写入/驱逐点改经 `_cache_store/_cache_drop/_trim_validations`，直接操作字典时自动重建计数。C2：`verification_scope` 增加作用域级 raw_cache（256MB，(16MB,128MB] 文档跨 unit 共享，命中前重核 layout）。C3：`_REBIND_KINDS` 加入 `backup_document_references`；`rebind_verified_dependencies` 新增 `journal` 参数与链式归并；`_archive_same_bytes` 增加 witness 路径（链式迁移覆盖时免 rehash，未覆盖保留 64MB 预算原路径）；新增 `_scope_link_journal/_journal_chains/_chain_reaches` |
| `ledger/backup_link_journal.py`（新增） | 派生迁移日志：writer 锁内 append（JSONL、32MB 上限、超限保留最新一半）、stamp 守卫 load、损坏行跳过、缺失即冷回退 |
| `ledger/maintenance.py` | `_backup_locked` 末尾：先 append 日志再携日志 rebind；`_evidence_inventory` 加载日志并经 `verified_transitions` 注入 market 导出（数据层不读 ledger） |
| `market/evidence.py` | C4a：repository 级 `_verified_sources` 源记忆（150k 项上限，key=(路径,stamp[:4])，命中重核完整 stamp/mode，ctime 漂移需注入迁移覆盖）；C4b：`_manifest_stamps` 接受被见证的 ctime-only 漂移；`_transition_match` 归一化 list/tuple stamp |
| `market/base.py`、`market/service.py` | `evidence_manifest` 增加可选 `verified_transitions=None`，缺省行为与原先完全一致 |
| `tests/test_backup_time_optimization.py`（新增） | 11 项机制测试：分区隔离、双批链式 rebind、witness 免预算、日志缺失冷回退、篡改拒绝、歧义分支拒绝、投影 receipt rebind 细节不变、日志损坏回退、跨批次源记忆命中、见证/非见证 ctime 漂移对照、作用域缓存共享与 CAS 篡改拒绝 |

C5 按方案 profile 门**未实施**（实测记账开销秒级，无分钟级证据）。

### 10.3 实施中发现并修复的缺陷

- **list/tuple stamp 类型不一致**：market `_stamp` 返回 tuple，ledger 日志 stamp 为 list；原样比较恒假，C4b 对真实日志永不命中。已在 `_transition_match` 归一化（测试先于生产暴露）。
- 测试侧两处修正：`MarketDataService` 自建 repository（memo 须从 `service.repository` 断言）；>64KB 文档自动 CAS 归档（篡改须作用于存储对象且先 chmod）。

### 10.4 部署与运行观察

- 源码由 launchd 各 tick 自然加载，未重装/重启任何任务；编辑期间保持源码树可导入。
- 一次教训：全量回归运行中追加了一处防御性修改（`raw_cache` 取值改 `.get`），导致在途进程与子进程身份短暂不一致；在途 tick 按 `ReleaseChanged` 设计安全让出，下一 tick 以最终身份续办。此后源码冻结。
- 冷启动实况：14:15 tick 对 12/9 主备份自动发起全量独立重验（封口证明规则失效所致），core 1s、members 10s 完成，strategy 冷核进行中；`check_workflow_capture` 真实备份核验 True，pending 0。
- 真实数据冒烟中的 `BACKUP_PROGRESS_UNAVAILABLE/BUSY` 为与在途复核的正常锁竞争，非缺陷。

### 10.5 验收状态

- 机制测试 11/11 通过；受影响子集（备份/市场/披露/历史重述）290 项通过；稳定树跨进程复跑 143 项通过。
- **全量回归（源码冻结后重跑）：4990 通过 / 0 失败**（713.16 s，`logs/backup-time-optimization-full-tests-2026-12-10.log`）。首轮全量 4890 通过/100 失败，失败全部甄别为套件运行中途一次防御性编辑造成的父/子进程验证器身份不一致（失败用例稳定树单独复跑通过），非实现回归。
- 实施回执：`logs/backup-time-optimization-implementation-2026-12-10.json`。
- 生产计时验收（写入 ≤25 min、深复核 ≤20 min）：按方案 §7.2 于部署后第 2 个晚间起实测，本轮不宣称。12 月 10 日为冷启动夜，后续收益以实际计时为准。

## 11. 12 月 14 日晚间四项优化及验收

同一恢复点逐项比对新旧结果。检查点只记录已完成单元，任何缺失、变更或歧义都不能独立证明业务成功。

| 路径 | 改动 | 验收与回退 |
|---|---|---|
| 已封口复验 | 对决策证据中经审查的一组本地导入统一两种写法。已审核阶段仅按阶段名和完整摘要对应。 | 导入合并与分行结果相同。安装身份仍认原始字节，改别名、改函数或未识别的版本按原规则失效。 |
| 分户报告 | 把市场清单导出与不可变决策、计划证明分开。写入时按已核验的硬链接记录恢复依赖。 | 对照四户输入、报告与审计。链断裂、分叉或末端不符时回到原件散列或全量核验。禁止展示证明授权交易。 |
| 策略与断点 | 严格解析的文档直接按既有 JSON 规范散列。固定数据库快照内按需暂存至多 128 条且原始总量不超过 2 MiB 的政策。文本单元键直接编码。 | 每条决策仍重选目标政策、核对计划和尝试。对照原件、关系、文件守卫和单元键，覆盖预算让行、进程重启、损坏与恢复。 |
| 备份清单 | 行情索引每批查询最多 512 个 ID，逐个按请求顺序解码，保留重复项。使用刚核过的源对象，避免第二次打开。 | 检查完整批次输出、子依赖与附件，缺失或篡改按原契约拒绝。引用投影与策略索引关系只承接精确匹配的旧验证版本。 |

计时按四项分别报告。报告检查点回放不包括行情显示与发布。策略样本和清单导出不能外推为整晚耗时。第 7.2 节的冷写、冷核及整晚门槛继续保留。本次结果见 [12 月 14 日核验回执](../logs/evening-performance-2026-12-14.json)。

### 11.1 12 月 15 日过夜复核

12 月 14 日 22:00:04 至 22:50:12 的任务接续三份历史备份，分别于 22:47:48、22:49:09、22:50:08 通过核验。22:15 时同一进程仍在运行，未另起一轮。12 月 14 日当期登记的三份恢复点在换版前已完成交付核验。两组恢复点分别计数。本轮没有执行四份冷写和完整冷核，不能据此判定第 7.2 节达标。[运行回执](../logs/overnight-verification-2026-12-15.json)
