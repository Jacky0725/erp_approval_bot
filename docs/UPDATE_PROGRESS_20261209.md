# 2026-12-09 当前进展

## 空瓶豁免与多组分混合物逐组分核验链路修复（代码与专项回归完成，未重启服务）

- 根因定位（清单 `SJ202612090004` / 批次 `20261209_152328_89b21636` 3 条未审批）：序号 13 `Cycloheximide(空瓶)` 已命中 `BUS-NOR-EMPTY-BOTTLE-001` 但未接入 `workbuddy_name_policy` 豁免路径，被 `model_not_searched` 拦截；序号 50/51 两条 `酚氯仿` 为苯酚-氯仿混合液，模型将来源写在 `rule_facts` 且顶层 `source_url`/`verified_cas` 为空，下游证据追踪与规则判定均为单实体假设，触发 `untraced_search_evidence`。
- 空瓶/非试剂容器豁免：`src/workbuddy_name_policy.py` 新增 `CONTAINER_RULE_IDS`（`BUS-NOR-EMPTY-BOTTLE-001`、`BUS-NOR-NONREAGENT-CONTAINER-001`），在 `name_rule_decision()` 中衔接 `RuleEngine._explicit_non_reagent_container_rule()`，空瓶覆盖不再要求核验原盛装物；含内容物声明、带有效 CAS 的通用容器及规则停用时仍不豁免。同步更新 `src/workbuddy_identity.py` 提示词。
- 多组分混合物逐组分核验与规则汇总：
  - `src/workbuddy_sources.py` 新增 `bind_mixture_components()` 并接入 `bind_identity()`，支持显式 `components` 或按 `rule_facts[].entity_cas` 归组（2-6 个独立有效 CAS），要求每个组分均绑定到实际 `source_records` 单 CAS 回执，否则整体不通过。
  - `src/workbuddy_identity.py` 与 `src/workbuddy_evidence.py` 支持 `source_ref="mixture_components"` 的结构校验、逐组分来源回执追踪与留存截断检测；拒绝已有 ERP 有效 CAS 或本地唯一身份走多组分路径。
  - `src/workbuddy_decision.py` 新增 `_classify_mixture()`，对每个组分独立抽取原文/危险代码并执行 `RuleEngine.classify()`，按 `engine.priority` 汇总最终类别并在 `rule_decisions.json` 记录 `component_decisions`；同步更新提示词。
  - `src/reagent_memory.py` 对 `mixture_components` 清空单 CAS，避免写入单个组分 CAS。
- 验证结果：
  - 内存中以真实批次 `20261209_152328_89b21636` 原始数据验证 3 条记录：`Cycloheximide(空瓶)` → `普通类`（`rule_engine`），两条 `酚氯仿` → `刺激性`（`rule_engine`，`mixture_components`，`BUS-IRR-PHENOL-001`），`identity_result_issue` 均为空。
  - 7 个 WorkBuddy 专项测试文件（`test_workbuddy_name_policy.py`、`test_workbuddy_decision.py`、`test_workbuddy_evidence.py`、`test_workbuddy_identity.py`、`test_workbuddy_sources.py`、`test_workbuddy_bridge.py`、`test_workbuddy_headless.py`）运行 240 passed、1 failed（新增用例断言 `missing_evidence` 实际返回更准确的 `untraced_search_evidence`）；修正断言后重跑 `test_workbuddy_name_policy.py` + `test_workbuddy_decision.py` 30 passed（52.17s），期间未改业务源码。`git diff --check` 通过。
- 边界与后续：未修改历史批次文件、未触发真实 ERP 写入、未重启常驻服务、未提交发布；常驻服务需后续受控重启后生效，且未运行全仓 1500+ 用例与真实 ERP 端到端。

## 用户授权存储清理（已完成，不改业务源码）

