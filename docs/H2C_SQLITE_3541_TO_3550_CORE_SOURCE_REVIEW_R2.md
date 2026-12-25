# H2-C SQLite 3.54.1 → 3.55.0 核心源码逐文件审查 R2

日期：2026-12-20  
范围：只读比较 Git 镜像中的两个固定 commit；本轮仅新增审查记录，不修改 SQLite 源码、平台实现或测试代码。

## 1. 固定输入与证据边界

- 仓库：`sqlite/sqlite`
- 3.54.1 Git 镜像 commit：`57520227c95396ce39ba6ecaac8d475b78dd3964`
- 3.55.0 Git 镜像 commit：`65ceee7c97b1ec3db2c2e76a78f3c254abc1d473`
- 上述是 Git 镜像 commit，不替代官方 SQLite Fossil manifest / manifest.uuid / verify-source 身份验证。
- GitHub 返回的文件内容按两个 commit 固定 ref 读取；以下记录文件 blob SHA，可供后续复核。

## 2. 本轮已逐项检查的源码文件

| 文件 | 3.54.1 blob | 3.55.0 blob | 初步审查结论 |
|---|---|---|---|
| `src/wal.c` | `77161f3df91ff37fe5174a64c3e5c9062707bba7` | `9ede17c6c79268e70ea9685883ba4d5333a7375b` | WAL frame 写入顺序、只读 SHM header race、recovery checksum seed、snapshot salt 比较均有变化；需要原生 VFS/WAL 故障测试 |
| `src/pager.c` | `b32759448f55f06690c090ff69b86d62edea70c1` | `2687b12352d12b0efa02bdb3191ab49b74a7d43b` | super-journal 跨有符号/无符号 char 兼容、TEMP journal、mmap 生命周期及 batch atomic write 顺序变化 |
| `src/btree.c` | `420ba409ce64aa75b5b658545c464f06f62b5555` | `aa6a0d4c2a2ed68b0774ebba2777d1c90967a372` | 损坏页 fail-closed、incrblob cursor restore、secure-delete 清零、overflow 边界及整数溢出防护变化 |
| `src/vdbeblob.c` | `a15fec6c4827ff62ca034b93fe1f9ce1044ab84d` | `dfd1c9cca13840aec6e7322038291c3184bc3656` | partial-index 谓词列禁止增量写；rollback 后 SQLITE_MOVED 触发重新定位并重算 BLOB offset/length |
| `src/pragma.c` | `d87e75c6e727a5159f85c325624368d255bb8d76` | `b83a928461084cf430f7c703d0a9c1b27d4d636d` | integrity_check 增强 partial-index 行数核对及 cursor column cache 恢复；temp_store 变更检查 backup 状态 |
| `src/sqliteLimit.h` | `ff67a3df1e7219f4e515b366e2db9258c723ad53` | `6a1e48b8358cfce6127df3528a5bb5f68cedd6d4` | 新增 SQLITE_MAX_CTES，默认 50000，防止嵌套 CTE 产生指数级 cursor 资源消耗 |
| `src/sqlite.h.in` | `38432a75b0c842b9e03e9fb4d939e1067f274950` | `4411cc1d0f6caeaa666797deeb38948a692ed6fc` | 新增 SQLITE_LIMIT_CTES=15；FP_DIGITS DBCONFIG 明确变成 no-op；新增 debug VDBE trace 配置 |
| `src/main.c` | `c7642d413aa9aabb194ceb286818b57398dc2564` | `57159200417875b8609ba01ea120ad99cdf37846` | CTE hard limit 接入；FP_DIGITS 改由 test-control 提供；sleep 毫秒值上限钳制；test-control 参数扩展 |
| `src/select.c` | `c1609d9dae05c9c5d5fbf676e49ed92f91081334` | `7171e83f5cf2bea8791997fb52ec6233e5410224` | 大范围 planner/compound SELECT/outer join/CTE/排序器变化，需单独拆分继续审查，当前未关闭 |

