# 当前实施状态与续接入口

更新日期：**2026-11-19，北京时间**。唯一运行根为当前 `simulate-china-stocks`；[机器入口](../logs/project-current-state.json)记录同一状态与发生时证据。现行方案、源码、配置和入口均原位维护；历史金融原件、恢复点、封口验收是有效证据，不是旧运行版本。

**11 月 19 日业务调度三项优化已部署。** 在上一轮自然结束后切换，原业务 LaunchAgent 已用新源码运行至 COMPLETE。首轮冷校验发现备份续办日志拒绝两项计时，修复后核对原备份与真实运行。正式 8 个模块的摘要与隔离候选一致，部署后 62 项回归通过。原备份校验为 READY，正式复核轮实测 346.5 秒、主进程峰值 258.5 MiB。隔离三组对照的整轮总耗时下降 13.96%，常规轮峰值中位数下降 65.44%，日终最大峰值下降 10.05%；生产日终效果待自然日终轮验证。[部署回执](../logs/workflow-settlement-2026-11-19-deployment.json) · [隔离验收](../logs/workflow-settlement-2026-11-19-acceptance.json) · [实施方案](strategy-performance-design.txt)。

**11 月 19 日日间运行。** 三户账务与最终估值均已连续至 11 月 18 日。13:20 结束的业务轮为 COMPLETE，数据阶段新增请求 0 次。本机上传记录最近一次成功在 09:45，属于当日 09:00 发布槽。详见[只读核对回执](../logs/project-review-2026-11-19.json)。

本次公开提交前的全量回归覆盖 3,805 项。沙箱内 3,766 项通过，涉及 macOS 进程身份与 Swift 缓存的 39 项在宿主环境复验通过。公开副本另有 22 项针对性测试通过。[验证记录](../logs/project-review-2026-11-19.json)。

本次整理清除了 257 个可再生缓存及 Finder 元数据文件，合计 6,181,860 个逻辑字节。两个核心启动器分别由独立任务按路径调用，均予保留。[清理清单与回执](../logs/project-cleanup-2026-11-19.json)。

## 当前能力与运行规则


| 层 | 已具备并完成相应验收的能力 | 唯一详细契约 |
|---|---|---|
| 数据 `market` | D01—D20、SD01；候选池、日历、行情、权益、指数、增量恢复、按用途读取、证据与自定义窗口。SC分类修正和受控重建已完成；真实冲突与来源缺项按用途隔离 | [数据清单](data-layer-backlog.md)、[操作与API](first-preparation.md) |
| 账本 `ledger` | L01—L24、LX01—LX05、SL01—SL04；同一21表schema4，独立账户、资金持仓、权益税、连续日结、权威政策/决策、备份与恢复 | [账本方案](ledger-design.txt) |
| 规则执行 `execution` | 盘前完整验证、开盘价参考撮合、冻结证据贯通、原单恢复；纯计算与显式freeze/settle分开 | [执行方案](execution-design.txt) |
| 策略 `strategies/application` | S1、S1-LT、LLM-Daily独立inspect/evaluate/plan/publish/recover/audit；五交易日父任务、模型持久尝试和审计 | [策略方案](strategy-design.txt) |
| 独立模型 `models` | 可替换兼容接口、配置、SM01脱敏与安全审计；真实连接与策略调用分别留证 | [模型说明](model-layer.md) |
| 流程/调度 `application/scheduler` | WF整日编排、月末换池、恢复、锁、预算、journal；CR连续日结及复用；CW日历触发 | [工作流](workflow-design.txt) |
| 展示 `reporting` | 首页及交易看板；中文状态、计划/成交/行情、历史个股损益随日期切换、含费均价/批次、完整买卖/清仓汇总、CSV及独立审计 | [界面方案](interface-design.txt) |
| 独立发布 `publishing`（本机附加层） | 两页必要静态包，Mac09:00/21:00推送、漏槽只补最近一次、同槽去重、失败保旧；Ubuntu纯静态Web | [发布方案](publishing-schedule-design.txt) |
| 关机提示 `readiness/desktop` | ER只读D/N判定、有效证明/写入边界、原生菜单栏及登录项；不调用模型或采集 | [关机就绪](evening-readiness-design.txt) |
| 存储/运行记录 | SG紧凑索引、CAS证据、受控迁移清理；RO分调用阶段/资源/异常堆栈、归档与受保护留存 | [存储治理](storage-runtime-governance-design.txt)、[运行观测](runtime-observability-design.txt) |