- 初始盘点：data约1537.55 MiB、dist约6414.65 MiB、.codex_tmp约1156.33 MiB。最大冗余来自旧打包中间文件，并非当前运行日志；历史发布包、数据库备份与恢复证据不按大小删除。
- 先预览再执行固定白名单：删除12个旧构建/缓存目录、1987个文件，共2725.41 MiB；含旧installer-stage、PyInstaller/安装器/updater工作目录、旧隔离安装构建及测试快照、旧快捷方式smoke和ruff缓存。路径均解析并确认在工作区，拒绝reparse、Git跟踪文件、活跃进程引用或最近7天修改的目录。
- 13个超过14天且未占用的普通日志压缩为 data/logs/archive/closed_logs_20261209_125237.zip；原26.471 MiB，归档0.456 MiB，所有条目长度及SHA-256校验后才移除原件。完整runs日志、失败/复核日志、活跃日志、WorkBuddy批次及会话、历史结果不删除。
- 合计释放2.687 GiB。保留dist/archive、dist/releases、dist/test-install、构建依赖环境、当前程序/浏览器、outputs发布验证环境及业务备份。检测到outputs/performance下仍有独立环境进程，未触碰；近期Python/pytest缓存保留。
- 清理前后 data/reagent_memory.sqlite、data/review_queue.xlsx SHA-256一致。/api/health通过、PID未改变；/api/status仍为空闲且无待核对WorkBuddy。未重启服务、触发审批/通知、改配置或发布；不需要业务测试替代文件完整性验证。
- 清单：data/reports/storage_cleanup/20261209_125220_026_preview.json、20261209_125238_301_applied.json。临时执行脚本在.codex_tmp/storage_cleanup_20261209.ps1，默认仅预览，不作为新的自动清理功能。原有config/settings.yaml的12行本地变更保留。

## V1.0.4 提交与发布（已完成）

- 用户授权 commit、push、更新 Release 和进度文件；本轮不重启服务、不发起审批、ERP 写入、模型调用、业务消息或历史清理。
- 起始本地/远端 main 均为 68fad8b，旧稳定版 v1.0.3；当前变更按新版本 1.0.4 发布，不替换旧标签/产物。本机 evidence_repair 超时与聊天角色偏好保持本地，不上传 .env、业务数据库或会话。
- 发布内容：此前整改、基础库整单匹配优先、名称策略、证据公平留存、通知实时分组、毒性组合规则停用、存储/复核队列优化和维护 UI。新安装安全默认值不变，运行数据不清理、不迁移生产数据库。
- CI/Release 改用新增 requirements-dev-lock.txt，运行安装仍使用 requirements-lock.txt；不升级所保留依赖，不把开发机全局环境作为发布环境。
- 验证已完成：导出固定发布快照，在既有独立锁定环境编译和全量测试，再执行 GitHub Windows 构建、资产哈希、Defender 和安装生命周期验收。真实 ERP 端到端及用户机器完整矩阵不由这些离线测试替代。
- 本地发布快照：pip check、编译通过；1533 passed、431 subtests passed、1 deselected（真实 ERP）、1 条已有依赖弃用提示，366.96 秒。24 个模拟页面/尺寸场景及浅深主题检查通过。
- 首轮 GitHub 分支 CI 48231016434：测试通过，末尾 pip check 失败；Runner 预装 pipx 1.19.2 要求 packaging>=26.3，与项目固定 packaging 26.2 冲突。独立环境本地 pip check 通过，未升级/删包或放宽检查；CI/后续发布工作流改为独立 .ci-venv，再用同一精确锁文件验证。当前标签仍为 c040027，不覆盖标签或产物；应用源码不变，仅主分支工作流修复。
- 提交与验收：发布代码/标签 v1.0.4 为 c040027，工作流隔离修复为 1e204d6。分支 CI 48231998007 成功（含全量测试与 pip check）；发布作业 48231016637 成功（含测试、构建、哈希、Defender 和冻结安装生命周期）。
- GitHub 最新稳定版已更新为 V1.0.4：https://github.com/Jacky0725/erp_approval_bot/releases/tag/v1.0.4 。共 7 个文件：Setup、核心包、浏览器包、清单及 3 份体积报告；清单版本 1.0.4、通道 stable、浏览器 revision 1223，核心 ZIP 90,711,743 字节、Setup 118,918,299 字节。历史 Release 保留，新产物未混用旧浏览器清单。
- 边界与后续：本轮只完成源码/文档推送和发布，未重启现有服务、触发审批、发送业务通知或执行历史清理；上方独立清理任务记录不属于本次发布操作。生产端到端及完整用户机器矩阵未在本轮执行。回退旧代码前，先以本版恢复未完成队列检查点为 Excel。

