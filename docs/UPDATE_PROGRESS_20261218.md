# 2026-12-18 WorkBuddy 真实链路回归

已完成隔离测试。基线为 2c2adb1a 加当前工作区修改，未提交、部署或重启。测试未连接 ERP，未写业务库。

- 从 12 月 17 日首次复核 15 条、待处理 4 条抽样，均无 CAS。匿名合成一批，按项目配置调用 headless，未导入历史答案和同单已保存明细。执行耗时 429.39 秒，15 次 WebSearch、1 次 WebFetch。三羧乙基膦三行只送一次，共送 17 项，生成并读回 19 行。
- 本地预检通过 17 行。0018-6、0010-377 返回普通类但缺少独立依据，仍须复核。历史保存记录 13 条中 9 条类别一致（含上述两条），另 6 条仅与历史离线回放比较，全部一致。
- 4 条差异均通过本地预检。0010-280、369 本次均为易燃液体，历史分别为刺激性、异味。0012-233、280 本次分别为普通类、异味，历史均为未知类。前两项需结合原单和规则优先级复核，后两项需核对候选身份范围。未修改任何判定。
- 明细见本机 .codex_tmp/wb_smoke_20261218_070753/comparison.csv。未验证定时触发、真实同单校验、ERP 保存及整单审批。

## 第二轮与证据回放

- 同一组 19 行，补入 0010-177 已保存类别作为同单 280 的参考。无头模式兼容 input_only 的两种组合写法，严格模式及来源、身份字段限制保留。提示要求核对更高优先级及候选范围。预览提示同单快照冲突，写入仍核对最新明细。
- 实际投递 17 项，WebSearch 23 次，551.23 秒（首轮 429.39 秒）。19 行返回，18 行预检通过，15 行与历史对照同类。0010-280 模型判刺激性，程序因证据不足转复核。查询次数增加，未证实提速。
- 后续修复仅在本地验证。按实际投递数分配网页留存上限，单项 8000 字符，整批最低 8 万、最高 24 万，原始输出和来源正文分别限额。保留 R14 后明确描述遇水剧烈反应的原文，无文字时不补写。
- 从第二轮原始输出恢复 0010-280 被截断的同一条来源，核对 URL、正文前缀、原长度后重新绑定，其他来源仍用原截取内容。规则复算 0010-280 刺激性、0009-302 强反应性。新隔离批次导出、读回和预检 19 行通过。17 行同类，其中保存对照 11/13、历史离线对照 6/6。0010-301 易燃类、0012-233 普通类均来自候选同类推断，历史均为未知类，未核实唯一身份或更改业务数据。
- 对照表 .codex_tmp/wb_smoke_20261218_075438/rounds.csv。未进行第三次模型投递。没有修改正式规则表、重启或提交。
- 最终全量离线回归 1732 通过，1 项真实 ERP 测试按配置排除，1 个 Starlette 弃用警告。客户端检测浏览器测试已适配桌面设置折叠状态，保留原断言。git diff --check 通过。

## Web UI 深色精密驾驶舱重构
- 新增只读缓存接口 `GET /api/cockpit_metrics`（`src/web_runner.py` / `src/web_app.py`），基于 `reagent_memory.sqlite`、`approval_summary`、`review_queue_summary` 聚合累计判定/复用、今日增量、高可信可复用率、近 7 日审批与复核趋势及物化特性分类分布，零外部 CDN 依赖。
- 升级 `src/static/dashboard.css`、`src/templates/layout.html`、`src/templates/partials/overview.html`、`src/templates/partials/suggestions.html` 与新增 `src/static/js/cockpit.js`：默认深色精密微毛玻璃驾驶舱（支持一键切换浅色晨光白瓷，零 FOUC）、4 格 Bento KPI 卡、近 7 日 SVG 趋势图与分类环图、5 步实时流水线追踪器、审批建议快速搜索/类别药丸筛选及 `@starting-style` 悬浮毛玻璃证据抽屉，严格兼容 CSP `style-src 'self'` 并完整保留既有表单字段与 `#wbManual` 等 DOM ID。
- 回归验证：Web 相关 `pytest` 130 项全部通过；Playwright 无头浏览器实测深色桌面（1440×900）、浅色桌面、审批建议页与移动端（390×844）零控制台/CSP 报错、零横向溢出，截图复查通过。未提交、未重启正式服务。

