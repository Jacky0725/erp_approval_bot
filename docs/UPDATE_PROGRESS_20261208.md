# 2026-12-08 当前进展

## 性能与维护阶段 B7（代码及干净环境验收完成，未重启常驻服务）

- 用户授权执行性能维护并测试；保持分类、写入、复核及钉钉任意群成员直接启动策略。本轮未改规则、配置、钉钉/任务权限代码或业务数据库，未调用真实 ERP、通知、重启、提交或发布。
- reagent_memory.py 将 schema 初始化合入操作自身短连接，按进程/路径、文件身份和 schema_version 缓存；保留 WAL、15 秒 busy_timeout、外键和短连接关闭。覆盖失败初始化、数据库替换/变更、并发冷启动，不共享跨线程连接。
- review_queue.py 统一批处理；approval_flow.py 的保存失败/低置信分支同批一次发布 Excel。新增 review_queue_storage.py 负责增量 fsync 检查点、进程/文件锁、强退恢复、幂等发布、外部修改保护与备用文件恢复；管理页可恢复未完成检查点。原始 Excel 格式、列与去重/复核决策保持，不接入第二套 SQLite 真相。
- 20/100/500 条合成基准输出摘要六组完全一致。500 条队列 Excel 写 500→1、读 998→0（从空工作簿开始），约430.035→58.797秒，约7.31倍；记忆连接1000→500、重复DDL4000→0。单轮记忆耗时有负载噪声，另三组交替配对中位数10.271→8.196秒（约降20.2%），六次摘要一致；均不是ERP/模型端到端性能承诺。
- audit_logger.py 默认10 MiB仅归档、不删除日志，保持逐条关闭Windows句柄；新增 storage_maintenance.py/preview_storage_retention.py 只读预览90天和至少十份备份保留候选，807项约654MiB，实际清理历史业务材料为零。保留21个已跟踪历史参考文档及迁移/审计工具，未擅自删除或修改Git索引。
- 从已安装元数据及 extras/markers 生成精确依赖闭包：运行107→58项、开发/打包69项；与旧锁相比保留包版本变化为零。新增 requirements-dev-lock.txt 和 lock_dependencies.py；Windows源码安装/打包入口采用运行锁。独立环境按原锁pytest9.1.0验收，未修改全局环境（全局pytest8.4.2与清单>=9的既有不一致未用降低约束掩盖）。
- 修改前专项202 passed；实现中相关169 passed；最终存储/队列/审批专项139 passed。干净环境首轮1511 passed/1 failed，原因是在运行期间更新检查点格式导致父进程旧实现与子进程新格式不一致；没有放宽断言，冻结最终代码重跑：1513 passed、431 subtests passed、1 deselected（真实ERP erp_smoke）、1既有依赖警告，357.75秒。pip check、编译、diff检查通过；精简环境PyInstaller存储探针打包运行ok/frozen=true，不等同完整产品安装包发布。
- 证据：docs/PERFORMANCE_MAINTENANCE_20261208.md；outputs/performance/maintenance_20261208/ 下before.json、after.json、memory_paired.json、dependencies.json、verification_manifest.json、clean_tests_final.log和package_probe_final.log。本轮临时venv/构建/探针二进制目录删除被自动审批审核拦截，仅返回 blocked by policy、无具体原因，未换方式重试；临时目录仍保留，报告和修改前源码基线也保留。
- 兼容/回退：新增量检查点先由本版恢复成Excel再回退旧代码；外部编辑冲突保留两份数据并报告，不覆盖。常驻服务未重启；后续独立worker可能读取磁盘新源码，不能把本轮离线通过当作真实ERP验收。

## 用户授权重启本机服务（已完成）

- 重启前核对 /api/health 的项目目录为 D:\codex\reagent-approval-bot，任务 running=false、pending_workbuddy=false，且受控重启可用。读取管理界面 CSRF 后通过现有 /api/restart 正常重启，未强杀进程。
- PID 31472 → 11284；新进程 /api/health 返回 ok=true、版本 1.0.3、目录一致。/api/status 确认任务仍空闲、无待核对 WorkBuddy，钉钉客户端 running=true；旧进程已退出。
- 新服务对 Host:testserver 的只读 health 请求返回 403，确认本轮安全修复已加载。当前工作区代码一并加载，包含首批整改与随后药品/生物材料名称规则衔接及通知修复；不将此重启描述为新增线上审批验收。
- 本次未执行 ERP 匹配/分类保存/建库/整单通过、发送通知、修订数据库、修改配置、提交或发布安装包。此前各段“未重启/未部署”为对应阶段历史状态，以本段服务状态为准。