## Web UI 优化后用户授权重启（已完成）

- 用户明确要求重启。重启前确认PID 42520、任务空闲、无待核对WorkBuddy，使用现有CSRF保护的 /api/restart 受控重启，未强杀进程。
- 新PID 42688，/api/health正常、版本1.0.3、项目目录一致；/api/status确认任务空闲、钉钉客户端运行、新增 web_maintenance_controls_available=true。设置页返回200，新后端控制入口已加载，浏览器刷新后可用。
- 本次未触发审批、真实ERP写入、配置保存、清理或性能诊断。上文“尚未重启启用”为优化交付时状态，以本段为准。

## Web UI 策略与维护入口优化（代码及专项验收完成，尚未重启启用）

- 用户要求优化缺少的 Web 控制入口。基础设置“审批与定时”新增第二意见生成方式、运行期间生成和无规则结论自动采用开关；“维护与迁移”新增日志归档大小、清理候选预览和快速存储测试。当前配置回显、旧表单字段缺失保护及非法输入写前校验完整；未实际保存运行配置或改变现有策略。
- 新增 web_maintenance.py 隔离字段规范化、有效配置回显及固定20条模拟诊断；快测仅临时目录、无ERP/模型调用，不对全局sqlite/pandas/stdout做补丁。接口与审批共用启动互斥锁，运行/退出期间拒绝，重复测试互斥，health仍可用；清理接口只读、参数有界、最多返回50个候选，无删除入口。
- 配置保存同步已有环境覆盖键，避免页面显示已保存但旧环境变量仍覆盖；加密配置迁移白名单同步新增叶字段，保留类型/范围校验和安全变更提示。日志大小后续任务使用，不冒充在线重配现有日志句柄。
- 新增后端能力标记：旧进程若读取新模板/静态文件，新控件禁用并提示空闲时重启刷新，不提交未受支持字段；避免旧服务静默忽略新配置。总览新增“停止/重启控制”直达运行页锚点，保留原按钮ID及停止/钉钉流程。
- 修复设置折叠按钮此前缺少实际隐藏样式；无效字段自动切换到所在设置分组并展开，避免隐藏字段无法定位。保留设计tokens和桌面/窄屏表格内滚动，不更换布局框架。
- 基线专项126 passed；最终相关专项153 passed、1既有Starlette/httpx提示。实际Chromium 1280/390验证设置回显/提交、非法输入、预览与空结果、路径转义、快测结果、运行中禁用、旧后端保护、无横向溢出和无脚本错误。截图/清单位于 outputs/ui/maintenance_20261209/。完整离线回归为1532 passed、1 failed、1 deselected、431 subtests passed；唯一失败为旧Node隔离测试未注入新增页面状态变量。已补齐测试环境初始化，保留原断言，修复后包含该用例的153项专项全部通过；业务源码与全量回归启动时一致。未再次执行完整回归，因此不宣称全量最终全绿。git diff --check通过（仅既有换行提示）。
- 本轮未重启常驻服务、未调用真实ERP、未发送通知、未修改生产配置/规则/数据库、未清理历史文件、未提交发布。常驻服务需要后续受控重启才能完整启用新后端入口；不把本轮隔离UI验收当作已在线生效。

## 用户授权重启本机服务（已完成）

- 重启前读取最新 20261208 进展，确认目标服务目录为 D:\codex\reagent-approval-bot，PID 11284，任务 running=false、pending_workbuddy=false，受控重启可用。
- 读取管理页面 CSRF，通过现有 /api/restart 正常重启，未强杀进程或修改配置。新 PID 42520，/api/health 返回 ok=true、版本1.0.3、项目目录一致。
- 重启后 /api/status 确认任务空闲、无待核对 WorkBuddy，钉钉客户端 running=true。当前工作区代码重新加载，包含上一阶段性能维护改动；这是服务重启验收，不是新增真实 ERP 业务验收。
- 本次未触发审批、ERP 写入、建库、整单通过或通知；未清理历史数据、临时验证目录、安装依赖、提交或发布。20261208 中“常驻服务未重启”为当时阶段状态，以本段为准。
