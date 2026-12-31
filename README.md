# 试剂审批网页自动化程序

这是一个用于 ERP 试剂审批流程的 Python + Playwright 自动化项目。项目会读取 ERP 待办、采集试剂详情、执行一键匹配、查询化学网站、调用大模型整理物性资料，并根据结构化审批规则输出建议结果。

## 技术栈

- Python 3.12（Windows CI 和发布构建使用的版本）
- Playwright
- pandas / openpyxl
- python-dotenv
- PyYAML
- FastAPI / Uvicorn / Jinja2

## 核心模块

- `src/erp_session.py`：登录、打开页面、基础等待。
- `src/reagent_page.py`：试剂判定页面、列表、详情、分页、排序。
- `src/approval_flow.py`：半自动审批主流程编排。
- `src/approval_writer.py`：网页填写、保存、生成试剂库能力，默认不启用。
- `src/rule_engine.py`：读取规则并判断物化特性。
- `src/chemical_searcher.py`：Chemsrc / ChemicalBook / PubChem 查询。
- `src/name_normalizer.py`：ERP 试剂名称清洗与标准化。
- `src/llm_extractor.py`：大模型物性信息整理。
- `src/review_queue.py`：人工复核队列读写。
- `src/excel_exports.py`：Excel 安全写入。
- `src/web_app.py`：本地 FastAPI 管理控制台。
- `src/web_runner.py`：Web 控制台后台任务运行器。

## 快速开始

### Windows 安装包

