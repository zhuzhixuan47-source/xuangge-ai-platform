# H2-C SQLite 3.54.1 → 3.55.0 核心源码审查 R3：原始Blob证据与优化/测试映射

日期：2026-12-20  
状态：阶段性源码审查；SQLite 3.55.0 仍非最终source pin；H2-C整体FAIL / OPEN。

## 1. 固定输入与原始源码封存

仓库：`sqlite/sqlite`

- 3.54.1 Git镜像commit：`57520227c95396ce39ba6ecaac8d475b78dd3964`
- 3.55.0 Git镜像commit：`65ceee7c97b1ec3db2c2e76a78f3c254abc1d473`

本轮将两个commit中10个核心源码文件原始内容保存到项目隔离目录：

`audit_inputs/sqlite_3_54_1_3_55_0/{3.54.1,3.55.0}/src/`

路径清单：
- `src/select.c`
- `src/vdbe.c`
- `src/where.c`
- `src/wherecode.c`
- `src/whereexpr.c`
- `src/whereInt.h`
- `src/expr.c`
- `src/prepare.c`
- `src/resolve.c`
- `src/sqliteInt.h`

另封存4个变化测试文件的两个版本，以及7个3.55.0新增测试文件：

`audit_inputs/sqlite_3_54_1_3_55_0/{3.54.1,3.55.0}/test/`

原始文件来自GitHub Git镜像固定commit ref。使用Git blob规范独立重算SHA-1：
`SHA1("blob " + decimal(byte_length) + NUL + raw_file_bytes)`。

<badge>源码Blob独立复算 20/20 PASS</badge>

| 路径 | 3.54.1 Git blob SHA | 3.55.0 Git blob SHA |
|---|---|---|
| src/select.c | `c1609d9dae05c9c5d5fbf676e49ed92f91081334` | `7171e83f5cf2bea8791997fb52ec6233e5410224` |
| src/vdbe.c | `8cdbe572c5aada751ed27f2df5db350fcb2d3a22` | `d9636be1f95867027d1f7f211dad6755725a4d8b` |
| src/where.c | `b4a5b4cc4f43566883e0acf06e894538ebc47f72` | `edac5e1795864008fd5e49c57ce4b8245964132e` |
| src/wherecode.c | `995ebeca479464cb4c467f3294edbe599ae0ebcc` | `79209bb3705b49b3cf00854021ca8a1314a4488a` |
| src/whereexpr.c | `7fc6a301fc7cec18c7fea97f9d09035f7bb0a439` | `d6c35efbd4ce74288b09fc6519b82a10aa41e58b` |
| src/whereInt.h | `2199a8438ab5d016c2673d1a205acc1bf4ebaecf` | `cee7013a0ffa2ab7cced6052e9401111b39cc28a` |
| src/expr.c | `77363bfbea29ecd52270d3ace8aa2e74d834d52a` | `3258196de01f92ac83bdd227299fd1369c4ff134` |
| src/prepare.c | `19b5546076535c148b5bd4db81fbdaac10a45312` | `bb2418bba1664dbecbcd4734c90ba4a17db76a69` |
| src/resolve.c | `c949d3a9ba43bbf0d0b63d24d450178a619929af` | `df912a9ba3dac8d55c2e049e3a9f3c3f0fc59255` |
| src/sqliteInt.h | `141ac1088ae5a0136d4c7e3b6ecf55e17c02815b` | `0cd79e69030df5e52adac7b99ed20738e2200d35` |

### 测试Blob独立复算

<badge>测试Blob独立复算 15/15 PASS</badge>

| 测试文件 | 3.54.1 Git blob SHA | 3.55.0 Git blob SHA |
|---|---|---|
| test/join.test | `ff51fb6cf1339cb222ae6cc0efec8da7ba7229d6` | `826905d615921643217fa9856c3707471644ce35` |
| test/where9.test | `475788153247495df176ab3c0fb3c232518e2e3d` | `7ebfe3149bd5406e9815cd521046a7238da5fe8c` |
| test/with2.test | `9a002dd7c4a44953fa1c95bea7259c6436db327b` | `4ca4260af317291597e2f86e222e4fb8ec530c9a` |
| test/selectE.test | `1cabeff3702b4c686a7bc93187e608feec048312` | `3d78fa0a2cf2eeaed79f71147b81222c66bc2840` |

