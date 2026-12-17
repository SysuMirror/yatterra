# web/tests/ — 后端单元测试

标准库 `unittest`，不依赖 pytest。当前共 102 个 `test_*.py` 文件（2026-12-18）。

## 运行

```bash
# 在项目根目录统一发现（Makefile 等价命令：make test）
PYTHONDONTWRITEBYTECODE=1 python3 -B -m unittest discover -s web/tests -q

# 详细输出 / 单个文件
python3 -m unittest discover -s web/tests -v
python3 web/tests/test_fleet.py
python3 web/tests/test_member_picker.py
```

测试通过自身文件路径定位 `web/` 下的扁平模块，不依赖工作目录或测试加载顺序。
在 `web/` 目录中也可使用 `python3 -m unittest discover -s tests -v`。
（`Makefile` 的 `make test` 等价于在根目录运行上述 discover。）

## 编写约定

- 文件名 `test_<模块>.py`，测试类继承 `unittest.TestCase`，无第三方测试框架依赖。
- 用 `tempfile.TemporaryDirectory()` + `addCleanup` 管理临时状态；隔离外部依赖用
  `unittest.mock.patch.object`（参考 `test_fleet.py` 对 `inventory` 的 patch）。
- **不要** import `app.py` 或任何在 import 时启动后台线程的模块 —— 会在测试进程里拉起
  metrics / insight 等线程并连生产 Redis。测试通过直接 import 纯逻辑模块或 mock 依赖隔离。
- 测试直接读写 `<root>/*.json` / 状态库的模块必须 mock 或重定向到临时目录，避免污染真实平台状态。
- `fleet_probe.py` 既是库又是经 stdin 读 JSON 参数的远端探针，测试时注意其输入协议。
- 主机路径、域名、端口、凭证一律走环境变量或占位默认值，不写死个人机器信息。
- 详细操作说明见 [SKILL.md](SKILL.md)。

## 当前文件（按领域分组，共 102 个）

| 领域 | 文件 |
|---|---|
| 平台、鉴权、契约与安全边界 | `test_agent_capacity.py`、`test_agent_security.py`、`test_ai_guest_isolation.py`、`test_api_auth_guard.py`、`test_app_logs.py`、`test_cmd_policy.py`、`test_contract.py`、`test_credential_api.py`、`test_credential_exposure.py`、`test_host_cmd_allowlist.py`、`test_infra_hardening.py`、`test_member_picker.py`、`test_config_generic.py`、`test_ops_config.py`、`test_site_config_api.py`、`test_runtime_db.py`、`test_runtime_roles.py`、`test_session_cookie_secure.py`、`test_ux_inventory.py` |
| 组、Pod、节点与 GPU | `test_deploy_contract.py`、`test_deploy_edit.py`、`test_deploy_gpu_gating.py`、`test_deploy_perms.py`、`test_deploy_state_safety.py`、`test_deploy_webhook.py`、`test_group_guard.py`、`test_group_move.py`、`test_group_op_lock.py`、`test_group_tag.py`、`test_gpu_stats.py`、`test_hdd_quota.py`、`test_kvcache.py`、`test_node_install.py`、`test_node_join.py`、`test_nodes_registry.py`、`test_op_jobs.py`、`test_pod_env_acl.py`、`test_pod_offline.py`、`test_pod_role_display.py`、`test_quota.py` |
| Fleet、监控、预测与特征 | `test_console_charts.py`、`test_feat_loop.py`、`test_feature_store.py`、`test_feature_store_mysql.py`、`test_fleet.py`、`test_fleet_backends.py`、`test_forecast.py`、`test_forecast_contract.py`、`test_host_alerts.py`、`test_platform_capacity.py`、`test_pressure_writer.py`、`test_timeline.py` |
| 维护、巡检、扫描、ARTEX 与隔离 | `test_artex_ai_store.py`、`test_artex_ai_svc.py`、`test_artex_github.py`、`test_artex_issue_policy.py`、`test_artex_repo_catalog.py`、`test_artex_repo_map.py`、`test_artex_repos.py`、`test_artex_triage.py`、`test_maintenance_actions.py`、`test_maintenance_api.py`、`test_maintenance_backend_callers.py`、`test_maintenance_backends.py`、`test_maintenance_core.py`、`test_maintenance_deploy.py`、`test_maintenance_ingest.py`、`test_maintenance_learning.py`、`test_maintenance_patches.py`、`test_maintenance_planner.py`、`test_quarantine_api.py`、`test_quarantine_core.py`、`test_scan_store.py`、`test_security_artex_ai_api.py`、`test_security_artex_ai_review_api.py`、`test_security_artex_api.py` |
| 计费、用量与支付 | `test_billing_core.py`、`test_billing_grant_tag.py`、`test_billing_scope.py`、`test_billing_store.py`、`test_pay_notify.py`、`test_pay_settle_wallet.py`、`test_pay_sign.py`、`test_usage_meter.py`、`test_usage_store_backend.py`、`test_usage_store_storage.py`、`test_wallet_api.py`、`test_wallet_store.py` |
| 终端与恢复 | `test_claude_session_state.py`、`test_persistent_terminal.py`、`test_terminal_recovery.py`、`test_terminal_registry_backend.py`、`test_tmux_terminal.py` |
| 分布式控制面、备份、告警与排队 | `test_backup_state.py`、`test_control_jobs.py`、`test_defer_queue.py`、`test_module_reboot.py`、`test_pwa_alerts.py`、`test_ops_assets.py`、`test_runtime_resilience.py`、`test_scheduler_lease.py` |

## 相关测试目录

- `web/frontend/tests/` — 前端与 SPA 发布脚本测试：Python unittest（`test_publish_spa.py`、`test_docs_lessons.py`）和 Node 原生测试（`*.test.mjs`，如 `siteConfig.test.mjs`、`quarantine.test.mjs`）。说明见 [web/frontend/tests/README.md](../frontend/tests/README.md)。
- 新增或移动测试文件时请同步更新本页的领域分组表。