本轮已对上述文件取得完整内容并执行逐行差异比对；`select.c`虽已定位主要改动区，但因变化量大，尚未完成逐 hunk 语义审查。

## 3. WAL 关键变化与安全含义

### 3.1 WAL frame 写入顺序

普通 frame 现在先写 page data，再写 frame header；但若 frame 横跨 sync point，则保留 header/data 的特殊顺序，以确保 sync point 之前/之后的写入顺序约束不被破坏。

源码注释明确区分 process exit 与 power-loss/system crash：本修改降低进程退出场景下依赖 checksum 识别 stale page 的需求；掉电/系统崩溃仍依赖 checksum，源码将 checksum 碰撞风险视为极低。不能据此推导自定义 VFS 已满足持久化顺序。

实施门槛：
- 固定 SQLite source ID 和编译选项后，逐条核验 `xWrite` 的拆分、`xSync` 的触发偏移与 flags。
- 在自定义 VFS 中记录实际 write/sync 序列，覆盖 frame 完全位于 sync point 前/后、恰好跨越 sync point、I/O 部分失败。
- 执行进程终止、OS 崩溃/掉电模拟和 WAL recovery 测试；只跑 Python 平台测试不构成证据。

### 3.2 只读 WAL-index header race

只读 SHM 分支在成功取得共享 WRITE_LOCK 后，不再立即返回 SQLITE_READONLY_RECOVERY，而是重试读取 header；仅当锁内重读仍失败才报告 recovery。另一个只读 read-mark 选择分支在没有可用 read mark 时执行 SHM barrier 并比较当前 header 与已读取副本：header 未变化返回 SQLITE_READONLY_CANTINIT，若发生变化则返回 WAL_RETRY 让上层重试。

这属于并发竞态处理改进，不是对 VFS barrier 的豁免。自定义 VFS 的 `xShmBarrier` 仍必须实现可验证的内存屏障。

### 3.3 Recovery checksum 与 snapshot salt

- WAL recovery 在没有已提交 frame 时，将 frame checksum chain 初始化为 WAL header checksum；避免空提交前 recovery checksum seed 未初始化。
- recovery frame buffer 新增显式清零。
- snapshot compare 将 salt 作为大端字节读取，并以有符号差比较，处理随机 salt 从 0xffffffff 回绕到 0 的情况。

待测：空 WAL/无 committed frame、首个提交 frame、截断 WAL、无效 frame、salt 回绕边界、跨进程 snapshot 比较及不同端序构建。

## 4. Pager / B-tree / incremental BLOB 关键变化

- super-journal checksum 同时接受历史 native signed-char 和 unsigned-char 两种解释，目标是跨不同 char signedness 平台恢复兼容；写入格式未改。
- TEMP database 不应写入 super-journal；TEMP commit flush 新增状态检查，避免未修改事务把之前残留 dirty page 错误标记为 clean。
- super-journal 已不存在时将 journalOff 设置为 journal 文件长度，使结束事务路径截断/清零 stale journal。
- batch atomic write 新 journal 创建后先 sync journal，再写数据库页。
- `SQLITE_MOVED` 表示 incremental BLOB cursor 已恢复到保存位置，但没有读取任何 payload；调用方必须重算 row 内 BLOB offset 和长度后重试。若 row 已不存在则返回 SQLITE_ABORT。
- `sqlite3_blob_open()` 的写句柄现在也检查 partial-index WHERE 表达式引用列；该列决定行是否属于 partial index，不能通过 incremental BLOB API 修改。
- B-tree 增加 overflow pointer / page-count 检查，并将 overflow 数量计算提升到 u64，降低损坏数据库导致整数溢出或越界访问的风险。
- secure-delete 快速路径增加对新分配页及未分配 cell gap 的清零；需确认所有相关编译宏和路径都被测试覆盖。

对应测试已观察到：
- `test/incrblob.test` 增加 rollback/savepoint 导致 blob 长度或前置列布局变化、row 删除、列类型变化和 cursor restore 的回归用例。
- `src/vdbeblob.c` 中 SQLITE_MOVED 的处理与上述测试逻辑对应。
- 尚未完成 SQLite 上游 TCL/C 测试运行。