3.55.0新增测试：
- `test/havingtowhere.sql`: `f9262ff217679f55bbc5f7ff1dd58c29921ef7f4`
- `test/unionall3.test`: `7a0d4ea2a042ed557a16aa7b079e63ad68f547f0`
- `test/schemareset.test`: `90bbbdaec07d243d7bb1fda00dc191280854a5a6`
- `test/like4.test`: `712684063ba27f90c2a2d18bc8dfdc1ff0fbedcb`
- `test/sandbox1.sql`: `a1ee77f01a2a75ad5c84f439955f026ec079fbe5`
- `test/walroshm.test`: `710058b26716f3fc73cb7e8ec514716e11c08589`
- `test/atomic3.test`: `da71d0d2a773833c5755a031c18ee3b9fe8b480a`

以上SHA均从保存到本地的原始字节独立复算并与固定Git镜像commit文件blob SHA一致。该验证证明这些文件与指定Git镜像commit blob一致；不替代官方SQLite Fossil manifest真实性验证。

## 2. 逐文件差异量

以下由两个完整源文件逐行SequenceMatcher比对得到，changed_blocks为非equal块数量，changed_lines为差异块中旧/新行数之和；它是审查工作量指标，不是漏洞数量。

| 文件 | 旧行数 | 新行数 | 变化块 | 变化行数 |
|---|---:|---:|---:|---:|
| select.c | 9,127 | 9,491 | 80 | 494 |
| vdbe.c | 9,573 | 9,744 | 63 | 241 |
| where.c | 7,913 | 8,177 | 99 | 588 |
| wherecode.c | 3,032 | 3,178 | 21 | 194 |
| whereexpr.c | 1,997 | 2,070 | 18 | 123 |
| whereInt.h | 665 | 668 | 3 | 3 |
| expr.c | 7,848 | 8,202 | 67 | 552 |
| prepare.c | 1,114 | 1,128 | 6 | 24 |
| resolve.c | 2,367 | 2,451 | 28 | 156 |
| sqliteInt.h | 6,034 | 6,088 | 45 | 188 |

## 3. 关键源码变化与测试映射

### 3.1 SELECT、compound SELECT、外连接与谓词下推

`src/select.c`：
- sorter deferred-expression记录增加上限，确保记录字段数不超过`VdbeCursor.nField`的32767限制；超限不再继续defer。
- compound SELECT的UNION/UNION ALL + LIMIT 1优化增加左侧运算符形态限制，避免EXCEPT/INTERSECT或混合UNION/UNION ALL时错误重排执行。
- 为转换成子查询的compound SELECT补充ORDER BY collation wrapper。
- 外连接强度简化后清除不再有效的`EP_OuterON`标记，并移除相关`TK_IF_NULL_ROW` wrapper，防止后续flatten/游标重编号使内部子查询的合法NULL行被错误置空。
- 增加`srcListHasCoroutine()`检查；当同级FROM项包含解析期生成的co-routine时，限制不安全的compound-subquery flatten。
- DISTINCT/UNION/INTERSECT/EXCEPT子查询的WHERE push-down增加equality-invariance检查。SQL比较认为相等的值可能并不相同（例如整数1与实数1.0）；`typeof()`等表达式可区分它们。若提前下推谓词会改变去重集合或结果，则禁止下推。

对应测试：
- 新增`test/unionall3.test`：VALUES及带LIMIT子查询的parser-generated co-routine与UNION ALL compound subquery互为FROM项顺序时，验证flatten后的结果行数、排序和重复行。
- `test/selectE.test`增加EXCEPT/INTERSECT/UNION与ORDER BY COLLATE nocase、CTE materialized、VIEW等测试，验证compound结果排序collation不会被错误替换。

