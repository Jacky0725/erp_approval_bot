# 项目更新与维护进度记录（2026-11-27）

> **基准版本**：`1.0.0`（分支：`main`，接续 `docs/UPDATE_PROGRESS_20261126.md`）

---

## 1. 2026-11-27 真实大批次无头运行复盘与修复

- **实战运行表现**（`20261127_094603_workbuddy_loop.log`）：连续执行 12 个无头批次（11 个 50 条满批 + 1 个 32 条尾批，共 582 条判定 + 971 条一键匹配），总耗时 44 分钟，12 批全部 `reads=14`、`denials=0`；`SJ202611270004`、`SJ202611270001`（及 09:22 的 `SJ202611260003`）已通过「审批结果」二级弹窗自动确认闭环（`submitted_verified`）。
- **本轮针对暴露问题的 3 项修复**：
  1. **修复跨单混批连坐 Bug**（[`src/workbuddy_autopass.py`](file:///d:/codex/reagent-approval-bot/src/workbuddy_autopass.py)）：`local_block(number)` 在批次为 `review_pending`（且无人工停止标记）时，仅检查属于当前清单 `number` 自身的明细是否全部 `saved` 且试剂库核对完成，不再因同批其他清单的复核项连坐拦截（解决 `SJ202611270003` 被同批 `SJ202611270002` 连坐的问题）。
  2. **放开 `未知类` 与 `拒收类` 整单自动通过**（[`src/workbuddy_autopass.py`](file:///d:/codex/reagent-approval-bot/src/workbuddy_autopass.py)）：`snapshot()` 的允许类别集合不再排除 `未知类`、`拒收类`、`不建议接收类`（仅继续拦截 `需人工复核`、`无法判定`、`证据不足`、`-`、空值及未配置的非法类别）。
  3. **明确名称残缺/不规范条目归 `未知类`**（[`docs/WORKBUDDY_PROJECT_INSTRUCTIONS.txt`](file:///d:/codex/reagent-approval-bot/docs/WORKBUDDY_PROJECT_INSTRUCTIONS.txt)、[`src/workbuddy_headless.py`](file:///d:/codex/reagent-approval-bot/src/workbuddy_headless.py)）：在固定指令与无头提示词中明确“名称残缺、取代基片段、命名不规范/化学上不成立、无可靠 CAS 或关键组成无法唯一确认时，直接按 `BUS-UNK-IDENTITY-COMPOSITION-001` 判为`未知类`，不要改填`需人工复核`”。

---

## 2. 验证记录

| 检查项 | 执行命令 | 结果 |
| :--- | :--- | :--- |
| 字节码编译 | `python -m compileall -q src` | **已通过** |
| 自动通过与无头专项回归 | `python -m pytest -q tests/test_workbuddy_autopass.py tests/test_workbuddy_headless.py` | **已通过** |
| 本地 Web UI 平滑重启与健康检查 | 重启后校验 `GET /api/status` | **已通过** |
