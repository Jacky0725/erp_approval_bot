# 项目更新与维护进度记录（2026-11-27）

> **基准版本**：`1.0.0`（分支：`main`，最新代码提交 `a85b20c`，接续 `docs/UPDATE_PROGRESS_20261126.md`）

---

## 1. 2026-11-27 真实大批次无头运行复盘

- **实战运行表现**（`20261127_094603_workbuddy_loop.log`）：连续执行 12 个无头批次（11 个 50 条满批 + 1 个 32 条尾批，共 582 条判定 + 971 条一键匹配），总耗时 44 分钟，12 批全部 `reads=14`、`denials=0`；`SJ202611270004`、`SJ202611270001`（及 09:22 的 `SJ202611260003`）已通过「审批结果」二级弹窗自动确认闭环（`submitted_verified`）。
- **暴露问题**：
  1. `SJ202611270003` 全部明细已审完入库，但因与 `SJ202611270002` 混装在同一 `review_pending` 批次中被 `WorkBuddyAutoPass.local_block()` 连坐拦截；
  2. `SJ202611260001`、`SJ202611260002` 因包含 `拒收类` / `未知类` 被 `snapshot()` 拦截；
  3. `SJ202611270002` 中 6 条命名残缺/不规范且无 CAS 的试剂因无头提示词末尾泛泛写“无法判定填需人工复核”而未归入 `未知类`。

---

## 2. 本日提交与修复内容

| Commit | 摘要 |
| :--- | :--- |
| `a85b20c` | 修复跨单混批连坐拦截、放开 `未知类`/`拒收类` 整单自动通过、明确名称残缺条目归 `未知类`（`src/workbuddy_autopass.py`、`src/workbuddy_headless.py`、`docs/WORKBUDDY_PROJECT_INSTRUCTIONS.txt`、`tests/test_workbuddy_autopass.py`） |

1. **修复跨单混批连坐 Bug**（[`src/workbuddy_autopass.py`](file:///d:/codex/reagent-approval-bot/src/workbuddy_autopass.py#L68-L82)）：`review_pending` 批次（无人工停止标记）仅检查属于当前清单 `number` 自身的明细是否全部 `saved` 且试剂库核对完成，不再因同批其他清单的复核项连坐拦截。
2. **放开 `未知类` 与 `拒收类` 整单自动通过**（[`src/workbuddy_autopass.py`](file:///d:/codex/reagent-approval-bot/src/workbuddy_autopass.py#L90-L91)）：`snapshot()` 允许集合不再排除 `未知类`、`拒收类`、`不建议接收类`（仍继续拦截 `需人工复核`、`无法判定`、`证据不足`、`-`、空值及未配置的非法类别）。
3. **明确名称残缺/不规范条目归 `未知类`**（[`docs/WORKBUDDY_PROJECT_INSTRUCTIONS.txt`](file:///d:/codex/reagent-approval-bot/docs/WORKBUDDY_PROJECT_INSTRUCTIONS.txt#L6)、[`src/workbuddy_headless.py`](file:///d:/codex/reagent-approval-bot/src/workbuddy_headless.py#L292)）：在固定指令与无头提示词中明确名称残缺、取代基片段、命名不规范/化学上不成立、无可靠 CAS 或关键组成无法唯一确认时，直接按 `BUS-UNK-IDENTITY-COMPOSITION-001` 判为 `未知类`，不要改填 `需人工复核`。

---

## 3. 验证记录

| 检查项 | 执行命令 / 方式 | 结果 |
| :--- | :--- | :--- |
| 字节码编译 | `python -m compileall -q src` | **已通过** |
| 自动通过与无头专项回归 | `python -m pytest -q tests/test_workbuddy_autopass.py tests/test_workbuddy_headless.py` | **已通过**（`74 passed in 14.95s`） |
| 本地 Web UI 平滑重启与健康检查 | 重启后校验 `GET /api/status` | **已通过**（`mode: headless`） |
| 新策略真实 ERP 复跑验收 | — | **待执行** |

---

## 4. 待办与后续跟进

- [x] 修复跨单混批连坐拦截、放开 `未知类`/`拒收类` 自动通过、明确名称残缺条目归 `未知类` 并重启本地 Web UI。
- [ ] 重新触发一次审批，验收 `SJ202611270003`、`SJ202611260002`、`SJ202611260001` 按新策略自动提交通过，以及 `SJ202611270002` 剩余 6 条处置。
- [ ] 核对工作区另有的 4 处外部未提交改动（`config/settings.yaml`、`docs/UPDATE_PROGRESS_20261126.md`、`src/approval_flow.py`、`tests/test_workbuddy_headless.py`），按需提交或整理。
- [ ] 确认无误后推送本地 `main` 分支至远端。
