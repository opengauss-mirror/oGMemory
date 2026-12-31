# FAISS 本地向量索引

[后端总览](README_zh.md) · [English](faiss_en.md)

FAISS 在本机 CPU 上检索向量。SQLite 将向量和元数据保存在索引目录的 `index.sqlite3` 中。正文和会话仍由 SQL 或 AGFS 保存。

原生 Windows 仅支持在 Python 中手动使用 FAISS 索引。向导可以安装依赖、验证索引并保存配置，但不会启动本地服务。要通过 `ogmem` 启停服务，请在 Linux 或 WSL 内安装和运行。

Python 的 SQLite 必须支持 WAL、`json_each` 和 `json_extract`。向导和手动初始化都会检查 JSON 功能。如果缺失，请使用链接了支持 JSON 的 SQLite 的 Python 环境。

安装向导在 `local` 和 `headless` 模式下支持 FAISS。要搭配 [AGFS](../../../agfs/README.md) 使用，先准备好 AGFS，再运行以下命令。使用默认的 SQL 主存储时请省略 `--storage-backend agfs`。

```bash
ogmem onboard --mode local --vector-db faiss --storage-backend agfs
```

选择 `faiss` 后，向导会自动选包。内置鲲鹏版 `1.8.0+kunpeng.1`（BoostKit v1.1.0 0002）需要 Linux aarch64、CPython 3.11 和支持 FP16FML、dotprod 的鲲鹏 CPU。系统须能加载 `libopenblas.so.0` 和 `libomp.so.5`，glibc 须提供 `GLIBC_2.34`，`libstdc++.so.6` 须提供 `GLIBCXX_3.4.30` 和 `CXXABI_1.3.13`。

向导在调用 pip 或 uv 前会校验内置 wheel 的 SHA-256，临时解出原生扩展，再用当前 Python 的独立子进程加载扩展并解析动态符号。加载失败或超时时，向导会直接选择官方包，跳过鲲鹏版安装。

如果环境不匹配、优化包安装失败或带过滤条件的检索自检未通过，向导会回退到 `.[faiss]` 指定的官方包。如果官方包安装失败或自检未通过，向导会中止。

FAISS 是独立可选依赖，`.[all]` 不包含它。直接安装 `.[faiss]` 使用官方包。锁文件中的 `faiss-cpu 1.16.1` 为 x86-64 和 ARM64 提供 CPython wheel，支持 Linux（glibc 2.27+ 或 musl 1.2+）、macOS 15+ 和 Windows（CPython 3.11–3.14）。macOS 14 和 glibc 2.17 的 Linux 没有该版本的兼容 wheel。如果无法安装，请升级系统或选择其他向量后端。

`uv sync --extra faiss` 会按锁文件重新安装官方包，覆盖鲲鹏优化包。需要恢复优化包时，请重新运行向导并选择 `faiss`。

手动配置时运行 `python -m pip install -e '.[faiss]'`，在 `config/ogmem.yaml` 中设置以下字段，并按嵌入模型的实际输出调整维度。

```yaml
vector_db:
  type: faiss
  dimension: 1024
  faiss_persist_dir: .ogmem_data/faiss
```

向导支持 `--faiss-persist-dir` 指定目录。也可使用 `VECTOR_DB_TYPE=faiss` 和 `FAISS_PERSIST_DIR`，YAML 中的显式配置优先。使用本地可写目录，并确保访问同一索引的进程指向同一目录。

从仓库子目录运行向导时，安装项目和解析相对索引路径都以项目根目录为准。若启用了 `retrieval.mode: vector_free`，请先将模式改为 `default`。向导保存配置前会检查目录的可写性和已有索引的维度。更换嵌入维度时，请指定新目录并重建索引。校验失败会保留原配置。

索引中含有记忆文本，请使用专用的私有目录。Linux 和 macOS 上，索引目录须属于当前用户且权限为 `0700`，数据库及其 WAL、SHM 和回滚日志文件须属于当前用户且权限为 `0600`。新建时会设置私有权限。旧索引权限不符合要求时，请先停止所有访问该索引的进程，确认归属并修正权限后重试。原生 Windows 下请用 NTFS 访问控制限制目录访问。

切换后端不会自动复制旧索引。已有数据需要重建索引。Docker Quickstart 仍使用 openGauss 或外部 Milvus。

### 本机验证

安装依赖后，在仓库根目录运行以下命令。脚本使用临时目录和合成向量，无需启动服务或调用嵌入模型。

```bash
python -m scripts.benchmark_faiss --rows 10000 --dimension 1024 --queries 100
```

结果包含写入耗时、重开后首查耗时、热查询 P50 和 P95、单条更新后的查询耗时，以及与同范围 NumPy 精确余弦搜索对比的 Recall@10。第 10 名出现并列时，任一同分记录均可占用剩余名额，漏掉更高分记录仍会扣分。首查包含内存索引构建，保留操作系统文件缓存。

每个查询进程在首次命中候选记录时加载完整的 `IndexFlatIP`，按归一化向量的内积做精确检索。SQLite 先筛选账号、所有者和业务条件，再由 FAISS 在候选范围内取前 K 条。写入后，下次查询会核对行号并同步变更。每个进程仅向量就约占 `记录数 × 维度 × 4` 字节，建议先按目标数据量在本机测试。
