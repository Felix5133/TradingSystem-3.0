# RC1 独立保管与归档规程

2026-12-28 · [安装脚本](../../custody/Install-Archive.ps1) · [受保护入口](../../custody/Invoke-Archive.ps1) · [归档器](../../custody/archive.py) · [隔离验收](../../custody/Test-ResearchBoundary.ps1) · [本轮检查](../CUSTODY_RUN.md)

## 边界

研究端只保留代码和合成测试。未来资料由独立保管方取得，独立管理员检查来源、时点、交易日历、血缘、修订及交付摘要，在受信机器上投放。禁止研究员提前打开、下载、预览、同步、导出新行情或在其他项目中使用该窗口。研究员若有本机管理员权限，应选用研究员无管理权的独立主机。管理员、保管人和可信交付方属于信任边界。各项目须持续申报新增接触，任何工具都无法自动发现未申报的接触。

保管端仅逐块保存交付字节与核验完整性，不解析行情、不计算收益、不访问网络、不读取研究端数据库和交易凭据。计划任务由提权管理员注册，以普通账户 QuantVerifier 运行。优先 S4U，仅在实际注册返回 0x80070005 时允许使用 Password。两种方式都只处理本机文件。Password 登录不具备 S4U 的网络访问限制，不能以此推断网络隔离，正式使用前须另验。相关限制见 [Microsoft Task Scheduler 登录类型](https://learn.microsoft.com/en-us/windows/win32/api/taskschd/ne-taskschd-task_logon_type)。保管库完全独立于 P1 研究登记与 P5 演练台账，无真实验证启动或导出接口。即使归档齐全也只能等待复核。

## 本机技术验收的管理员注册（2026-12-28 修订）

本机已存在账户和目录，使用[管理员续装入口](../../custody/Resume-Lab.ps1)；禁止再运行原来的自注册脚本。仅允许已审核的本机 PowerShell、Python、归档器、入口摘要和空投递目录。现有 ACL、管理员组、普通用户组、二进制与工作脚本不作变更。整个过程不接收样本，任务默认禁用。

1. 管理员在保护目录核对修订后的脚本及审批摘要。旧部署可用[限定版本更新器](../../custody/Update-AdminRegistration.ps1)，通过 -SourceDirectory 指定已审查的 custody 源目录。更新器核对旧版本并备份为 .prior 后更新。更新器自动进入 Prepare，不能与旧安装程序重复执行。
2. Prepare 先检查 ACL、SID、账户状态、空目录和任务冲突。启用账户，仅向对应 SID 补 SeBatchLogonRight，已存在则不重复授予。执行 gpupdate /force 后复查；拒绝策略命中、权限消失或刷新失败则停止。管理员检查本地和上级拒绝策略，禁止删除其他成员。参见 [LsaAddAccountRights](https://learn.microsoft.com/en-us/windows/win32/api/ntsecapi/nf-ntsecapi-lsaaddaccountrights)。
3. 优先由管理员通过计划任务 COM 接口注册 S4U。只有创建时的 0x80070005 触发安全密码输入。记录原始 HRESULT 和 Operational 日志是否开启，不改日志设置。密码只在受保护的管理员交互窗口输入，使用 SecureString 接收，提交给 Windows 注册接口时须在进程内短暂转换，脚本不将密码写入文件、命令行、任务参数或日志。凭据持久化由 Windows 负责，密码更改后需要重新核实任务。参见 [任务安全上下文](https://learn.microsoft.com/en-us/windows/win32/taskschd/security-contexts-for-running-tasks) 与 [任务注册接口](https://learn.microsoft.com/en-us/windows/win32/taskschd/taskfolder-registertaskdefinition)。
4. 管理员用 Resume-Lab.ps1 -Stage Check 复查两项处于 Disabled、Limited、同一登录模式、固定 SID/本地账户、时间、命令和工作目录。Check 不启动任务。部分已有或异常任务先停下检查，不自动覆盖已有任务。只有另行批准空库启动时才使用 Start，先关闭旧的前台会话。
5. 失败保留批处理权限检查结果与已创建的禁用任务，先核对实际状态。回退时仅移除本轮明确新增的授权，原有授权不得删除；如需恢复脚本，复核备份摘要后由管理员恢复。保留账户、台账和历史。

## 独立管理员操作

1. 单独审查安装脚本、归档程序、入口、Python 和 PowerShell 运行时及依赖。使用仅管理员能写入的本机安装源和运行时，确认系统时间和计划任务时区。先在隔离测试主机用 PowerShell 7.2 以上预检，生产机与测试机分开。保持 Git 文件原字节。校验安装脚本所处的可信提交，另外独立核实打印的包摘要，不能从未受信目录自动接受新摘要。
2. 预检只显示条件，不安装。下列第二条仅供独立管理员在审批完成后使用。运行时示例为 Program Files 下受保护、含 SQLite 标准库的 CPython 3.10。包摘要为 archive.py、Invoke-Archive.ps1 的大写十六进制 SHA256 依次拼接后再对 ASCII 求 SHA256。只在受保护会话交互设置保管人密码，不在参数或日志传密码。

       ./custody/Install-Archive.ps1 -WhatIf
       ./custody/Install-Archive.ps1 -PythonExe $trustedPython -PythonSha256 $approvedPythonHash -ReviewedPackageSha256 $approvedPackageHash

3. 安装程序拒绝占用既有账户、目录和同名任务。先创建禁用的本机普通账户 QuantVerifier，在 ProgramData 下同名私有目录建立不继承的 ACL。仅 SYSTEM 和 Administrators 完全控制，QuantVerifier 对 bin、approval、inbox 只读执行，对 state、health 可修改。安装时校验 ACL 和程序摘要，先启用账户、授予并复核批处理登录权，再由管理员注册两个禁用任务。异常时停止，由独立管理员核查残留，不覆盖旧内容。研究端不参与安装或持有验证员身份。
4. 保管员在受保护的 bin 中以 QuantVerifier 身份执行以下命令。Init 只允许在全空的 state 下执行一次。Tick 没有审批时应返回 WAITING_PLAN。Status 只检查心跳。必须验证文件所有者与 ACL，新增子项仅继承所在私有目录的授权，不能把带原 ACL 的交付文件直接移动进来。

       ./Invoke-Archive.ps1 -Action Init
       ./Invoke-Archive.ps1 -Action Tick
       ./Invoke-Archive.ps1 -Action Status

5. 真实交付前，由保管方先确认五个目录各有 isolation.probe。研究账户在自己的审查副本运行下式。它只对空白探针做枚举及只读、只写打开尝试，不写内容。身份不符、目录缺失、读写任一成功都不可通过。另由管理员确认研究账户无权修改任务、运行环境、审批或验证账户。跨机器隔离时由管理员另验网络与共享边界。

       ./custody/Test-ResearchBoundary.ps1 -ExpectedResearchSid $reviewedResearchSid

6. 独立测试机完成正向归档、权限拒绝、断电恢复、备份还原、批处理登录权和计划触发验收。生产机需再次确认权限、批准窗口和备份方案，再由管理员启用 QuantVerifier-A01-Archive 与 QuantVerifier-A01-Health。归档每日主机当地时间 20:30，健康检查每日 09:00，错过时补跑，同任务不重入。月份以北京时间判定。未批准前保持禁用。没有消息外发，管理员需在独立主机检查任务最近运行记录和日志。

## 交付契约

所有控制文件为严格 UTF-8 JSON，键唯一。日期用 YYYY-MM-DD，月份用 YYYY-MM。以下为结构示意，不是实际窗口审批。保管人须独立确定至少 61 个预热交易日和 24 个全新完整交易月。审批和第一次登记必须在预热月开始之前。不得追认已过去的窗口。

- approval/plan.json 唯一键为 version、lock、market、source、approved_on、warmup、first、months。值分别为 A01-RC1、[RC1 摘要](../../evidence/RC1.json)中的 lock_sha256、ashare、保管方源标识、批准日期、预热首月、验证首月、整数 24。首次登记后不得更换。预热月严格晚于已见上界且早于计分月。
- approval/review.json 唯一键为 plan、reviewed_on、last_seen、isolated。plan 为批准文件的规范化摘要，计算方式为 Python 的 json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False) 后按 UTF-8 求 SHA256。后续三项为独立复核日期、全项目接触的最晚日期和隔离确认布尔值。日期不能倒退，last_seen 不早于 2026-11-30，不能触及预热。每个新月结束后更新，最长有效期 31 天。失去隔离或撤回已登记复核即阻断。
- inbox/YYYY-MM/ 严格包含 bars、benchmark、shares、annual、quarters、industries、dividends 七个以 .parquet 结尾的文件。每月独立目录。交付人须在隔离端核实真实标的、原始时间、修订历史和日历。归档器仅检查分片身份、非空及字节完整性，不证明内容真实或数据齐全。
- 文件就绪后，独立管理员最后原子投放 approval/YYYY-MM.json，唯一键为 plan、period、sha256，依次为计划摘要、对应月份、七项小写 SHA256 字典（键不带后缀）。摘要须由可信来源独立核实。没有月票不读该月，未结束月份不读，缺月不跨越。票据永久保留，禁止同一份 bars 换月重投。

## 健康检查和故障处理

state/archive.sqlite3 存储计划、月票、分块内容和追加式检查记录。每次重新计算既有分块摘要，再事务性追加新交付。断电未提交的交易由 SQLite 回滚。相同已归档月份不重复写入。冲突、篡改、链接、越界或已知污染会保留 QUARANTINED；停用任务并调查，不自动复位。缺库不重建。硬盘、系统级权限和整库回滚仍需独立管理员与外部不可改写备份控制。程序内触发器不能约束恶意管理员。

health/health.json 仅包含版本、UTC 心跳、状态、到期月份数、归档月份数、验证锁和部署禁令，不含价格、持仓、回测结果或文件摘要。仅保管侧可读。计划任务退出码 0 表示等待月份或已按期归档，2 表示需关注，3 表示程序或校验失败。权限检查异常同样按非零处理。两项任务都停跑时必须由独立的运维监控检查最近执行时间。

|状态|操作|
|---|---|
|WAITING_PLAN / WAITING_MONTH|等待独立批准或下个完整月|
|REVIEW_REQUIRED / MISSING|复核跨项目接触记录、补齐前序交付|
|ARCHIVED|已归档当前应收月份，未验证策略|
|STALE / FAULT|心跳超 36 小时、时钟倒退或环境异常，检查调度和存储|
|QUARANTINED|关闭任务，保留历史，交独立管理员处理|
|SEALED_PENDING_REVIEW|交付数量达到计划，仍须独立核实内容、权限及一次性验证条件|

回退只停用任务、停止新交付。隔离保存原件、历史、审批、备份和故障证据，不删除、不解锁、不重建消费预算。正式 P5 仍关闭。