## 5. CTE 资源限制与 API 语义

- 新增 `SQLITE_LIMIT_CTES`（编号 15），编译期默认 `SQLITE_MAX_CTES=50000`。
- 代码在 CTE 展开/分配 cursor 时按连接级 limit 拒绝超过上限的输入；0 表示关闭此限制，因此生产配置不得设置为 0。
- 上限 50000 是上游默认值，不等于适合 Guardian 的安全值。Guardian 必须根据允许的 SQL 形态设置显著更低的运行时上限，并同时约束 SQL 长度、表达式深度、连接项、递归深度、执行时间和内存。
- `test/with2.test` 新增 CTE 限制和 0 禁用行为测试；当前仅检查测试源码，未执行 TCL suite。
- `SQLITE_DBCONFIG_FP_DIGITS` 自 3.55.0 起为 no-op；测试专用 `SQLITE_TESTCTRL_FP_DIGITS` 替代。应用不得依赖该 DBCONFIG 改变浮点转文本行为。

## 6. integrity_check 与 pragma 变化

`pragma.c` 对 integrity_check 增加 partial index 的完整性核对：逐行检查符合 partial-index WHERE 的记录是否存在对应 index entry，并比较满足谓词的行计数与 partial index 实际 entry count，以发现缺失及多余条目。输出错误行后重新读取 cursor column，避免 OP_ResultRow 使 cursor column cache 失效。

另外，修改 TEMP storage 时若临时 B-tree 正在 backup，现会拒绝变更。

这些属于正确性/一致性强化；需增加 partial-index predicate 为 NULL/数值/表达式、复合索引、WITHOUT ROWID、quick_check 与 integrity_check 对照测试。

## 7. 本轮风险分级

- P0：本轮已审源码未确认可利用的 P0 缺陷。
- P1 OPEN：WAL 新写入顺序及只读 SHM race 尚未在 Guardian 自定义 VFS / Windows 原生锁与共享内存实现上验证；SQLite 官方 Fossil 身份、amalgamation/header/source ID/compile options pin 尚未完成；上游 TCL/C 测试未执行；`select.c` 大范围变更尚未逐 hunk 审完。
- P2 OPEN：本轮仅检查了核心文件子集；完整 64 个 src 变化文件、407 个 changed blob 语义审查未完成；测试新增/变更文件与每个源码 hunk 的映射矩阵尚未封闭。

## 8. 下一步审查顺序

1. 继续拆分 `src/select.c`：compound SELECT、ORDER BY/collation、outer-join strength reduction、subquery flattening、WHERE push-down、sorter references、CTE materialization。
2. 审查 `src/sqliteInt.h`、`src/prepare.c`、`src/vdbe.c`、`src/expr.c`、`src/where*.c` 等剩余核心变化。
3. 将 partial-index integrity_check、B-tree secure-delete/overflow、WAL recovery 对应的新增/变更上游测试逐一映射。
4. 获取并封存完整 recursive tree API 原始响应，再独立复算 2290/2332 entries 和 471 条变化路径。
5. 完成官方 Fossil manifest / `manifest.uuid` / `make verify-source`、`sqlite3.c` / `sqlite3.h` hash 与编译选项 pin。
6. 在获得用户对源码获取和工具链的明确批准后，再进行 SQLite 官方 TCL/C suite 与 Windows VFS 原型测试。

## 9. 生产边界

本轮只读读取公开 Git 镜像源码并新增审查文档。未下载 SQLite 源码包、未安装 Fossil/MSVC/Windows SDK/TCL、未更改 PATH 或系统配置；未修改 SQLite 生产源码、Guardian 代码、ACL、防火墙、端口或服务；未接入真实 API、凭据或交易。3.55.0 仍为候选版本，不是最终 source pin，H2-C 整体仍 FAIL / OPEN。
