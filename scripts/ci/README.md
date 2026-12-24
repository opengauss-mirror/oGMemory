# 默认 A 模式发布验收

ARM64 Docker 节点的独立 Pipeline 使用 `scripts/ci/Jenkinsfile.default-a`，已有 Jenkins 作业也可在安装测试依赖后运行 `scripts/ci/test-default-a.sh`。脚本按摘要启动发布镜像，省略兼容参数创建一次性业务库，生成 JUnit 报告，结束后移除实例和卷。多网络节点可用 `OGMEM_CI_NETWORK` 选择测试网桥。

验收在历史布局上写入记忆、归档、用户密钥和待投影事件，分别在两个新 Python 进程中启动服务。第一次启动检查升级、积压消费和向量检索；第二次检查数据、事件回执和向量数量。图投影和回执 SQL 另外通过现有集成用例验证。

设置 `OGMEM_CI_RECEIPT_MATRIX=1` 可另外在 PG、B、C 模式执行回执测试；发布 Pipeline 默认开启。