## Web UI v2.0（Obsidian Cryo-Glass）彻底重构落地
- 新建干净的 `src/static/cryo-glass.css` 替换旧样式层：采用 4 点体积环境光晕 + `3.2%` SVG 晶粒微噪点层 + 方向性 1px 镜面渐变高光边框（`mask-composite: exclude`）+ 可变字体 `Noto Sans SC` / `Cascadia Mono` 字阶，独立调校深色黑曜石与浅色晨光白瓷双主题，表格层保持高不透明度实体表面（60fps 滚动），严格满足 CSP `style-src 'self'`。
- 重构 `src/templates/layout.html` 为 5 模块悬浮圆角毛玻璃导航轨（总览驾驶舱 / 任务作业台 / 核验中心 / 试剂知识库 / 运维与设置）+ 原生 `<dialog>` `Ctrl+K` 全局命令与 `/api/memory` 实时检索面板；保留全部旧路由、既有 4 个设置 Tab 名称与全部表单字段/DOM ID。
- 升级 `overview.html`、`run.html`、`logs.html`、`suggestions.html`、`review.html`、`settings.html`、`artifacts.html` 与 `src/static/js/cockpit.js`：核验中心统一 3 段毛玻璃切换栏，任务作业台内嵌实时日志终端，流水线节点改用几何居中内联 SVG 勾线，趋势图升级平滑发光贝塞尔曲线与峰值悬浮提示。
- 最终验收：Web 相关 `pytest` 130 项全绿（含 `test_web_maintenance_browser.py`）；Playwright 2x 实测 8 个视口（深/浅驾驶舱、任务作业台、核验中心、试剂知识库、运维设置、1280×720 笔记本、390×844 移动端）及 `Ctrl+K` 真实检索全部通过，零控制台/CSP 报错、零横向溢出，实拍截图复查通过。未提交、未重启正式服务。

## SJ202612180003 第 31 号复核

- WorkBuddy 在身份核验 JSON 的空 source_url 与 searched=false 之间多写一个空字符串。仅在 input_only 且结构明确时自动去除，原始回执保留，记录 identity_json_empty_token_removed 并走原校验。无新增联网请求。
- 原批次 20261218_123049_01121c51 的回执和规则摘要核对通过，重算为常规碱。经用户确认使用单条复核保存，ERP 回读通过，47 行身份、分类和清单状态比对仅第 31 行分类变化。批次 completed，清单仍 wait，未生成试剂库或提交整单。
- WorkBuddy 证据、桥接、无头和判定回归 254 项通过，1 个 Starlette 弃用警告。未重启服务、提交或推送。

## 任务作业台、试剂知识库精修与全站 UI 复盘
- 修复 `/settings` 4 分菜单切换与 `/artifacts` 文件资源管理器（网格/列表视图 + 站内截图灯箱预览）；隐藏 `/memory` 表格内冗余 `.memory-hidden-field` 文本框；将 `/run` 改为方案 A v2 紧凑对齐排版（左右双栏实测 `776.16px` 完全齐平、全宽实时日志流置于控制区与待核对表之间）。
- 回归与实拍验收：`pytest` 专项 8 项通过；Playwright 全站 8 路由（1440×900）及移动端（390×844）零控制台/CSP 报错、零横向溢出。