## 药品/生物材料名称规则与核验衔接（已修复，两条真实重跑完成）

- 用户授权修复肉汤琼脂、过期胰岛素被 model_not_searched 拦截及通知口径问题，随后受控重跑这两条。保留此前工作区所有整改和规则修改，本轮未改规则 Excel、默认链路或整单提交设置。
- 新增 src/workbuddy_name_policy.py：只允许明确列入许可集合且在本批规则快照中启用的药品/生物材料名称规则；由程序按 ERP 原名重新匹配，不信任模型给出的规则 ID。缺失/无效 CAS 可使用；有效 ERP CAS 保留独立核验路径。未知名称、未命中/停用规则、版本不符及更高优先级危险依据不获得该豁免。
- WorkBuddy 预判、证据补全、正式分类和 ERP 写入前核验共用该策略。审计使用 input_only + local_name_rule/name_rule，明确仅确认业务类别而非唯一分子身份，verified_name/verified_cas 均为空。原普通类证据门槛对其他记录保持；V1 规则引擎未改动。成功同步的类别可按原名进入可复用记忆，不保存模型/无效 CAS。
- 通知保留 ERP 回查分组，回查 pending 时同时保留原失败原因，证据未查询/未追溯不再误归名称错误。新增本次批次待处理统计；人工复核页面队列单独列出。仍有待处理项、状态无法核实、库维护未完成时不再用任务成功标题混同审批全部完成。未实际发送通知。
- 验证：首轮 105 passed/1 failed，新增测试把“某种培养基”错误当作身份必须唯一；按现有产品族规则，将反例改为明确“未知培养基”，不新增该类人工门禁。最终相关回归 238 passed（115.49 秒），另新增模拟 ERP 写入及成功后记忆复用测试 1 passed。Python 编译及 git diff --check 通过（仅既有换行提示）。未将其他会话的全量回归结果混作本轮结果。
- 受控原批次 20261208_143906_0bfb3908；稳定 ID 696898（SJ202612080006 序号8 肉汤琼脂）、696887（SJ202612080005 序号4 过期胰岛素）。重跑子批次 20261208_151824_e305c788：2 saved、0 review，无证据补查；正式规则分别 BUS-NOR-BIO-CULTURE-001、BUS-NOR-DRUG-KW-ENDOCRINE-001，均普通类，ERP 试剂库 created_verified。
- 执行回执 data/logs/runs/20261208_151819_492806_workbuddy_controlled_review.json：原 state 审计不变，已自动备份记忆库；controlled_scope 审计 outside_changes=[]。15:19 按稳定 ID 双次独立回读均为普通类；记忆库 ID 51071/51070 均 reusable=1、conflict=0、need_manual_review=0、CAS 为空。
- outputs/replays/name_rules_two_20261208_verification.json：两清单分别17/7条，空类别均为0，父状态仍 wait；本次只保存类别及建库，未提交整单通过。未重启常驻服务、未提交推送；此次新 worker 已实际使用修复，常驻通知模块需后续正常重启加载，不能宣称通知已在线生效。

## 审查整改首批：不新增人工复核门禁（代码及全量离线回归完成，未部署）