审查判断：这些变更主要保护SQL语义正确性。尚未运行SQLite TCL suite；复杂嵌套RIGHT/FULL JOIN、flatten后多层NULL-row wrapper和OOM故障仍需上游测试。

### 3.2 HAVING-to-WHERE与GROUP BY/window push-down

`src/expr.c`新增`exprGroupByOperandUnsafe()`及辅助逻辑：
- 识别GROUP BY BINARY下“相等但可区分”的值，例如1和1.0、-0.0和0.0。
- 若GROUP BY项可能是数值，则不能把`typeof(x)`、`length(x)`、算术、拼接或其他可区分同组成员的表达式直接当作组常量。
- 对无affinity的GROUP BY表达式与TEXT operand比较作额外限制，因为TEXT affinity可能把1和1.0转换成不同文本。
- HAVING-to-WHERE和窗口函数PARTITION BY前的谓词下推共享安全判断。

新增`test/havingtowhere.sql`：
- 明确覆盖1与1.0在同一GROUP BY组、typeof(integer/real)、算术/函数表达式、TEXT affinity、各种比较运算符。
- 同时包含必须禁止移动的负例，以及通过partial index查询计划确认安全谓词仍能移动的正例。
- 测试会关闭`SQLITE_HavingToWhere`优化对照结果，确认优化启用/禁用时语义一致。

审查判断：这是正确性敏感的查询优化边界，测试设计覆盖较广；必须保留该测试，不应在自定义构建中绕过该保护逻辑。

### 3.3 WHERE planner、partial index和自动索引

`src/where.c`：
- 新增`sqlite3WhereMightRerunAfterWrite()`：相关子查询若位于写数据库语句中，可能对每行重执行并看到前序写入；此时不能删除可能在后续迭代仍需使用的自动索引项。
- OR候选集、partial index覆盖判断、WITHOUT ROWID自动索引唯一性及collation等发生变化。
- partial index自身WHERE项若已被planner标记为不会再执行，可不要求索引覆盖这些列；外连接路径不套用此简化。
- WITHOUT ROWID表自动索引要确保PRIMARY KEY字段的collation保持唯一性，必要时使用BINARY collation副本。

对应测试：
- `test/where9.test`新增WhereOrSet容量耗尽时保留正确候选的回归：候选OR成本集合为91、200、63、101，若错误淘汰101的候选会改变最内层循环及结果。测试比较优化查询与`NOT INDEXED`结果。
- `test/join.test`增加嵌套RIGHT JOIN到上限时，验证innermost WHERE子句不会泄漏，正确返回`too many RIGHT JOINs`。

### 3.4 JOIN no-match loop optimization

`src/wherecode.c`新增`findNoMatchContinuation()`，并在`sqliteInt.h`新增优化开关`SQLITE_JoinMiss`：
- 只处理纯等值查找；排除skip-scan、BIGNULL排序、virtual table/MULTI_OR和含子查询的join key。
- 仅当参与的相关loop均为INNER JOIN时才跳过外层loop；遇到OUTER JOIN即回退原路径。
- 对自动索引的entry删除优化，还要求该自动索引是唯一影响key的外层loop，且不是写语句中的相关子查询可能重执行场景。
- 可通过`SQLITE_JoinMiss`优化开关禁用。

审查判断：实现显式限制了语义边界，但本轮尚未找到并封存一个专门针对每个no-match跳转条件的独立回归矩阵。该优化应在下一轮映射到具体join/where测试，且需用优化启用/禁用对照验证结果一致。

### 3.5 VDBE DDL并发、schema reset和statement失效

`src/vdbe.c`新增`OP_DbLock`与`OP_NoWriter`：
- `DbLock`：同一连接存在其他活动reader statement时，DDL路径返回SQLITE_LOCKED。
- `NoWriter`：若同一连接的其他statement正在运行，且已经或可能打开目标表写cursor，拒绝DDL修改该表。
- 多个opcode在执行期间增加`p->expired==1`检查，避免已失效statement继续使用过期schema对象。
- schema cookie/prepare冲突路径增加`SQLITE_BUSY`处理。