## 任务作业台底部双模块折叠与全站细节精修（方案 1 / 选项 A）
- `/run` 底部双模块折叠升级（`src/templates/partials/run.html`、`src/static/js/cockpit.js`、`src/static/dashboard.js`、`src/static/cryo-glass.css`）：
  - 将「实时运行日志流」改造成原生 `<details id="runLiveLogDetails">`，默认收起并记忆 `localStorage` 偏好；折叠栏内透出最新一行日志摘要、`刷新`（不误触折叠）、`全屏日志` 跳转与 `展开/收起` 切换；空闲且收起时停止 6 秒后台轮询，任务进入运行态时自动展开并拉取输出。
  - 将下方无名状态模块正式命名为「任务状态与待核对记录」（`<details id="runControlFooterDetails">`），折叠栏直接展示任务 ID、控制状态、当前操作与待核对数量徽标；待核对为 0 条时默认收起，大于 0 条时自动展开并高亮琥珀色提醒，防止漏看阻塞重启的任务。
- 全站 4 项细节同步优化：
  - `/logs`（`cryo-glass.css`）：补齐行号列分隔线与 `error / warn / stage / highlight` 语义高亮，顶部 `.log-tools` 收敛为单行（实测 36px，无折行）。
  - `/review`（`review.html`、`dashboard.js`）：移除下方重复的快捷键提示，为顶部「WorkBuddy 分类复核」分段标签补充动态待复核计数徽标（`#wbTabCount`）并支持点击直达展开。
  - `/memory`（`cryo-glass.css`）：收敛「记录状态」勾选框与「保存更改」为单行对齐（实测 30px），「删除 / 编辑」按钮横向并排（纵坐标偏差 0px）。
  - `/run` 顶栏（`layout.html`）：在任务作业台页面隐藏冗余的 `+ 发起批次审批` CTA 按钮。
- 回归与实拍验收：`git diff --check src/templates/ src/static/` 通过；`python -m pytest tests/test_web_maintenance_browser.py tests/test_workbuddy_discovery.py tests/test_dashboard_requests.py -q` 8 项通过；Playwright 实测 `/run`（收起/展开）、`/logs`、`/review`、`/memory` 与移动端（390×844）零控制台/CSP 报错、零横向溢出，截图核验通过。

## 试剂知识库编辑弹窗（`#memoryRecordDialog`）Cryo-Glass 重设计
- 修复全局 `<dialog>` 模态框在 `@layer layout` 下因 `position: relative` 覆盖导致未居中与背景遮罩对比度问题：补充 `dialog:modal { position: fixed; inset: 0; margin: auto; }` 与 `light-dark(...)` 磨砂遮罩（`src/static/cryo-glass.css`）。
- 重设计 `#memoryRecordDialog`（`src/templates/partials/memory.html`、`src/static/dashboard.js`、`src/static/cryo-glass.css`）：
  - 统一纳入 Cryo-Glass / Frosted Porcelain 双主题毛玻璃与镜面高光边框体系，支持点击遮罩关闭与右上角图标关闭按钮（保留 `#closeMemoryRecord`）。
  - 顶部新增当前编辑记录摘要卡（展示试剂名称、物化类别徽标与 `#ID` 胶囊），表单升级为双列网格 + 等宽字体备注框 + 可折叠「高级信息」+ 底部「取消 / 保存当前记录」操作栏；移动端（390×844）自动收敛为单列并保证底部操作按钮完整可见。
- 回归与实拍验收：`git diff --check` 通过，`pytest` 专项 8 项通过；Playwright 实测浅色、深色与移动端（390×844）均水平/垂直居中（偏差 `0px`）、零横向溢出，截图目视核验通过（仅存在离线环境下后台 `/api/update/check` 返回 500 的既有网络探测提示，与知识库弹窗无关）。

