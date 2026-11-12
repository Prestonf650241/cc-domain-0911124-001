# 登记桥

处理签发机构的登记事件、授权范围和更正历史。接收序列与提交位置分别记录，消费者按已提交顺序取数；登记支持业务生效时间和系统知识截止查询。

演练包含乱序登记、暂停恢复、跨机构比对及消费者确认。

主要代码位于 registry_bridge，按 feeds、ledger、query、reconcile、analysis 划分职责；tests 保存领域行为、边界及存储回归用例。命令接收严格 JSON，详细操作名与字段可通过对应帮助入口及 service 中的注册表查询。示例中的机构、客户、案件和测量均为本地合成记录，不涉及真实个人资料。

## 可用率标准化比较

analysis 包提供可保存的跨签发机构可用率比较，避免把 holder 业务结构差异误判为治理成效。口径固定为：

- 可用：观察时刻登记处于 active 且授权范围未过期；暂停（suspended）与过期记录仍在分母，但不进分子。
- 分母：此前已登记且尚未撤销（revoked）的记录；撤销即离开分母并单独列示。
- 同一数据指纹在不同签发机构的登记分别计数，记录以（签发机构、资产标识）为准，事件条数不充当记录数。
- 按调用者选定的 holder 分层；首期冻结一个参照登记群体并生成固定权重，各期、各机构复用同一组权重。
- 同时给出粗率、固定权重直接标准化率，以及两期粗率变化的对称分解（层内变化 within_stratum_change 与构成变化 composition_change，二者在十进位精度内合计等于粗率变化，残差为零）。
- 参照层在某机构没有登记时，通过 incomparable_weights 显式暴露不可比权重，不补零、不重新归一化，标准化率留空；零分母在 zero_denominator 单独说明。
- 业务观察时间（observed_at）与当时已入账的知识截止（known_at）是两个独立时钟；过期是时钟条件，即使没有新事件也会改变可用状态。
- 每层保留分子、分母、记录、折叠所用事件标识与参照权重，可逐层追溯；迟到更正只生成新的比较，已保存比较不可变。

操作入口（经 service.call 或 `call` 命令）：comparison.build 仅计算、comparison.save 内容寻址保存并写审计链、comparison.get/list/verify 读取与校验。`availability` 命令可对 fixtures/availability_reversal.json 这组本地合成登记直接演练：其粗率排名在两期之间翻转，而固定权重标准化排名保持不变。

使用 Python 3.11.2 与标准库，无第三方包。运行无需访问外部服务或提供账号。依赖清单 requirements.txt 为空，.python-version 固定解释器版本。

在项目根目录运行：

```sh
python3 -m unittest discover -s tests -v
python3 -m compileall -q registry_bridge
python3 -m registry_bridge --db :memory: demo --fixture fixtures/demo.json
```

也可执行下面的统一检查，按顺序进行语法编译、领域回归和完整本地演练，任一环节失败即退出。运行写入均在临时目录或内存数据库，重复执行不需清理已有业务账。正常数据规模的检查可在 90 秒内完成。

```sh
sh scripts/check.sh
```
