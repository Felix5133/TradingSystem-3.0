# 项目结构

- [AUDIT.md](../AUDIT.md) 是当前入口，给出证据边界、复核结果与阻断问题。
- [DECISIONS.md](DECISIONS.md) 记录分级和判别实验。[开发计划](../DEVELOPMENT_PLAN.md) 划分 P0–P6。
- [规格索引](SPEC/INDEX.md) 记录复核命令、证据字段与冻结要求。[实施日志](LOGS/2026-12-27.md) 记录本轮操作。
- [audit.py](../audit.py) 读取本地三套归档并输出四张汇总表。[tests](../tests/) 仅依赖标准库即可检查公开快照和清单异常。
- [evidence](../evidence/) 只存派生证据，不含源行情、逐笔订单与账户信息。无交易执行模块。