## 知识库分类复核（15:05）
- 复核不可复用 54 条及用户授权的同名记录 56742。对照备份，仅 55 行发生变化，15 行分类更新，40 行仍为未知类。全库 14072 行可复用，冲突和待复核均为零。身份库双向差集为零。未修改 ERP 或正式判定规则。
- 56282 和 56742 按 Fluorochem F062235 的 SDS（3582-05-6，EUH014）更正为强反应性，排除 333-27-7。历史 ERP 另有普通类记录，未同步更改。
- 仅本批未知类按原名精确复用分类，不复用身份。新增 CAS、规格或配方信息时跳过。V1 知识库查询已验证，WorkBuddy 保留独立判定流程。未重启或部署。
- 备份 data/reagent_memory.before_memory_review_20261218_150502.sqlite，明细及审计 data/logs/runs/memory_review_20261218_150502/。副本试写、正式写后副本回放通过，269 项回归通过，git diff --check 通过。未提交。

## CodeBuddy CLI 全局模型切换与 `#wbManual` 收口（A + B 方案）
- 方案 B（`#wbManual` 回归修复与视觉收口）：
  - 修复 `src/static/dashboard.js` 中 `updateManualStatus?.(status)` 在隔离切片测试中触发 `ReferenceError` 的问题（改为 `typeof updateManualStatus === "function"` 守卫）。
  - 为 `src/workbuddy_manual.py` 读取 `manual_erp_observations.json` 增加损坏容错（`try/except (OSError, ValueError)` + `isinstance(..., dict)` 校验）。
  - 完善 `#wbUnchecked`、`#wbHint`、`#wbMessage`、`#wbTable` 表头吸顶样式（`src/static/cryo-glass.css`）、`#wbSave` 主按钮层级（`src/templates/partials/review.html`）及 `not_visible` 提示文案（`src/web_app.py`）。
- 方案 A（Web UI 切换本机 CodeBuddy CLI 全局模型，零侵入审批主链路）：
  - `src/workbuddy_headless.py` 新增 `codebuddy_settings_path`、`parse_codebuddy_supported_models`、`list_codebuddy_supported_models`（按 CLI 脚本 mtime 缓存 `--help` 模型列表）、`read_codebuddy_global_model`（仅读 `"model"`，不触碰/不返回 `env` 凭据）与 `write_codebuddy_global_model`（校验模型名 + 损坏 JSON 拒绝覆写 + 临时文件原子替换仅更新 `"model"`）。
  - `src/web_app.py` 新增 `GET /api/settings/codebuddy_global_model` 与 `POST /api/settings/codebuddy_global_model`（CSRF 校验 + 任务运行中 409 拦截）。
  - `src/templates/partials/settings.html`、`src/static/js/cockpit.js`、`src/static/cryo-glass.css` 新增「CodeBuddy CLI 全局模型」卡片，支持下拉选择、手动输入与项目级 `headless_override` 覆盖提示。
- 回归与实拍验收：`git diff --check` 通过；`pytest tests/test_workbuddy_headless.py tests/test_workbuddy_bridge.py tests/test_workbuddy_discovery.py tests/test_dashboard_requests.py tests/test_web_maintenance_browser.py -q` **180 项全绿**；Playwright 实测 `/settings` 与 `/review#wbManual` 桌面（1440×900）及移动端（390×844）零控制台/CSP 报错、零横向溢出，截图目视核验通过。

