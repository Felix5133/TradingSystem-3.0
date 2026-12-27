# 规格索引与复核协议

|条目|状态|
|---|---|
|[统一审计](../../AUDIT.md)及[策略处置](../DECISIONS.md)|P0 已实施，待用户验收|
|[P1 统一数据治理与跨项目样本隔离](P1.md)|本机 SQLite 版已实施，待验收，封存准入关闭|
|[P2 四档月频与税后账本](P2.md) · [结果](../P2_RUN.md)|已复现并独立核验，待用户验收|
|[P3 风险核账](P3.md) · [结果与限制](../P3_RUN.md)|统一账户已验，衍生品仅研究，待用户验收|
|[P4 冻结契约](P4.md) · [结果](../P4_RUN.md)|A01-RC1 研究冻结，待验收，P5 未运行|
|[候选开发计划](../../DEVELOPMENT_PLAN.md)|P5–P6 待实施，架构、持久化和准入变更须先确认|
|[项目结构](../PROJECT_STRUCTURE.md)与[日志](../LOGS/2026-12-27.md)|已登记|

## 两种检查范围

使用 Python 3.10 及 [P2 环境依赖](../../requirements-p2.txt)，在仓库根目录执行。核验公开快照、文档链接、清单失败处理和 P1 合成边界、并发与中断恢复行为，P2 选股、成交及独立核算、P3 现金扣税和 P4 冻结完整性与裁决边界。以下归档复核命令仅适用于 P0，P1 使用上表的独立入口。

    python -m unittest discover -s tests -v

有权限读取三套原始归档时才运行完整复核。实测 Python 3.10.4、pandas 2.2.3、NumPy 2.0.2、PyArrow 24.0.0。参数顺序固定，输出必须是归档外的新目录。命令不会导入或执行前代代码。

    python audit.py ORIGINAL_ROOT V1_ROOT V2_ROOT --out local-review

输入为各根目录的 experiments/实验编号、所列文档与 2.0 的 paper_desk/holdout/holdout_consumption_ledger.json。只读已有成果，不能恢复缺失输入。按文件摘要对比 local-review 与 evidence，差异须逐批说明，不自动覆盖已发布快照。归档后续新增实验也会改变台账。

## 证据字段

- [runs.csv](../../evidence/runs.csv) 含完整批次编号、研究族、终态、摘要匹配文件数、请求与终态标记摘要。verified 表示清单列出的文件一致，report_only 只核对报告，failed 与 unfinished 不计为通过。额外文件、未纳入原清单的协议及原始数据不据此背书。协议摘要为本次采集值。
- [metrics.csv](../../evidence/metrics.csv) 使用唯一编号前八位。收益和回撤为小数，净值按 1 加分期收益连乘，回撤取相对历史最高净值的最小变动。6ad0af03 改用账本权益除初始 10000，按起始月、币数、规则标识。history 指各实验研究区间，8d0fce4d、c7fca235、6c17cc42 切为 2020–2025 和 2026 年前九个月，其他批次沿用归档全段。仅 consumed 复算四小时夏普，去掉零收益锚点，均值除样本标准差乘以 √2190。未填字段不代表零。
- [correlations.csv](../../evidence/correlations.csv) 采用完全相同交易日的日收益 Pearson 相关。未做因果推断。
- [references.csv](../../evidence/references.csv) 记录前代报告、规格及关键实现的相对位置与 SHA256。报告中 R 指原版轮次，批次前缀可在 runs.csv 定位。跨项目择优带来的选择偏差不能由单个研究族的校正消除。

验证器检查关键账本权益与分期收益一致、日期严格递增、消费标识及复跑结果一致。数值核对绝对误差上限 1e-10，公开表保留九位小数。失败时保留已写的中间结果，以进程成功退出且四表齐全为完成标志。
