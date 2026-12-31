# 2026-12-31 WorkBuddy 隔离批次释放、同单冲突统一与最小化流程优化

## 一、生产数据修复（已核验回读）

- **备份与审计**：
  - 记忆库备份：`data/backups/reagent_memory_before_conflict_fix_20261231_124410.sqlite`
  - 修复审计：`data/logs/remediate_20261231_20261231_124547.jsonl`
- **隔离批次释放**：
  - 核验 `SJ202612300022` 下 `20261230_174041_c4b55275` 全部 50 条明细在 ERP 中均为空分类且清单为 `wait`，无 `result.xlsx` / `judgments.json` 落盘，将其标记为 `superseded_failed`（`operator_disposition.reason = discarded_for_rejudgment`），保留原批次目录与审计记录，待重新发起任务即可重批审批。
- **4 组同单冲突按高风险优先统一写入 ERP 与试剂库**：
  - `SJ202612300022` `8-苯胺-1-萘磺酸(ANS)`（序号 45 / ERP ID `755555`、序号 509 / ERP ID `756019`）→ 统一为 **`特殊酸`**，ERP 回读及试剂库核验通过。
  - `SJ202612310001` `丙烯酸-2-羟乙酯(HEA)`（序号 1646 / ERP ID `763879`、序号 1674 / ERP ID `763907`）→ 统一为 **`高毒类`**，ERP 回读及试剂库核验通过。
  - `SJ202612310001` `1,10-邻菲罗啉一水合物`（序号 217 / ERP ID `762450`、序号 1816 / ERP ID `764049`）→ 统一为 **`刺激性`**，ERP 回读及试剂库核验通过。
  - `SJ202612310001` `甲醇钠甲醇溶液(30%)`（序号 342 / ERP ID `762575`、序号 1941 / ERP ID `764174`）→ 统一为 **`强反应`**，ERP 回读及试剂库核验通过。
  - 批次 `20261230_165547_d1785ad4`、`20261231_110953_46b34952` 已完成对账并置为 `completed`；`data/reagent_memory.sqlite` 对应 8 条记录（ID `60177, 60457, 61450, 61480, 61881, 61891, 61894, 61922`）已同步更新并回读一致。

## 二、最小化代码优化（不增 UI、不增审批环节）

1. **安全隔离批次下次任务自动释放重跑**：
   - `src/workbuddy_bridge.py` 新增 `WorkBuddyBridge.release_safe_isolated_batches()`：仅对 `protocol_isolated`、`dispatch_state == "rejected"`、无 `result.xlsx` / `judgments.json`、且 ERP 实时回查全部明细仍为空分类且 `wait` 的批次，自动标记为可重判并记录审计。
   - `src/approval_flow.py` 在 `run_workbuddy_loop()` 首轮进入时（非 dry-run/controlled/canary）调用一次，既保证当次运行内失败仍隔离不死循环，又确保下次发起任务时自动释放重跑。
2. **跨批复用已保存同类项保留原结果**：
   - `src/workbuddy_headless.py`、`src/workbuddy_evidence.py`、`src/workbuddy_decision.py`：当 `self._judged_groups` 命中同任务内已保存（`status == "saved"`）的同类项时，直接沿用其已定稿的类别与依据，跳过冗余的证据补全（`skip_repair_keys`）与重复规则重算（`preserved_rows`），消除同单跨批漂移与冲突。

## 三、验证结果

- 新增 3 项单元测试并运行回归：
  - `pytest tests/test_workbuddy_bridge.py tests/test_workbuddy_headless.py tests/test_workbuddy_reconciliation.py tests/test_workbuddy_decision.py tests/test_recovery_20261217.py`
  - 结果：**330 passed, 1 warning**（既有 `StarletteDeprecationWarning`），0 failed。
- 尚未重启本机 Web UI 服务，也未自动发起 `SJ202612300022` 审批任务。

## 四、待核验项正常入库与钉钉复核提醒

- **代码改动**：
  - `src/workbuddy_bridge.py`：移除 `process()` 中生成试剂库及 `blocked` 统计对 `model_adopted_unverified` 的跳过条件，使待核验项同样写入 ERP 明细并保存入 ERP 试剂库；若试剂库已有不同分类的同名记录，仍保持 `needs_confirmation` 不覆盖。
  - `src/workbuddy_reconciliation.py`：`candidate()` 同步移除 `not item.get("model_adopted_unverified")`，统一跟踪试剂库完成状态。
  - `src/dingtalk_notifier.py`：`workbuddy_unapproved_items()` 新增对已入库 `model_adopted_unverified` 条目的维护提醒（`reason="已写入ERP及试剂库，待人工复核"`、`maintenance_only=True`），继续在钉钉「试剂库维护待确认（不计入未审批）」区块提示人工复核；整单自动通过拦截逻辑不变。