- 最新授权：先修复不会增加人工量的问题；钉钉保持任意群成员直接启动、不需要启动确认码。本轮未修改 dingtalk_stream_bot.py、task_control.py 或运行配置；启动、停止原有流程不变。此前整改方案 D3 收紧建议已标记被最新授权替代。
- 解析与分类：保护剧毒/拒收匹配不被叠氮特殊排序覆盖；酸后置浓度/等级不再当酸盐；名称清洗保留位次数字、逗号和化学数字；WorkBuddy 已核验来源标题参与名称绑定；记忆类别别名按 ERP 规范比较，减少伪冲突。不改规则 Excel 或毒理阈值，保留当天停用的 H301/H311/H331 组合规则。
- 流程可靠性：API 双次回读成功后继续已选择的 generate_library；缺行保留建库未完成状态，不伪报成功。收尾截图/DOM/结构诊断失败不覆盖已成功回调结果，不重新执行业务；密码回读及 Playwright fill/type 异常不输出密码。无头进程从 PID 登记到等待的异常路径回收所属进程；整单通过后最多十次一秒轮询并要求两次稳定确认，不重发提交。
- 本地安全与响应：删除 Host=testserver 的 CSRF/Origin 和运行/更新票据豁免；测试改用正常本地来源与真实票据流程，不增加 UI/钉钉交互步骤。下载端与产物列表共用类型/备份排除策略，阻止 YAML/数据库及备份文件下载。模型列表、LLM 建议和安装更新的同步调用移至线程池；故障注入验证工作期间 health 仍可响应。日志在原文分段后转义高亮，来源链接仅允许 HTTP/HTTPS。
- 验证：修改前相关专项 404 passed。首轮新回归暴露位次逗号仍被清洗、临时库测试遗漏必填时间字段，已修正并针对复测 17 passed。联合回归一轮 545 passed/2 failed，两处旧测试假设叠氮优先覆盖剧毒；按既有拒收优先语义调整，保留通用叠氮命中/规则 ID/置信度断言。后续专项 293 passed；最终全量 python -m pytest -q --tb=short：1485 passed、1 deselected（默认排除真实 ERP erp_smoke）、1 warning（既有 Starlette/httpx 弃用提示），226.10 秒。Chromium 桌面/窄屏 DOM、链接协议和控制台验证通过；Python 编译、git diff --check 通过（既有换行提示）。
- 暂缓可能增加核对量的门禁与策略：LLM、未知类、同名不同 CAS、不等式毒理边界、混合物、旧批次摘要强制和不确定写入新增暂停。未修订历史记忆、ERP 数据或批次快照；未调用真实 ERP、发送通知、重启服务、提交推送或发布。代码通过不等于生产版本已更新。

## 停用急性毒性第3类代码组合映射（用户已批准，规则及离线验证完成）

- 用户确认停用 H301/H311/H331 同时出现即归高毒类的组合映射。config/rules_structured.xlsx 的 rules!I108（BUS-TOX-ACUTE-CAT3-001，enabled）由 true 改为 false，保留规则内容便于审计和回退；逐格比对确认只有该值变化，单元格样式不变。H 代码证据记录、其他毒性阈值及 H330 判据保留。
- 更新结构化规则测试，覆盖仅三个代码转未命中复核、氘代甲醇含 H225 归易燃液体、经口 LD50 100/20/4 mg/kg 分别归刺激性/高毒类/剧毒品、H330 仍归高毒类，以及腹腔/皮下注射数据不得冒充经口/经皮数据。rule_engine.py 仅将过时注释示例改为 H330，保留该文件此前已有毒理解析修改。
- 验证：修改前 structured_rules + rule_engine_toxicity 基线 87 passed；修改后 structured_rules/toxicity/v1_memory_reuse/workbuddy_decision 联合首轮 106 passed、1 failed（未命中结果不提供 matched_rule_ids，测试直接索引导致 KeyError）；修正该断言读取方式后，完整 structured_rules 81 passed，其他三个模块此前均通过。git diff --check 通过（既有换行提示）；规则表 HTML 检查无 ### 溢出标记。
- 未重启服务、未修改历史记忆、ERP 基础库、已分类记录或既有批次规则快照，未提交或推送。新加载本规则表的判定不再采用组合映射；旧内存引擎、批次快照、记忆复用和 ERP 整单匹配仍可能沿用旧类别，不应把离线验证视为在线结果已更新。工作区其他已有修改保持原样。

## 钉钉历史问题通知修正（已验证并重载本机 Web UI）

