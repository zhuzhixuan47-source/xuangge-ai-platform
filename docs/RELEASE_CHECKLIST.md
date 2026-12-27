# 发布检查清单（RELEASE CHECKLIST）

每次打可移植包/升版本前逐项过。原则：安全门槛不降低、零成本
离线、生产 Listener/SCM 与真实密钥/实盘须 Cameron 单独批准，
不在发布流程内顺带开启。

## 1. 版本与文档

- [ ] 版本号已更新且四处一致：`src/xg_platform/__init__.py`
      `__version__`（唯一版本源）、`pyproject.toml`、README
      「当前版本」、控制台页脚（自动注入，打开控制台确认）。
- [ ] `CHANGELOG.md` 已补本版条目（新增/变更/已知未开启）。
- [ ] README 测试基线已更新为最近一次 Windows 全量结果。
- [ ] `docs/USER_MANUAL.md` 命令速查与新工具同步；
      `docs/AGENT_RUNTIME.md` 已记录本轮。

## 2. 测试与自检

- [ ] staging（Linux）全量：与基线失败清单逐项对比零新增
      相关失败（Windows 依赖失败为既有项，flaky 单独重跑确认）。
- [ ] Cameron 电脑（Windows）全量：
      `set PYTHONPATH=src&& py -m unittest discover -s tests`
      全绿，记下测试数回填 README/CHANGELOG。
- [ ] `py -m compileall src tools tests` 通过。
- [ ] `py tools\doctor.py` 结论 ok（或 warn 均为已知项并记录）；
      有 fail 先按修复建议处理，不带病发布。
- [ ] `py tools\health.py` 健康分与问题清单已确认；
      `py tools\health.py verify-chains` 审计链完整。

## 3. 安全门复查（逐项确认仍为默认态）

- [ ] 模型传输硬禁用：`config/model_providers.json`
      `transport_enabled` 为 false，`py tools\model.py status`
      显示未发请求；无 key 写进代码/配置/文档。
- [ ] 网页抓取、代码沙箱默认禁用（config enabled=false，
      环境变量 XG_ENABLE_* 未长期设置），doctor 安全门区确认。
- [ ] 写策略范围未放宽：始终允许仅项目内小文本，代码/配置/
      技能/状态文件走人工审批，`.env`/密钥/隐藏路径永远拒绝。
- [ ] 插件/新装技能默认禁用；未启用角色只规划不执行。
- [ ] 生产 Listener/SCM 未启动、未安装；本地控制台仅手动运行
      且仅绑定 127.0.0.1。
- [ ] 交易仍为模拟：OKX 无 key、传输禁用、无实盘路径被开启，
      提币权限永不开启。
- [ ] 密钥扫描：包内无 .env/私钥/证书/.local_token，
      配置 JSON 无密钥值（export 清单 excluded 计数已核对）。

## 4. 打包与校验

- [ ] `py tools\export_package.py` 导出到 `data\releases\`，
      核对文件名含版本号、文件数与排除统计合理。
- [ ] `py tools\export_package.py verify <zip>` 校验通过
      （逐文件 sha256、无 data/、无密钥/隐藏文件）。
- [ ] 旁置 `.zip.sha256` 与 zip 一起留存/分发。
- [ ] 干净目录试解压：`py tools\quickstart.py --no-demo` 与
      `py tools\doctor.py` 能跑（data/ 缺失只应 warn 不 fail）。

## 5. 备份与回滚

- [ ] 发布前 `py tools\backup.py create` 备份运行数据，
      `verify`/`drill` 通过（备份不含密钥）。
- [ ] 代码已同步 Cameron 电脑并推送 GitHub 仓库，
      三处（staging/电脑/GitHub）一致。仓库默认私有；改公开须
      Cameron 明确批准，且批准前完成全仓密钥/敏感信息扫描
      （2026-12-28 Cameron 批准公开供 GPT 审阅，扫描证据见
      docs/GPT_REVIEW_P0_P1.md；未经批准不得改权限/删仓/
      重写历史）。
- [ ] 回滚路径明确：上一版 zip + 备份恢复（恢复先预览清单+
      确认码，停平台进程后再恢复）。

## 6. 发布后

- [ ] 向 Cameron 汇报：版本号、Windows 测试数、doctor 结论、
      包路径与 sha256、仍未开启项（真实模型/Listener/实盘）。
- [ ] 残余风险清单（SECURITY_AUDIT_R1/R2、PERFORMANCE_R1）
      有无新增待决策项，单独列出不顺带开启。