- **测试验证**：
  - `pytest tests/test_workbuddy_decision.py tests/test_workbuddy_bridge.py tests/test_workbuddy_reconciliation.py tests/test_workbuddy_autopass.py tests/test_dingtalk_notifier.py`：**313 passed, 1 warning**（既有 `StarletteDeprecationWarning`）。
  - 补充 `tests/test_dingtalk_notifier.py` 用例后单独运行：`14 passed`。
- **41 条补写入库（`20261231_132259_833b81c5`）**：
  - 审计日志：`data/logs/backfill_library_20261231_20261231_140110.jsonl`
  - 结果：**40 条 `created_verified`（新建并回读核对成功）+ 1 条 `existing_unchanged`（序号 1519 柠檬酸钠(二水) 试剂库已存在且一致）**，0 失败。

## 五、驾驶舱补齐 V1 ERP 写入历史

- 「已写入 ERP 试剂」及趋势图统一使用 V1 核验保存日志和 WorkBuddy 已保存明细。V1 从 2026-08-11 起纳入网页保存回读或接口核验记录。优先使用清单号和 ERP 明细 ID，以清单号和行号关联缺少明细 ID 的历史记录，按最早可追溯日期归月。
- 以 2026-12-31 本地记录复算：8 月 1,323，9 月 489，10 月 207（含 V1 195），11 月 3,220，12 月 11,117，累计 16,356，当日 1,049。接口同步返回按月汇总，页面累计、本月、今日及趋势使用同一统计。
- 本地回归 47 项通过，另有 1 条既有依赖弃用警告。使用隔离浏览器在 1440 和 390 像素视口验证累计、本月切换及近半年合计。未重启运行服务。


## 六、效率与稳定性最小化加固（不增流程、不改 UI）

- **证据补全自动分片**（`src/workbuddy_evidence.py`）：
  - 当待补全查询键超过 `workbuddy.headless.evidence_repair_chunk_size`（默认 `12`）时，自动按 ≤12 键切片顺序补全并合并结果；单切片超时/异常仅影响该片条目，已成功切片结果保留不作废，避免 45+ 条一次性触发 >600s 超时并连带拦截整单自动通过。
- **`WorkBuddyBridge.batches()` 内存 `mtime` 缓存**（`src/workbuddy_bridge.py`）：
  - 按 `(st_mtime_ns, st_size)` 缓存已解析批次状态并在 `save()` 时自动失效、目录删除时自动清理；本机 454 个真实批次实测从 `1511.1ms` 降至 `314.7ms`（提速 4.8×）。
- **SQLite 并发参数与聚合日志轮转**：
  - `src/dingtalk_state.py` 启用 `WAL` + `busy_timeout=15000`；`src/data_health.py`、`src/reagent_memory.py` 备份连接补齐 `timeout=15.0`。
  - `src/web_runner.py` 新增 `rotate_aggregate_log()`，任务启动时当 `web_run_stdout.txt` 超过 10MB 自动轮转至 `web_run_stdout.prev.txt`。
- **复核避坑（刻意未动）**：
  - `src/workbuddy_recovery_20261217.py` 仍被 `src/approval_flow.py:250` 引用，未移动；`src/static/dashboard.css` 存在工作区未提交修改，未擅自删除。
- **验证结果**：
  - 现有回归：`pytest -q tests/test_workbuddy_bridge.py tests/test_workbuddy_headless.py tests/test_workbuddy_decision.py tests/test_workbuddy_reconciliation.py tests/test_workbuddy_autopass.py tests/test_dingtalk_state.py tests/test_web_runner_workflow.py` → **409 passed, 1 warning**（既有 `StarletteDeprecationWarning`）。
  - 新增单测：`pytest -q tests/test_efficiency_hardening.py` → **4 passed**。
  - 未重启当前后台运行的本地 Web UI 服务，未自动清理 `data/logs/` 历史备份文件。


## 七、V1.0.10 提交推送与 GitHub Release 发布

- **提交与标签**：`f7c64943`（主发布提交，刻意排除本机 `config/settings.yaml`）→ `6c623c35`（补齐 CI 无 CLI 环境的 `_make_fake_cli_env` 隔离）；标签 `v1.0.10` 指向 `6c623c35`。
- **GitHub Actions 构建验收**：Run `52930429818`（`build-release`，6m58s 全绿）：1,866 项测试 + 489 个子测试通过、文件校验、Windows Defender 扫描与 Setup 安装卸载生命周期验证全部通过。
- **正式 Release**：`https://github.com/Jacky0725/erp_approval_bot/releases/tag/v1.0.10`（`isDraft=false`、`isPrerelease=false`），已上传全部 7 项 Windows 资产（Setup、Core ZIP、Browser ZIP、`release-manifest.json` 及 3 份 `.size.json`）。