- 用户授权修复通知并在空闲时重启。dingtalk_notifier.py 统一将 ERP 回查用于分类异常及试剂库异常：回查 list_approved 的记录不再列入问题；已分类但入库尚未确认的条目独立列为“试剂库维护待确认（不计入未审批）”；query_error/not_visible/identity_changed 单列无法核实，不伪报成功或确定未审批。原批次决策与业务数据不改写。
- 新增 tests/test_notification_reconciliation.py，覆盖已通过清单的 review/failed/saved+library 三种旧状态、回查失败、已保存但实时为空、缺少观察数据及维护分组。通知、回查、Web runner 与安全专项共 116 passed、1 个既有依赖提示。未跑全量，业务审批和写入逻辑本轮未修改。
- 12:43–12:44 使用与通知相同的配置及环境加载，独立只读回查两个旧批次共30条：全部 erp_classified，三张父清单接口状态仍为 wait，不能认定整单已通过。当前通知构建得到9条已分类历史异常、21条独立库维护项，不再把30条混算未审批。初次独立检查未加载登录环境，产生query_error观察，随后正确加载环境成功回查并覆盖，不掩盖失败观察。
- 已确认 API status 显示任务空闲、无待核对 WorkBuddy，再经受保护 /api/restart 正常重启；PID 35148 → 31472，/api/health 及 /api/status 验证通过，版本1.0.3，重启后仍空闲且无待核对操作。本轮未调用发送通知、审批保存、生成试剂库或最终通过接口；未提交或发布。

## 证据留存公平分配与九条受控重跑（已完成，真实 ERP 分类写入已核验）

- 新发现根因：20261208_112555_7450b84e 的原始/来源正文分别耗尽整批 80,000 字符额度，后查试剂仅保留网址；一轮修复未产生新网页工具回执，故四条被判 untraced_search_evidence。普通重启审批同时保留旧失败项，不自动重新投递旧五条。
- workbuddy_evidence.web_trace 改为对全部查询公平分配固定额度，并在各查询内对来源公平分配；小回执剩余额度归还，保留原有总额度及 Read/凭据排除约束。增加 retention_truncated/original_text_length，修复提示要求缺失正文时取得真实新回执；evidence_retention_truncated 与无实际搜索依据区分。旧协议也不得仅凭截断条目的 URL 认定核验成功。单页 12,000 字符截断同样标明。
- 用户授权范围仅原五条及新增四条：通过现有 rerun_workbuddy_reviews.py --apply 串行受控重判。两次执行前自动备份记忆库，均校验稳定 ID、当前为空及活跃任务互斥；原 state.json 审计哈希保持不变，controlled_scope 两份审计 outside_changes 均为空。
- 子批次 20261208_115840_2c230ddd：5 saved / 0 review。二甲基亚砜和苏丹红 IV 普通类；吡啶硼烷高毒类；两条二甲基硫醚硼烷为强反应（项目类别强反应性）。
- 子批次 20261208_120058_35627812：4 saved / 0 review。赤藓醇普通类、曙红 Y 水溶液溴碘类、依克多因普通类、硝酸汞一水拒收类。四次网页查询保留 20 个来源条目，无空来源事件。
- 12:03 按九个稳定 ID 双次只读回查 ERP 一致，九条均已分类；记忆库各有 reusable=1、conflict=0、need_manual_review=0 的成功记录。三张清单 SJ202612070005/0006/0008 分别 96/26/67 条，空类别均为 0；parent_state 仍为 wait。workbuddy.headless.auto_pass_enabled=false，受控入口原有行为不提交整单，未更改配置或擅自启用最终通过。
- 验证：专项 165 passed（1 个既有依赖警告），桥接/提交保护/毒理 161 passed；最终截断标记加固后来源与证据 39 passed。新增回归覆盖 20 次查询后段留存、事件内来源分配、额度封顶、截断与查询故障区分；git diff --check 与 Python 编译通过。
- 证据：data/logs/runs/20261208_115836_418232_workbuddy_controlled_review.json、20261208_120054_972074_workbuddy_controlled_review.json；outputs/replays/nine_rerun_20261208_verification.json。未重启常驻服务、未提交推送、未发送通知、未修改规则 Excel；常驻进程要使用新代码仍需后续正常重启。

## 五条未审批记录的来源绑定与名称清洗修复（已实现，离线验证完成，未部署）

