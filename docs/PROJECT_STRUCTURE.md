# 项目结构

- [AUDIT.md](../AUDIT.md) 是当前入口，给出证据边界、复核结果与阻断问题。
- [DECISIONS.md](DECISIONS.md) 记录分级和判别实验。[开发计划](../DEVELOPMENT_PLAN.md) 划分 P0–P6。
- [规格索引](SPEC/INDEX.md) 记录复核命令、证据字段与冻结要求。[实施日志](LOGS/2026-12-27.md) 记录本轮操作。
- [audit.py](../audit.py) 读取本地三套归档并输出四张汇总表。[tests](../tests/) 仅依赖标准库即可检查公开快照和清单异常。
- [evidence](../evidence/) 只存派生证据，不含源行情、逐笔订单与账户信息。无交易执行模块。

## P1 本机治理

- [操作与限制](SPEC/P1.md) · [命令行](../ts3/__main__.py) · [测试](../tests/test_governance.py)
- [catalog.py](../ts3/catalog.py) 核验三项目来源和市场日历。[policy.py](../ts3/policy.py) 处理日期、别名、样本用途和可用时点。[ledger.py](../ts3/ledger.py) 管理本机 SQLite 事务、占用和结果。
- .local 为本机状态目录，禁止提交。原始归档留在前代项目。