发布下载：[GitHub Releases](https://github.com/Jacky0725/erp_approval_bot/releases)。以 Release 页面实际上传的资产为准，Git 标签或仓库 `VERSION` 不代表安装包已发布。当前仓库版本为 **V1.0.10（`1.0.10`）**，采用核心程序与浏览器拆包方案。历史预发布不作为稳定自动更新目标。

V1.0.10 优化证据补全自动分片（避免 45+ 条单轮超时）、WorkBuddy 批次状态缓存提速、隔离批次自动释放与跨批同类项复用、待核验项入库及钉钉归类复核提醒、驾驶舱补齐 V1 ERP 写入历史，并统一 SQLite WAL/超时与日志轮转。保留每批 50 条、双并发设置，详见[发布进度](docs/UPDATE_PROGRESS_20261231.md)。

V1.0.9 修复已通过清单的试剂库补写阻塞：ERP 确认清单已通过时保留跳过记录并继续其他批次，不覆盖已有分类或试剂库。同步更新试剂记忆维护和驾驶舱趋势视图。保留每批 50 条、双并发设置，规则交付默认内嵌，详见[发布进度](docs/UPDATE_PROGRESS_20261228.md)。

V1.0.6 新装默认每批最多 50 条，等待上限 25 分钟。新增 WorkBuddy 人工复核批量保存、无头并发判定、已核实结果复用和钉钉只读查询，更新规则工作簿及管理页。新装默认测试模式，正式写入和整单自动通过关闭。已有用户请核对本机批量、写入及规则配置，升级不强制重设。详见 [发布进度](docs/UPDATE_PROGRESS_20261223.md)。

V1.0.5 更新了 WorkBuddy 混合物和溶液判定、证据补查、名称纠错与已核实写法复用，调整刺激性规则，新增手动清除已结束任务状态的入口。当前配置关闭全量网页查询核验，保留一致性检查和 ERP 写后回读。

V1.0.4 包含本地管理接口与日志安全修复、证据留存和通知核对、可恢复的复核队列批量写入、精简锁定依赖，以及基础设置中的策略和维护入口。清理预览不删除历史文件，快速存储测试仅使用临时模拟数据。首次判定前优先执行 ERP 整单匹配，随后处理空白项；未知类不自动开放身份记忆复用。停用 H301/H311/H331 组合直接归高毒类的规则，其他毒性阈值及 H330 判据保留。详情及验收边界见 [1.0.4 进度](docs/UPDATE_PROGRESS_20261209.md)。

V1.0.3 包含规则优先判定、通用名称目录、有限证据补全、未知类身份核验豁免及 ERP 只读状态核对。普通身份别名不再作为药品词典证据；药品规则仅接受明确的维护标记及来源，乙酸保持常规酸规则。名称正则逐个匹配名称和别名，不将多个名称拼接为一个物质。详见 [当前进度](docs/UPDATE_PROGRESS_20261204.md)。

WorkBuddy 当前处理顺序：新待审批清单先执行一次 ERP 整单一键匹配并直接采用基础库结果，仅对剩余空白项进行批次判定。不再为此比较 ERP 基础库与项目规则；已匹配条目不重新交给模型。名称/组成确实无法确认可归未知类，查询超时、服务不可用或格式/接口故障则保留待处理。未知类模型结果保留审计但不自动作为可复用身份记忆。匹配防重、接口回读及最终通过安全门保持有效；dry-run 不执行匹配写入。

V1.0.2 新增可选 CodeBuddy 无头投递、名称/CAS 身份核验、输入修正后重新判定、水溶液规则及钉钉未通过明细通知，并修复混批清单互相拦截。新安装不会自带已登录的 CodeBuddy CLI，须在目标电脑单独配置，默认仍关闭联动和生产写入。

**WorkBuddy 桌面模式的 Web UI、钉钉及调度正式写入流程可在全部校验通过后自动提交整单**；无头模式还受独立的整单自动通过开关限制。测试模式和禁用写入不提交；未知类、拒收类及不建议接收类不再单独阻止整单提交，仍需满足明细、试剂库及其他校验。升级前请确认该行为符合本机业务要求，详见 [钉钉指令说明](docs/DINGTALK_APPROVAL_COMMANDS.md)。

V1.0 的 WorkBuddy 全量循环从 ERP 读取最新待办，隔离可确认已投递、尚未导入或写入的暂停批次，继续处理其余明细。选择「保存并生成试剂库」时，遇到 ERP 要求确认覆盖已有库记录，会保留原记录并继续后续批次；写入结果不明时仍停止核对。新增控制台运行状态、记忆库维护和程序退出/重启优化，包含当前结构化规则修正。详见 [WorkBuddy 运行说明](docs/WORKBUDDY_ERP_OPERATIONS.md)。

安装包暂未做 Authenticode 签名，适用于受控内部部署；下载与更新会校验清单及 SHA-256，但这不能证明发布者身份或抵御发布账户整体失陷。升级不会覆盖已有用户配置，升级前请备份运行数据并核对规则、凭据和写入模式。

- `ReagentApprovalBot-setup-<版本>-windows-amd64.exe`：当前用户安装器，无需管理员权限。
- `ReagentApprovalBot-core-<版本>-windows-amd64.zip`：供安装器/更新器使用的核心包，不含浏览器，不是完整便携包。
- `ReagentApprovalBot-browser-chromium-headless-<revision>-windows-amd64.zip`：独立浏览器运行时，可由多个应用版本复用。
- `release-manifest.json`：核心包和浏览器包的大小、SHA-256、架构及浏览器 revision 清单。
- `*.size.json`：对应产物的体积检查报告。

在线安装运行 Setup；浏览器包从同一 Release 获取。离线安装只需把同一 Release 的 Setup 和浏览器 ZIP 放在同一目录，直接运行 Setup，不必另外下载核心 ZIP。不要混用不同发布的资产。

新版安装向导（本仓库源码，是否已发布请看 Releases）支持选择新装目录、勾选桌面快捷方式，并显示下载字节及安装步骤。已有安装选择原目录修复或升级，不支持自动搬到另一块盘。完成页分别显示桌面和开始菜单入口；入口失败可重试。也可用开始菜单的「试剂审批助手」或直接运行安装根目录的 `ReagentApprovalBot.exe`。安装日志位于 `%TEMP%\reagent_approval_bot_install.log`。

下一版 Setup 安装向导可选择“登录 Windows 后自动启动 Web UI”：新安装默认勾选，已有安装升级时沿用原自启状态；无人值守更新也保留原选择。自启只启动本地 Web UI，不打开浏览器，也不改变项目内定时审批开关；需要交互桌面的 WorkBuddy 不作为 Windows 服务运行。取消勾选或卸载时仅移除该安装目录的自启快捷方式，运行数据仍保留。便携版不会自动登记自启。

新版 Setup 安装或修复后，可从当前账号的「设置 → 应用 → 已安装的应用」查找并卸载「试剂审批助手」，也可使用开始菜单的卸载入口。先结束审批任务并关闭助手，再确认卸载；卸载默认保留运行数据。失败时查看 `%TEMP%\reagent_approval_bot_uninstall.log` 并重试。不要直接双击 `.ps1`。此说明不适用于未登记系统卸载入口的旧安装包。

`0.1.19` 及更旧版本须手工运行新版 Setup 迁移，勿使用旧更新器无人值守跨越安装架构。升级前备份 `%LOCALAPPDATA%\ReagentApprovalBot\`，升级后先确认测试模式、写入开关、规则和凭据，再连接隔离 ERP 验证。

### 源码运行

源码开发建议使用独立 Python 3.12 虚拟环境：

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements-lock.txt
python -m playwright install chromium
Copy-Item .env.example .env
```

Windows / Python 3.12 的运行依赖锁定在 `requirements-lock.txt`；测试与打包使用 `pip install -r requirements-dev-lock.txt`。两份锁文件只包含所需依赖闭包，包版本沿用原锁文件。`requirements.txt` / `requirements-dev.txt` 保留直接依赖声明；重新生成锁文件使用 `scripts/lock_dependencies.py`，先在隔离环境验证，不对日常开发环境执行全量 `pip freeze`。

性能维护工具：`scripts/benchmark_storage.py` 使用临时数据库及模拟复核项进行 20/100/500 条基准；`scripts/preview_storage_retention.py --output <报告路径>` 只列清理候选，不删除文件。审批审计 `bot.log` 达到默认 10 MiB 后归档到带时间戳的新文件，旧记录全部保留；可通过 `maintenance.audit_log_max_bytes` 调整，0 表示关闭归档。复核队列仍以 Excel 为对外格式，批处理期间的 `.pending.json` 是可恢复检查点，不应手工删除。

填写 `.env`，保持 `APP_DRY_RUN=true`、`APPROVAL_WRITE_MODE=disabled`、`AUTO_PASS=false`。仓库配置可能包含业务运行参数；开发前同时检查 `config/settings.yaml` 中的调度与 WorkBuddy 写入开关，调试时使用有界面浏览器。然后运行审批建议流程：

```powershell
python src/main.py
```

启动本地 Web 控制台：

```powershell
python src/web_server_control.py --host 127.0.0.1 --port 8000
```

Web 控制入口：总览页的「停止 / 重启控制」可直达运行页的程序控制区；基础设置的「审批与定时」提供 LLM 第二意见生成方式及自动采用开关，「维护与迁移」提供日志归档大小、清理候选预览和 20 条模拟数据的快速存储测试。预览不删除文件，快速测试不访问 ERP 或模型。新增入口需由新版本后端加载；若页面提示尚未加载，请在任务空闲时重启程序并刷新页面。打开页面不会修改现有策略，设置只在点击保存后生效。

需要热重载调试时仍可使用 `python -m uvicorn web_app:app --app-dir src --host 127.0.0.1 --port 8000 --reload`；此模式不提供网页退出或重启，请在终端停止。

打开：

```text
http://127.0.0.1:8000
```

## 运行模式

当前正式审批入口固定使用 V1 查询链路。V2/V3 执行链路、影子运行及其专属测试/重试入口已停用；历史日志和建议文件保留原样。旧配置中的链路版本在任务入口统一按 V1 处理，Web API 对显式 V2/V3 请求返回停用错误。V1 的缺 CAS 名称补全仍由基础设置单独配置。

常用 `.env` 开关：

- `TARGET_LIST_NUMBER`：指定清单号，例如 `SJ202606170003`。
- `PROCESS_ALL_TODOS=true`：同一登录会话内逐条处理当前待办列表。
- `PROCESS_ALL_TODOS_MAX=50`：全量待办处理上限。
- `APPROVAL_WRITE_MODE=multi_page`：默认按清单分页保存；Web UI 仅保留 `multi_page` 和 `generate_library` 两个正式写入模式。
- `APPROVAL_WRITE_MIN_CONFIDENCE=0.8`：网页填写最低置信度。
- `AUTO_PASS=false`：默认不点击顶部“通过”。
- `APP_DRY_RUN=true`：先以测试模式验证；关闭顶部“通过”不等于禁止保存字段。
- `APPROVAL_WRITE_MODE=disabled`：禁止常规网页写入；WorkBuddy 另有专用写入门禁，需单独核对。

## 部署与更新

Windows 安装采用当前用户目录：

```text
%LOCALAPPDATA%\Programs\ReagentApprovalBot\
  ReagentApprovalBot.exe
  ReagentApprovalBotUpdater.exe
  current.json
  previous.json
  versions\<应用版本>\
  shared\browsers\<浏览器revision>\
```

配置、凭据、SQLite、日志及 Excel 等运行数据位于 `%LOCALAPPDATA%\ReagentApprovalBot\`，不要与版本目录混放。升级或修复前仍应自行备份；备份包含敏感信息，应限制访问。

通过管理页检查更新并确认安装。新版链路使用发布清单验证包的版本、大小和 SHA-256，再暂存、切换版本并执行健康检查；失败时尝试恢复旧版本。浏览器 revision 未变化时可复用已有运行时，不需要每次重新下载浏览器。`GET /api/update/status` 可查看更新阶段。不要在 ERP 保存过程中更新，也不要手工删除当前或回滚所需版本和浏览器。

服务器部署应使用 Windows x64 专用账户，管理页仅监听回环地址，不要直接暴露到公网。WorkBuddy 依赖同一普通用户、相同桌面会话及解锁的交互桌面，不适合作为无桌面 Windows 服务运行；无头浏览器不代表 WorkBuddy 可以无人登录运行。Linux 服务部署不在当前 Windows 安装包支持范围。

未签名程序仍可能触发 SmartScreen。SHA-256 只能证明文件与清单一致，不能证明发布者身份，不能抵御发布账户整体失陷；建议仅用于受控内部部署。CI 通过不等于完成所有 Windows 10/11、安装中断、回滚和真实桌面验收。

### 发布维护

先更新 `VERSION` 和 README，将改动推送 `main` 并等待 CI 通过，再推送对应 `v<版本>` 标签。`.github/workflows/release.yml` 在 Windows Runner 执行编译、pytest、拆包构建、内容/哈希校验及 Defender 扫描，成功后上传 Release 资产。体积硬上限为核心 ZIP 115 MiB、Setup 130 MiB、浏览器 ZIP 120 MiB；超限不能跳过检查发布。已正式发布的版本不要移动标签或替换同名资产，后续修复使用新版本。

## Web 控制台

控制台提供：

- 查看 ERP 配置状态、AUTO_PASS、写入模式、目标清单。
- 编辑 ERP 登录地址、账号、密码。
- 编辑 SiliconFlow API Key、LLM Provider、Base URL、模型名、超时和重试次数。
- 编辑默认目标清单、是否处理所有待办、写入模式、最低置信度和 AUTO_PASS。
- 启动“生成审批建议”“导出待办”“采集首页”“采集试剂判定页”。
- 查看流程步骤、当前状态和建议表首条判定证据。
- 实时查看最近运行日志。
- 预览 `data/logs/approval_suggestions.xlsx`。
- 下载截图、HTML、Excel 和日志产物。

基础设置保存后会写入 `.env` 和 `config/settings.yaml`，下一次启动任务时生效。ERP 密码和 API Key 在页面中不会回显，输入框留空表示保留原值。若已有自动化任务正在运行，控制台会拒绝保存基础设置，避免运行中配置被改动。

后续如果审批模块、规则模块、查询模块或人工复核模块发生变化，需要同步维护 `src/web_app.py`、`src/web_runner.py`、`src/templates/dashboard.html` 和 `src/static/dashboard.css` 中对应的入口、状态展示和说明。

## 记忆库维护

**群晖 NAS（ZeroTier）**：开启 WebDAV HTTPS，授权专用账号访问共享文件夹。在「试剂库同步」填写 `https://<NAS 的 ZeroTier IP>:5006`。系统验证不通过时，从可信 DSM 管理页面导出 WebDAV 所用的服务器证书，仅选择 `cert.pem`，不要上传私钥或整个压缩包。保存后点「浏览目录」，选择实际共享文件夹，可追加专用子目录如 `Backup/试剂审批`，再次保存并测试。测试会创建缺失目录。指定证书只对已保存地址生效，替代主机名匹配，仍校验有效期和完整证书；更换证书须重新导入。每台电脑独立设置。

**WebDAV 换机**：在两台电脑分别保存并测试同一个 HTTPS WebDAV 目录和应用密码。原机在「试剂库同步」上传记忆库快照，在「基础设置 → 维护与迁移 → 配置迁移与 WebDAV 备份」上传配置。新机选择相同备份类型，预览差异并确认应用，再下载记忆库。记忆库下载会备份后替换本地库，不是双向合并，也不迁移 ERP 主库。

- Node.js、CodeBuddy CLI 和 WorkBuddy 路径不同步。新机安装并登录后，CLI 路径留空即可自动检测。打开桌面联动设置时，空白路径会自动检测，唯一候选自动填入，多个候选请手选，确认后保存。未检测到时可先打开 WorkBuddy 再点检测，或手填路径。
- 免口令备份 `settings.public.json` 含常用设置、ERP 用户名及钉钉标识；不含密码、密钥、连接地址或自动写入策略。请使用私有目录。
- 在「钉钉与云同步」启用「保存后自动备份常用配置」，首次启用或常用配置发生变化时，保存基础设置会更新并回读 `settings.public.json`。上传失败不撤销本机保存，可手动重传。多台电脑共用目录时建议只在主机开启，避免覆盖彼此的备份。
- 需要迁移 ERP 密码、模型密钥和钉钉凭据时，手动备份加密配置 `settings.rabconfig`，另行保管 12–256 个字符的口令。两类配置各保留一份最新文件。恢复前核对账号、连接地址、调度和写入策略。两种云端模式均不迁移 WebDAV 连接、客户端路径或登录会话。
- 本地「导出加密配置」和「预览导入」独立于 WebDAV。导出后口令框会清空；预览需重新填写同一口令并选择下载的 `.rabconfig` 文件，不支持免口令 JSON。

`data/reagent_memory.sqlite` 是本地运行数据，不会提交到 Git。迁移到其他电脑或安装包环境后，如果需要复现“删除全部冲突记忆记录”的维护动作，可以运行：

```powershell
python scripts/cleanup_reagent_memory_conflicts.py --dry-run
python scripts/cleanup_reagent_memory_conflicts.py --yes
```

脚本会先备份 SQLite 到 `data/logs/`，然后删除所有 `conflict=1` 的试剂记忆记录。

## WorkBuddy 文件对接（试运行）

- Web UI、钉钉和定时审批默认选择 WorkBuddy；V1 仍可显式选择。已有启用的定时任务升级后也使用 WorkBuddy；仅在投递前确定客户端或桌面不可用时，按原写入策略回退 V1，并强制 `AUTO_PASS=false`。投递后状态不明时不会自动切换链路。
- 运行页可准备下一批、导入结果或启动 WorkBuddy 批次循环。复核页可选择仅保存分类或保存并生成试剂库，人工保存不会提交整单。批次循环的整单提交取决于本机自动通过设置及校验结果。
- 每批文件位于 `data/workbuddy/<批次ID>/`。`prompt.txt` 是本批任务，输入、规则快照和模板位于同一目录。结果固定为 `result.xlsx`，五列：批次ID、记录ID、试剂名称、物化特性类别、判断依据。
- 新版安装包首次运行默认关闭桌面联动和正式写入，不预填开发机路径。每台电脑用实际操作的 Windows 账号登录，在「配置项 → WorkBuddy 本机配置」检测客户端，选中候选或手填本机 `WorkBuddy.exe` 的完整路径，填写实际项目名称并保存。检测不会启动客户端或保存候选。已有配置升级时不会被默认配置覆盖。
- 自定义程序安装目录不会移动运行数据，批次默认仍在 `%LOCALAPPDATA%\ReagentApprovalBot\data\workbuddy\`。换电脑或账号时重新核对路径、项目和本机凭据，先使用测试模式验证一个批次，不入记忆、不写 ERP、不删结果。启用桌面联动不等于开启正式写入。
- 正式写入需要专用写入开关与已验证的 ERP API 同时启用。失败原因保存在本批 `state.json` 和审计日志；修正配置后可再次导入原文件，成功记录不会重复写入。
- 判定入记忆时保留 WorkBuddy 来源，不冒充人工核实，不覆盖人工记忆；全部成功才清理结果 Excel，数据库和状态保留。
- Windows 客户端适配依赖 `pywinauto`，已列入依赖。执行时保持桌面解锁，客户端与项目使用同一普通用户和权限级别。适配器核对窗口就绪、项目身份、空草稿和发送回执；结果文件出现后还需确认 `【批次完成】<批次ID>`。发送状态不明时暂停，不自动重发，也不自动提权。

验证范围见 [WorkBuddy 对接说明](docs/WORKBUDDY_INTEGRATION_DESIGN.md)。

项目固定指令见 `docs/WORKBUDDY_PROJECT_INSTRUCTIONS.txt`。先保存到 WorkBuddy“试剂审批”的项目配置并验证新任务继承，再将 `workbuddy.prompt_mode` 从 `full` 改为 `project`，每批即可只投递目录。项目资产不作为正式规则来源。

已确认的规则工作簿可以用 `python scripts/publish_reviewed_rules.py <待发布文件> --expected-sha256 <审阅时正式文件摘要> --reviewer <确认人> --reason <变更说明>` 发布。程序校验后备份并原子替换正式文件；运行中 WorkBuddy 工作进程持锁时拒绝发布，需停止当前运行后执行。规则发布后，旧版本结果会被阻止写入，需按新规则重新判定。校验不等于业务正确性审查，程序不自动发明规则。

## 安全约束

- “安全停止”等待任务检查点，不会撤销已保存结果；“紧急强制停止”结束工作进程，ERP 中途结果须人工核对。“退出程序”和“重启程序”仅在任务空闲且无待核对的 WorkBuddy 结果时可用；开发 `uvicorn --reload` 模式须在终端停止。正常源码启动及安装版可从 Web UI 正常退出。
- “运行控制 → 人工停止 / 待核对任务”提供“清除任务状态”：在任务及关联进程均已结束后，经确认关闭本地恢复状态，保留 ERP 分类、试剂库、批次结果和审计记录。该旧任务之后不能恢复；未完成的旧批次继续阻止自动重发或写入，清除状态不代表异常已修复。此操作与“作废旧结果”独立，不会自动重新审批。
- 正式安装包默认并强制使用无头浏览器；源码开发调试时可在 `config/settings.yaml` 中临时改为 headed 浏览器。
- 正式安装包启动 Web UI 时优先使用 `127.0.0.1:8000`；如果端口被其他程序占用，会自动尝试后续端口并打开正确地址。
- 正式安装包的用户数据和日志与程序文件分开，默认位于 `%LOCALAPPDATA%\ReagentApprovalBot\data\`；启动日志位于其中的 `logs\launcher.log`，审批任务日志位于 `logs\runs\`。安装目录仅放程序版本和启动器，升级不应覆盖用户数据。
- Windows 安装包默认安装到当前用户的 `%LOCALAPPDATA%\Programs\ReagentApprovalBot`。已发布的 `v0.1.22` 双击不弹目录选择，可在运行 Setup 前以 `REAGENT_APPROVAL_INSTALL_DIR` 指定新装目录。新版向导默认可选目录，仍支持这个显式路径参数。在线更新沿用当前安装目录。
- `.env.example` 使用 `APP_DRY_RUN=true`、`APPROVAL_WRITE_MODE=disabled`。安全迁移会重置常规写入和调度；已有运行环境或自定义配置仍需逐项检查。启用 `multi_page` 后可能保存 ERP 字段；`AUTO_PASS=false` 仅表示不点击顶部“通过”。
- 默认 `AUTO_PASS=false`，不会点击顶部“通过”。
- 所有审批建议和阻断原因应保存在 `data/logs/` 中。
- 真实账号密码、API Key 只放 `.env`，不要提交到 Git。
