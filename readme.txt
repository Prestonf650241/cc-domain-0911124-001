# 登记桥

处理签发机构的登记事件、授权范围和更正历史。接收序列与提交位置分别记录，消费者按已提交顺序取数；登记支持业务生效时间和系统知识截止查询。

演练包含乱序登记、暂停恢复、跨机构比对及消费者确认。

主要代码位于 registry_bridge，按 feeds、ledger、query、reconcile 划分职责；tests 保存领域行为、边界及存储回归用例。命令接收严格 JSON，详细操作名与字段可通过对应帮助入口及 service 中的注册表查询。示例中的机构、客户、案件和测量均为本地合成记录，不涉及真实个人资料。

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