- 范围：修复 SJ202612070006 的 696711/696712/696713 与 SJ202612070005 的 696600/696607 暴露的通用缺陷；保留本文件下述 ERP 整单匹配优先策略，不恢复基础库类别与规则比对。
- 名称检索支持剥离 ACS/AR/GR 等等级及配套纯度后缀，保留 ERP 原名、浓度、水合态和剂型；复用已核验本地身份。名称片段、搜索关键词及其他产品的溶剂用途不能冒充实体确认依据。
- 新增 workbuddy_sources.py：将真实搜索回执拆成逐条来源，绑定 source_id/实际 URL/实体 CAS，逐段校验连续引文及原文偏移；从已绑定原文提取 H/R 代码与数值。禁止把整次搜索文本分配给每个网址，不假定 URL 变体天然等价；不同配方的数值不串用。
- 保留一次修复预算与未知/不可用边界；修复前原始模型输出和修复回复分别留档，详情附实际采纳/拒绝的证据摘要。判定继续使用原规则与优先级，无规则结论时才用既有模型补充；未修改规则 Excel。
- 修复毒理数值解析的千分位截断及相邻 LD50 给药途径串用：14,500/40,000 不再被解析为 500/0；未改变业务阈值或类别优先级。
- 离线脚本 scripts/replay_workbuddy_source_fixes.py 使用冻结批次原始回执与规则，输出 outputs/replays/source_fixes_20261208.json：5/5 通过，依次为高毒类、强反应性、强反应性、普通类、普通类。原批次所有文件哈希不变，ERP/记忆库写入及模型调用均为 0。
- 验证：全量 tests 为 1427 passed、1 deselected、1 warning（既有 Starlette/httpx 提示）；后续局部加固最终专项回归 118 passed、1 warning，59.03 秒；最终离线回放仍为 5/5。Python 编译与 git diff --check 通过（仅既有换行提示）。
- 未执行：真实 ERP 重跑/写入、历史记忆修订、服务重启、提交推送或发布；现有配置及其他会话未提交修改保留。真实在线模型和 ERP 端到端仍待受控验收，不能将离线回放视为已审批。

## 整单匹配优先与未知身份处理（用户已批准，代码及自动化验证完成，未部署）

- 当前有效口径：WorkBuddy 每张待审批清单在首次分批判定前执行一次 ERP 整单一键匹配，直接采用 ERP 基础库类别；不再查询基础库以比较项目规则，不因名称异常、基础库规则冲突或既有人工复核项跳过匹配。仅剩余空白项进入模型和本地规则流程。
- 保留边界：dry-run 不写；非待审批清单不匹配；已确认完成的匹配不重发，同单明细 ID 集合变化也不重发；未确认的匹配请求仍暂停核对，不以行变化绕过。已存在类别被匹配修改仍按原接口校验报异常。受控的历史单条重判入口继续不执行整单匹配。
- 删除过时的 cached_rule_conflicts 比对函数。匹配检查点增加开始/完成时间及剩余空白数，已有检查点兼容读取。
- 名称缺失、残缺或无法确认身份/组成允许未知类；V1 明确缺失名称直接生成未知建议，不触发搜索或自动记忆。WorkBuddy 已有身份协议保留未知类路径，但 structured status=unavailable 不能借未知类豁免写入；直接转人工复核，不追加证据查询。非法回复及接口/回读故障继续阻断，不转换为未知类。
- WorkBuddy 自动未知类结果保留批次审计，不自动开放可复用身份记忆，不把输入 CAS 作为已核验身份索引。历史数据库不批量改写；其他类别原有同步成功后开放及冲突保护不变。最终通过策略未修改。
- 关键文件：src/workbuddy_bridge.py、src/workbuddy_decision.py、src/workbuddy_identity.py、src/workbuddy_evidence.py、src/reagent_memory.py、src/approval_flow.py。README 与 WorkBuddy 固定指令同步。
- 测试业务依据：原“发现库冲突/历史复核必须跳过匹配”断言被新授权替代，改为校验基础库匹配优先、无规则比对和单次调用；保留中断恢复、身份绑定、写后回读及防重复投递断言。
- 验证：首轮全量 1404 passed、1 failed（旧历史复核测试禁止匹配，与新口径冲突）；更新该模拟后，包含防重行变化、V1 缺名称、未知类不可复用等专项 171 passed。最终全量 1408 passed、1 deselected、1 warning，460.35 秒；git diff --check 通过（仅现有 LF/CRLF 提示）。模拟测试不代表真实 ERP 验收。
- 未执行：真实 ERP 匹配/保存/最终通过、历史批次重新判定、模型调用、服务重启、Git 提交推送或安装包发布。用户已有 config/settings.yaml 修改保留，未改动。