## CodeBuddy 模型下拉全量拉取修复与两轮连续复核
- 修复 `src/workbuddy_headless.py` 中 `list_codebuddy_supported_models` 的 `subprocess` 超时阈值：实测本机 `codebuddy --help` 冷启动耗时约 `10.22s`，原 `8s` 超时会截断导致返回空列表；调整为 `25s` 并支持 `force_refresh=True`（`GET /api/settings/codebuddy_global_model?refresh=true`）。
- 升级「WorkBuddy / CodeBuddy 投递配置 → 无头模型（可选）」（`src/templates/partials/settings.html`、`src/static/js/cockpit.js`）：同步替换为 `<select id="workbuddyHeadlessModelSelect">`（保留 `name="workbuddy_headless_model"`），自动填充「沿用 CodeBuddy 全局默认模型」+ 本机 CLI 全量 18 个可选模型，并为全局模型卡片增加「刷新列表」按钮。
- 两轮连续复核结果：
  - 第 1 轮（核心审批 + Web 回归）：`git diff --check` 通过；`pytest tests/test_workbuddy_headless.py tests/test_workbuddy_bridge.py tests/test_workbuddy_decision.py tests/test_workbuddy_evidence.py tests/test_workbuddy_discovery.py tests/test_dashboard_requests.py tests/test_web_maintenance_browser.py tests/test_scheduler.py -q` **283 项全绿**。
  - 第 2 轮（Playwright 桌面 1440×900 与移动端 390×844 端到端实测）：两个模型下拉框均实测加载全部 18 个 CodeBuddy CLI 模型（共 19 项），刷新按钮正常；`/settings`、`/run`、`/review#wbManual`、`/memory`、`/logs` 零控制台/CSP 报错、零横向溢出，截图目视核验通过。

## WorkBuddy 分类复核队列

- 核验中心按 ERP 最近回查结果分别展示待处理、待核实和已申请复判数量。主动刷新只读批量查询，结果单独保存至 data/workbuddy/manual_erp_observations.json，不改原批次、ERP 或审批主流程。已审批、已有分类不进入待办。同清单已通过且明细名称变化的原状态保留。
- 操作栏置顶，支持同批勾选、输入原因并登记下次复判。任务运行时可只读刷新，不能提交。保留写入票据、明细核验等保护。旧服务接口返回缺少回查信息时提示更新。
- 18:16 回查 36 条。原 23 条均对应已审批清单，其中 5 条名称变化。新版接口核实 13 条待处理（SJ202612180004、0005、0007、0008 分别为 3、3、1、6 条），没有提交复判或分类。旧控制台进程仍返回 36 条，重启需用户授权。
- 专项回归通过。隔离浏览器 1440、1280 和 390 宽度实测勾选、禁用、复判申请、刷新、失败恢复及切换主题，无页面横向溢出和控制台错误。测试脚本同步当前内联 SVG、五项导航、新版静态资源与深色默认主题。
- 全量离线回归 1742 项通过，1 项真实 ERP 测试按配置排除，1 个 Starlette 弃用警告。git diff --check 通过。未提交或推送。
- 19:57 经授权通过项目重启接口重启正式 Web UI，旧进程已退出，新进程监听 127.0.0.1:8000。页面与脚本已更新，正式接口显示待复核 13、待核实 0、已申请复判 0，无运行或待恢复任务。

## 20:07 ERP 分类回读与给药途径解析修复

- 基线 2c2adb1a 加已有工作区变更。本轮按清单限定，仅保存分类，未提交整单、生成试剂库或修改审批开关。19:57 至 20:07 比对 7 单 2041 行，原 2007 行分类未变。0010 一键匹配 18 行，0011 批次 195847 保存 3 行（第 1 行未知类）。200145 批次复判 13 行保存 6 行。0004 的 173/210/461、0005 的 48/225、0008 的 8/66 仍空。0009 明细快照、页面未判定检查、审批按钮可见性核查通过，未点击。
- 暂缓 0007、0008 整单审批。0007-36 原有拒收类误用了口服剂量作为经皮，离线回放为高毒类候选。0008-38 本轮已写高毒类，发现注射数值被当作经皮和经口，回放转复核。未覆盖这两行，须核实依据和更正授权。详情见本机 deliverables/ERP分类回读与复核_20261218_2007.csv。
- src/rule_engine.py 优先读取 LD50 端点内和数值后括号中的途径。tests/test_structured_rules.py 两项新用例修复前失败，修复后结构化规则、毒性、WorkBuddy 判定和证据测试 175 通过。7 单中当日已保存且有批次记录的 655 行离线回放，仅上述 2 行结果变化。git diff --check 核查涉及的两个源码及测试文件通过。未改正式规则表、未提交或部署修复，未重启服务。