新增`test/schemareset.test`：
- 使用应用定义函数`tryeval()`在UPDATE表达式执行期间触发DROP INDEX、PRAGMA schema_version、ROLLBACK TO SAVEPOINT、writable_schema reset、ALTER TABLE及ATTACH。
- 验证语句收到`database schema has changed`，不会继续用被释放的schema对象。
- 另测EXPLAIN statement空闲期间，另一个connection修改schema后再次step，防止重用已释放Table对象。

审查判断：此处涉及同连接重入、prepared statement生命周期和schema对象安全，是生产构建必须保留的保护。当前只有上游测试源码证据，未运行TCL suite。

### 3.6 LIKE/GLOB范围优化与字符边界

`src/whereexpr.c`：
- 新增数值前缀识别，防止LIKE/GLOB prefix优化漏掉数值转文本形式（如不完整指数、Inf/-Inf）。
- 处理UTF-8非法/边界码点和UTF16BE U+007F上界递增问题，避免构造错误的索引范围。
- LIKE optimization相关term在OR等路径不再被不安全合并。

新增`test/like4.test`：
- TEXT与BLOB的GLOB匹配、不同索引列顺序、skip-scan + IN、RIGHT JOIN右侧索引优化。
- 覆盖`1.0e*`、`1.5e-*`、`Inf`、`-Inf`等数值文本前缀。

### 3.7 Pager batch-atomic fallback顺序

新增`test/atomic3.test`：
- VFS声称支持batch-atomic write，但BEGIN_ATOMIC_WRITE返回SQLITE_IOERR时，检查rollback journal必须先xSync，再首次xWrite数据库页。
- 成功batch-atomic路径则验证不写journal，并在重开数据库后通过integrity_check。
- 这是对`src/pager.c`持久化顺序变化的直接VFS调用序列测试；本项目未来Guardian VFS需实现相同顺序故障注入。

### 3.8 Read-only WAL SHM竞态

新增`test/walroshm.test`：
- 第一部分通过`xFileControl(LOCK_TIMEOUT)`注入writer推进read mark，覆盖只读SHM header读取与read mark扫描之间的竞态；该分支只有在`SQLITE_ENABLE_SETLK_TIMEOUT`构建下才完全有效。
- 第二部分在`xShmBarrier()`处注入writer提交，覆盖只读reader读取WAL-index header期间header被修改的竞态；该分支适用于所有build配置。
- 测试要求reader重试并成功读到正确结果，不错误返回SQLITE_READONLY_CANTINIT/RECOVERY。

审查判断：这为前轮发现的WAL read-only race提供了明确上游回归用例。仍需在目标自定义VFS中验证`xShmBarrier`、跨进程共享内存和锁语义。

### 3.9 CTE限制与compound/co-routine

`test/with2.test`增加深度CTE视图展开用例：
- 设置`SQLITE_LIMIT_CTES=100`后返回`too many CTEs`。
- 设置为0关闭CTE数量限制后，继续被更低层的64-table join上限拒绝。
- 生产不能设置0；应选用更低的连接级限制并同时限制SQL长度、表达式深度、连接项、递归深度、执行时间和内存。

`test/unionall3.test`测试compound flatten与co-routine组合；不能仅依赖Python平台686项测试来替代。

### 3.10 可选SANDBOX_FUNCTION宏：必须与安全沙箱区分

新增`test/sandbox1.sql`明确要求使用`-DSQLITE_ENABLE_SANDBOX_FUNCTION`单独编译CLI才会启用该功能。

`src/expr.c`中的`exprSandbox()`是编译期AST变换：校验三个参数、首尾常量表达式相等、标识符唯一、middle expression不含subquery，然后把sandbox()节点替换为中间表达式；不会生成sandbox()运行时VDBE opcode。