S1、S1-LT、LLM三个正式账户均沿用既有激活、唯一注资、政策、成交、持仓和审计；不需要因整理或补办重开账户。仅LLM每日最多5个买卖代码；两个规则策略无此截断，其余现金、持仓席位、目标及交易规则继续约束。S1-LT在相同评分之外采用保留排名和减仓阈值，特定日期与S1产生相同订单是允许的。

原三个任务现行使用每小时**00/15/30/45分**的`StartCalendarInterval`并保留`RunAtLoad`，业务额外18:10。17:00（含）—19:00（不含）跳过自动业务；19:00后续办到期工作。睡眠跨过定时点后唤醒合并检查一次，不回放错过的tick；短睡未跨点或仅解锁不保证立即启动。同Label在途进程继续原轮，不并行或强杀，结束后等后续正常刻度。`next_check_at`是计划时点，不是准点保证。

晚间依次处理到期数据、旧到新账务及原冻结订单、最终日结，再冻结下一真实交易日计划；目标日09:00截止后不能补造历史策略。已经冻结的计划不会重新规划，已有计划可以延后结算。合法空计划有效；缺数据按用途等待，不使无关股票/账户全部停止。每日默认20交易日/3600秒阶段预算、来源冷却和模型首次硬截止保持。

菜单栏绿灯要求三户D日账务与最终估值连续、N合法计划已冻结、必要义务无未决、无相关财务写入；不依赖首页/云端上传，也不保证订单必然成交。它是额外一个轻量只读常驻显示进程，与原三个按次任务独立。

## 历史业务运行与验收边界（按发生日）

**11月10日16:03:40—16:43:09**，原业务任务的首轮自然调用为COMPLETE、退出0，耗时39分29秒，无事件丢失、预算未耗尽。数据阶段112.99秒，8次来源请求均成功；report.render为1327.48秒（约22分7秒），backup.write为811.71秒（约13分32秒），外层日报与备份合计占整轮90.42%。三户plan阶段恢复既有11月10日冻结计划，合计23.03秒；9次workflow.recovery另合计48.56秒，未调用模型或生成未来11月11日新计划。新备份只读公开核验一次为READY，包含3270个证据文件。16:55:56安装状态复核：原业务/首页任务空闲且最近退出0，原三任务及菜单栏均安装、加载、启用并与配置匹配；该快照不代替读取时的实时状态。

该轮是本次验证器更新后的首次自然调用，阶段耗时按实测单列；日志没有内部冷核计数，不能把全部报告耗时归因为冷核。它验证当前部署及既有业务恢复，不替代今晚未来新计划的同输入前后对照。完整记录见[自然调用](../logs/workflow-performance-2026-11-10-natural-run.json)与[保护核验](../logs/workflow-performance-2026-11-10-final-protection.json)。原3264个编码证据文件、约1.94GB逐个SHA保持，新增政策和自然采集另按发生时记录。

此前CW的隔离launchd探针证明运行中不并发、退出后不补跑已错过刻度；未因此宣称本机物理睡眠/重启实测。ER菜单可见及内容由用户确认，TH/SI01浏览器验收仍以各日期回执的操作人和范围为准，本轮没有增加浏览器或云端验收。云端继续使用本机附加发布层与Ubuntu纯静态页面；实际连接配置仅留本机。账户金额、成交、覆盖和页面新鲜度应读取对应现行报告或公开查询，历史计数不作为今日快照。

## 尚未解决的事项

1. **LLM等待输入记录的跨轮安全复用**：仍需逐值证明输入语义相同；本次同轮账单复核缓存不等于可跳过新WAITING_INPUT记录。
2. **新备份的历史证据闭包、解析及哈希成本**：已共用流式扫描，但创建仍是完整一致快照的原子步骤；增量闭包及跨轮创建尚未实施，恢复证据和留存数量保持。
3. **单个大型原件和首次报告重建成本**：已有备份的冷核已可持久续办，完整性检查不删减；正式样本单进程冷核峰RSS仍约4.62GiB，单原件原子单元和报告首次重建仍有优化空间。
4. **真实采集网络等待**：本次减少本地重复原件读取；连接/会话复用仍需分段测量，不改变原请求、重试、冷却、18:10新鲜度与晚到修订规则。

