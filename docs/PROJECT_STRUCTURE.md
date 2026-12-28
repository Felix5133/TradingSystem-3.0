# 项目结构

- [AUDIT.md](../AUDIT.md) 是当前入口，给出证据边界、复核结果与阻断问题。
- [DECISIONS.md](DECISIONS.md) 记录分级和判别实验。[开发计划](../DEVELOPMENT_PLAN.md) 划分 P0–P6。
- [规格索引](SPEC/INDEX.md) 记录复核命令、证据字段与冻结要求。[实施日志](LOGS/2026-12-27.md) 记录本轮操作。
- [audit.py](../audit.py) 读取本地三套归档并输出四张汇总表。[tests](../tests/) 仅依赖标准库即可检查公开快照和清单异常。
- [evidence](../evidence/) 只存派生证据，不含源行情、逐笔订单与账户信息。不含实盘模块。

## P1 本机治理

- [操作与限制](SPEC/P1.md) · [命令行](../ts3/__main__.py) · [测试](../tests/test_governance.py)
- [catalog.py](../ts3/catalog.py) 核验三项目来源和市场日历。[policy.py](../ts3/policy.py) 处理日期、别名、样本用途和可用时点。[ledger.py](../ts3/ledger.py) 管理本机 SQLite 事务、占用和结果。
- .local 为本机状态目录，禁止提交。原始归档留在前代项目。

## P2 A 股研究闭环

- [使用说明](SPEC/P2.md) · [复现结果](P2_RUN.md) · [公开分档汇总](../evidence/p2.csv)
- [p2.py](../ts3/p2.py) 负责登记、历史回放与本机批次输出。[market.py](../ts3/market.py) 处理行情、财报和公司行动。[factors.py](../ts3/factors.py) 计算时点因子，[portfolio.py](../ts3/portfolio.py) 产生四档月度目标。
- [execution.py](../ts3/execution.py) 模拟成交并生成现金、持仓及委托。[tax.py](../ts3/tax.py) 叠加 FIFO 红利税。[reconcile.py](../ts3/reconcile.py) 独立重建账户，[p2_audit.py](../ts3/p2_audit.py) 验证清单与两套基准。
- [P2 测试](../tests/test_p2.py) 需要 [P2 依赖](../requirements-p2.txt)。.local/p2 只保存本机明细，不进 Git。

## P3 统一账户和风险诊断

- [批次与相位](../ts3/p3_runs.py)、[统一账户](../ts3/p3.py) 复用 P2 的行情、撮合及核账。P3 和 P4 沿用现金扣税。本地目录为 .local/p3。
- [指数代理](../ts3/p3_risk.py)、[双腿核算](../ts3/p3_carry.py)、[回归测试](../tests/test_p3.py) 和[结果](P3_RUN.md)。

## P4 候选冻结

- [RC1 契约](SPEC/P4.md)、[冻结报告](P4_RUN.md)、[机器可读摘要](../evidence/RC1.json) 和[本轮日志](LOGS/2026-12-28.md)。
- [rc1.py](../ts3/rc1.py) 固定研究约束及数值判定。[p4.py](../ts3/p4.py) 管理证据复核、一次性冻结和快照核验。[回归测试](../tests/test_p4.py) 检查边界、漂移与重复冻结。
- 本机只读副本位于 .local/p4/批次号，引用 P1 原有 SQLite 台账。公开库不含行情、信号、逐笔成交或持仓。

## P5 独立样本验证系统

- [研究端预检](../ts3/p5.py) 核实冻结身份和历史边界。[演练台账](../ts3/p5_custody.py) 处理预置清单、独占登记和回执。
- [验证引擎](../ts3/p5_engine.py) 对规范化数据计算 24 个月选股、配对回放与独立核账。[合成演练](../ts3/p5_demo.py) 只写 .local/p5-demo/批次号，正式入口关闭。
- [测试](../tests/test_p5.py) · [规格](SPEC/P5.md) · [预检结果](P5_RUN.md) · [本轮日志](LOGS/2026-12-28.md)

## 独立保管端

- [安装预检](../custody/Install-Archive.ps1)、[受限任务入口](../custody/Invoke-Archive.ps1)、[拒绝访问验收](../custody/Test-ResearchBoundary.ps1) 与 [Python 标准库归档器](../custody/archive.py) 独立于研究代码。私有目录、审批、归档数据库及心跳均不得进入仓库。
- [规程](SPEC/CUSTODY.md) · [本机预检](CUSTODY_RUN.md) · [专项测试](../tests/test_custody.py)

### 本机空库技术验收

- [本机恢复与任务验收](../custody/Resume-Lab.ps1) 由提权管理员检查账户和运行时、复查批处理登录权、注册及校验禁用任务。[保管员自注册](../custody/Register-LabTasks.ps1)及[原生注册检查](../custody/Register-LabNative.ps1)均被 Windows 拒绝，不要重复运行。仅限当前这组已核验二进制和空投递目录。详见[本轮日志](LOGS/2026-12-28.md)。
- [前台空库验收](../custody/Start-EmptyLab.ps1) 为历史备用入口，两项后台任务启用期间不得并行运行。禁止投放任何审批或样本。
- [管理员限定更新器](../custody/Update-AdminRegistration.ps1) 校验本机旧脚本与替换版本。[注册分支测试](../tests/Test-CustodyRegistration.ps1) 使用模拟任务目录，不写策略或任务。