重要安全边界：
- 这不是操作系统沙箱、进程隔离、权限隔离或任意SQL安全执行容器。
- 宏是可选构建功能；本项目若无明确用途，应保持`SQLITE_ENABLE_SANDBOX_FUNCTION`关闭。
- 即使未来启用，也只能把它视为SQL AST约束/开发辅助机制，不能替代Guardian capability、认证IPC、服务SID、进程隔离或OS资源权限。
- `test/sandbox1.sql`覆盖参数不匹配、subquery、变量、参数个数错误、重复标识符以及不同标识符成功场景。

## 4. 其他核心变化

- `src/prepare.c`：只读数据库schema读取时跳过trigger解析，并加入断言，防止readonly schema加载触发器定义。
- `src/resolve.c`：为从DDL/schema来的函数调用增加`EP_FromDDL`标记；增加subtype argument传播和ALTER TABLE rename时对`SELECT *`展开列的ORDER BY名称解析修正。
- `src/expr.c`：限制generated columns嵌套深度，避免递归/栈溢出；扩展GROUP BY等价安全分析。
- `src/sqliteInt.h`：64-bit默认`SQLITE_MAX_MMAP_SIZE`上限从约2GiB改为64GiB；优化开关改为1-based编号并增加JoinMiss、HavingToWhere、OmitStmtJrnl等；Tuning宏调整。
- mmap策略纠正：`SQLITE_DEFAULT_MMAP_SIZE=0`只代表默认不启用，不能证明运行时不能启用。若Guardian要求能力级禁用，必须构建时`SQLITE_MAX_MMAP_SIZE=0`并验证db_config/PRAGMA无法重新打开，同时不提供v3 VFS xFetch/xUnfetch。
- Tuning只在指定debug/development build或`SQLITE_ENABLE_TUNING`路径启用；它不是稳定应用API。生产编译必须核验未误开开发调优选项。

## 5. 风险分级

- P0：本轮源码与测试静态审查未确认可利用P0。
- P1 OPEN：
  1. SQLite上游TCL/C测试尚未运行；本轮仅检查测试源码和Git blob身份。
  2. WAL/SHM/barrier与batch atomic顺序尚未在Guardian自定义VFS、目标Windows build和跨进程场景验证。
  3. JoinMiss优化的完整边界测试映射尚未封闭。
  4. 官方Fossil manifest、manifest.uuid、verify-source、amalgamation/header/source ID和compile options仍未固定。
  5. 尚有54个左右的其他src变化文件未完成逐hunk语义审查；完整64文件审查未关闭。
- P2 OPEN：
  1. 本轮封存10个源码文件/15个测试文件的blob字节并独立复算；仍非完整407 changed blobs原始内容封存。
  2. `SQLITE_ENABLE_SANDBOX_FUNCTION`是否可能进入最终编译选项尚待正式build manifest约束；默认要求关闭。
  3. 新增测试尚未在SQLite官方TCL/C harness运行；Python平台686项仅验证轩哥平台，不证明SQLite源码运行正确。
  4. 3.55.0仍是候选版本，不得作为最终生产pin。

## 6. 本轮文件、备份与检查点

修改前备份：
- `backups/h2c_sqlite_core_source_review_r3_prechange_20261220.zip`
- 36 entries；1,114,293 bytes。
- SHA-256：`E3E36937212ADC0CEF6CE77D7790C6D6D7571AFC01F179C0CC78160C7D76B0B3`

本报告：
- `docs/H2C_SQLITE_3541_TO_3550_CORE_SOURCE_REVIEW_R3.md`

原始输入位置：
- 当前工作树：`audit_inputs/sqlite_3_54_1_3_55_0/`
- 独立检查点中归档为：`docs/audit_inputs/sqlite_3_54_1_3_55_0/`
- 仅审计输入，不属于生产源码，不纳入Python包/部署清单。

本轮没有修改SQLite生产源码、Guardian生产代码、测试代码、ACL、防火墙、端口或系统配置；没有下载完整SQLite源码树，没有安装Fossil/MSVC/SDK/TCL，没有运行真实服务或API。

## 7. 聊天5独立复验交接

唯一检查点：`backups/h2c_sqlite_3541_to_3550_core_source_review_r3_fullsuite_20261220.zip`