5. **生产日终资源实测**：11 月 19 日日间已验证备份续办和工作流完成。三项优化的日终降幅来自隔离对照，仍待自然日终轮观测。
6. **小规格云端与年容量**：本轮没有实施数据库压缩、行情schema迁移或一年20GB改造；不能以热读64MiB替代冷核/新备份的资源要求。

真实来源冲突、未披露税基及其他缺证仍按用途隔离或等待。11月9日晚20:30三户已冻结但整轮PARTIAL的历史事实保留在[晚间诊断](../logs/workflow-night-2026-11-10-review.json)，不能把PARTIAL直接解释成无交易计划。

## 命令与资料入口


命令1 `prepare-data` 用于首次/月末选池；命令2 `data-sync` 用于日常补缺。月末顺序为D旧池命令2 → 命令1 → 明确新池代码补缺，新池下一交易日生效。已有合格历史复用，不因本轮整理重新下载。

[README](../README.md)集中保留环境、账户、数据、工作流、策略、账本、模型、日志、发布和受控维护命令。只读查询包括doctor/status、workflow-inspect、scheduler-status、dashboard-service-status、dashboard-sync-status及shutdown-status；`workflow-run`即使不下载也可能写账务/调用策略，不能用于只读核查。维护安装/上传不隐式改变账户政策或重新激活。

## 分层依赖关系


图示本机完整环境；发布与云端部署只留本机，公开Git不包含这些附加实现。箭头从使用方指向能力提供方。现行workflow组织这些公开调用，是否实际运行由激活状态、开关和就绪条件决定。

```mermaid
flowchart TB
    F["流程：策略与执行子流程具备，整日编排已实现并验收通过"]
    S["策略：三策略独立规划/发布/恢复已实现"]
    E["执行：核心与SX01已验收"]
    R["展示：SI01开发与浏览器验收完成"]
    H["运行首页：独立只读监控与15分钟刷新"]
    K["macOS菜单栏：30秒只读关机指示"]
    Q["晚间就绪判定：D最终账务＋N合法冻结＋写入边界"]
    P["Mac独立发布层：两页包与09:00/21:00推送"]
    W["Ubuntu静态Web：已部署并验收"]
    L["账本：核心及SL01—SL04全部已验收"]
    D["数据：D01—D20及SD01已验收"]
    M["模型：连接与SM01已验收"]
    F --> S
    F --> E
    F --> R
    F --> L
    F --> D
    S --> L
    S --> D
    S -->|策略应用提交意图校验与封存| E
    S -->|仅LLM策略| M
    E --> L
    E --> D
    R --> L
    R --> D
    L --> D
    H -->|只读journal与进程状态| F
    H -->|有界监控字段| L
    H -->|日历| D
    K -->|小JSON，不调用模型| Q
    Q -->|同一事务有界事实＋既有证明| L
    Q -->|有界真实日历| D
    Q -->|只读当前阶段和锁归属| F
    P -->|运行首页快照| H
    P -->|交易展示页面与CSV| R
    W -->|只接收两页静态展示包| P
```

执行层接收策略意图或账本冻结计划，不直接重新调用策略；撮合只计算结果，账本是账户事实的唯一写入方。数据层不依赖其他业务层，账本不反向导入策略/执行/模型实现。


## 当前入口与封口证据

- [本文件](implementation-status.md)：当前能力、已核范围与未解决事项；[机器状态](../logs/project-current-state.json)是可更新派生快照。
- [总架构](architecture.txt)及各层附件：唯一现行契约；[目录说明](data-layout.md)定义文件用途、保护及整理规则。
- [建设决策与验收索引](architecture-change-log.md)：按日期定位完整回执。封口JSON、金融原件和审计证据不改写成今天；它们是追溯/恢复资料，不是另一套运行方案。
- 修改已被历史SHA引用的当前文件前，保存原字节到`data/normalized/project-audit-evidence/<sha>.evidence`；通过audit_archive解析raw/压缩wrapper，不能覆盖既有wrapper或猜测其内容。
- 只执行当前改动所需验证并保存实际范围；文档整理不重复全项目测试，不把测试数量累计混成最新一次结果。安装状态、业务完成和浏览器验收分别记录。

| 能力/事项 | 最新相关封口入口 | 范围 |
|---|---|---|
| 11 月 19 日三项调度优化 | [部署回执](../logs/workflow-settlement-2026-11-19-deployment.json) | 市场读取、结算内存与备份续办日志已在日间生产核验 |
| 11 月 13 日备份核验 | [最终验收](../logs/backup-performance-2026-11-13-final-acceptance.json) | 原备份完成冷核与持久证明，已恢复业务任务 |
| WP三项耗时优化与全项目整理 | [11月10日验收](../logs/workflow-performance-2026-11-10-final-acceptance.json)、[性能报告](../logs/workflow-performance-2026-11-10-performance-report.html) | WP01—WP16逐项核对，3641唯一测试通过；自然运行、保护、文档与清理分别留证 |
| SP新计划与冻结恢复 | [11月9日验收](../logs/strategy-performance-2026-11-09-final-acceptance.json) | 404唯一测试、同参数未来维护及首轮实际运行；首次冷核与热路分开 |
| 晚间耗时诊断 | [11月10日报告](../logs/workflow-night-2026-11-10-report.html)、[11月3日至9日报告](../logs/workflow-performance-2026-11-09-report.html) | 仅对应观察窗口的日志事实，不作为改后整晚收益 |
| 模型连接维护 | [11月6日脱敏回执](../logs/model-connection-maintenance-2026-11-06.json) | 当次公开配置与冻结输入一致，JSON连接约2.75秒；不推断服务端模型完全相同 |
| CI平台契约及公开Git | [平台契约验收](../logs/github-ci-repair-2026-11-05-final-acceptance.json)、[11月10日审查](../logs/git-push-2026-11-10-review.json)、[11月10日发布回执](../logs/git-push-2026-11-10-receipt.json) | 本机性能维护与公开Git发布分别验收；提交、远端及CI状态按发布回执记录 |
| LP独立发布与Git边界 | [11月5日验收](../logs/local-publishing-boundary-2026-11-05-final-acceptance.json) | 发布层及全部专用程序/配置本机保留；双安装状态核验、任务匹配；未提交/推送 |
| GP公开仓库准备（先前范围） | [11月5日验收](../logs/git-push-preflight-2026-11-05-final-acceptance.json) | 实际候选内容与忽略边界、65项必要验证、公开说明脱敏；未提交/推送，业务不变 |
| DO目录归纳与清理 | [11月5日验收](../logs/directory-consolidation-2026-11-05-final-acceptance.json)、[文档核验](../logs/directory-consolidation-2026-11-05-documentation-validation.json) | DO阶段78项根路径可撤销移除，后续精确清除另记；315项程序/配置身份保护，282条文档引用检查及3处定点修正；不重复业务测试 |
| CW日历触发 | [11月5日验收](../logs/calendar-wake-2026-11-05-final-acceptance.json) | 148项必要测试、三个任务重装及首轮实际结果；无物理睡眠测试 |
| ER关机指示 | [11月4日验收](../logs/evening-readiness-2026-11-04-final-acceptance.json) | 156项最新唯一节点；用户原生菜单确认 |
| TH历史损益/成本/交易历史 | [11月4日验收](../logs/trading-history-2026-11-04-final-acceptance.json) | 270项必要验证、本机/云端更新及明确浏览器范围 |
| TU交易页 | [11月4日验收](../logs/trading-dashboard-2026-11-04-final-acceptance.json) | 中文与重点信息布局、只读损益投影 |
| CR连续日结/复用 | [11月3日验收](../logs/continuity-repair-2026-11-03-final-acceptance.json) | 同义日结、权益适用性、跨轮及备份复用；537唯一节点 |
| SG存储治理 | [11月3日验收](../logs/storage-governance-2026-11-03-final-acceptance.json) | schema4迁移、证据保真、监督恢复和受控清理；性能未决另列 |
| 真实晚间业务 | [11月3日闭环](../logs/evening-acceptance-2026-11-03-final-acceptance.json) | 当日数据/无计划日结及次日计划；业务完成不等于全部性能完成 |
| 发布、任务命名、运行观测 | [日期索引](architecture-change-log.md) | 各次配置、安装、上传、UI和日志范围独立保留 |
| 三策略/WF/正式启用 | [三策略](../logs/strategy-implementation-2026-11-01-final-acceptance.json)、[WF](../logs/workflow-implementation-2026-11-01-final-acceptance.json)、[正式启用](../logs/production-start-2026-11-01-final-receipt.json) | 建设验收、生产激活与真实周期分别记录 |
| 数据/账本/执行及早期UI | [分层决策索引](architecture-change-log.md) | 原日期逐项矩阵、真实采集、迁移和浏览器证据 |