SHA-256将在检查点生成后追加。

请聊天5独立解压到TEMP，只读复验：
1. 检查点SHA、ZIP CRC、路径安全、敏感文件扫描、data/SQLite数据库/sidecar排除。
2. 20个核心源码Git blob SHA和15个测试Git blob SHA能否从封存原始字节独立重算。
3. select.c的OUTER JOIN标记清理、IF_NULL_ROW解包、compound SELECT collation和push-down equality-invariance。
4. expr.c的GROUP BY/HAVING/window push-down等价性保护。
5. where.c自动索引/partial-index/WITHOUT ROWID变化。
6. wherecode.c JoinMiss的所有保守条件及auto-index删除前提。
7. vdbe.c DbLock/NoWriter/schema-reset/expired statement保护。
8. whereexpr.c LIKE/GLOB数值前缀和Unicode边界。
9. sandbox1.sql明确是可选编译期AST变换，不是安全沙箱；默认构建应关闭。
10. 新增上游TCL测试内容与源码映射；明确未执行SQLite官方TCL/C套件。
11. 独立warnings-as-errors compileall和平台完整离线测试。

请输出PASS/FAIL/OPEN及P0/P1/P2证据。不要修改主线文件、运行服务或安装工具链。


## 8. 检查点生成结果

- 唯一检查点：`backups/h2c_sqlite_3541_to_3550_core_source_review_r3_fullsuite_20261220.zip`
- ZIP entries、文件大小和SHA-256以本报告对应的Notion执行记录及聊天5交接单为准，避免在归档文档内嵌入会随重新打包而变化的检查点摘要。
- 顶层精确为config/docs/src/tests；35个原始审计输入文件归档在`docs/audit_inputs/sqlite_3_54_1_3_55_0/`。
- ZIP CRC PASS；路径穿越/绝对路径/反斜线异常0；data/SQLite数据库/sidecar/敏感文件名0；SQLite文件头签名0。
- 独立TEMP解压后Python 3.12 warnings-as-errors compileall PASS。
- 独立TEMP完整平台unittest 686/686 PASS，34.678秒，退出码0。
- 注意：这686项是轩哥AI平台离线测试，不是SQLite官方TCL/C测试；SQLite官方测试尚未运行。
- 本报告最终SHA-256单独记录在Notion项目执行计划及检查点清单，避免在文档正文中自引用。

### 聊天5独立复验交接单

```text
H2-C SQLite 3.54.1 → 3.55.0
核心源码审查 R3：原始Blob证据与优化/测试映射
独立只读复验

唯一检查点：
backups/h2c_sqlite_3541_to_3550_core_source_review_r3_fullsuite_20261220.zip

SHA-256：
3BEDBB58BCC9533313DCC9516A3AFF3D7454C3CC3D82D157313036FFE8D1F4F4

请独立解压到TEMP，只读复验。

重点：
1. 检查点SHA、206 entries、CRC、路径安全及敏感文件扫描。
2. 35个审计输入文件是否完整，是否只位于docs/audit_inputs。
3. 20个核心源码Git blob SHA能否从原始字节独立复算。
4. 15个测试Git blob SHA能否从原始字节独立复算。
5. select.c外连接标记清理、compound SELECT collation、predicate push-down。
6. expr.c GROUP BY/HAVING/window push-down对1与1.0等值但可区分值的保护。
7. where.c自动索引、partial index和WITHOUT ROWID处理。
8. wherecode.c JoinMiss的保守条件。
9. vdbe.c DbLock/NoWriter/schema reset/expired statement。
10. whereexpr.c LIKE/GLOB数值前缀和Unicode边界。
11. sandbox1.sql只是可选编译期AST变换，不是OS安全沙箱；默认应关闭。
12. 新增/修改TCL测试与源码变化映射；明确未执行SQLite官方TCL/C套件。
13. 独立warnings-as-errors compileall和平台完整686项测试。

请输出PASS/FAIL/OPEN及P0/P1/P2证据。
不要修改主线文件、运行服务或安装工具链。
```
