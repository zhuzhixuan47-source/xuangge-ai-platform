# H2-C SQLite 3.54.1 → 3.55.0 R13 初步源码审查

日期：2026-12-20  
负责人：主线工程（当前聊天）  
状态：初步静态差异审查完成；证据归档与官方运行测试 OPEN。  
Git mirror refs：3.54.1 `57520227c95396ce39ba6ecaac8d475b78dd3964`；3.55.0 `65ceee7c97b1ec3db2c2e76a78f3c254abc1d473`。

## 范围

本轮先对照两个版本的 `src/alter.c`、`src/build.c`、`src/insert.c`、`src/update.c`、`src/upsert.c`。GitHub compare显示两个版本共有300个变更文件；扣除此前R3、R8-R12已审源码后，仍有23个变更的`src/`文件未完成语义审查。

本轮相关变更测试清单：`test/alter3.test`、`alter4.test`、`altercol.test`、`altercons.test`、`altercons3.test`、`alterdropcol.test`、`alterdropcol3.test`（3.55.0新增）、`altermalloc2.test`、`altermalloc3.test`、`altertab.test`、`altertab3.test`、`altertrig.test`。本轮仅确认文件清单，未运行官方TCL/C testfixture。

## 静态差异发现

1. **alter.c — 表重命名和SQL片段清理**
   - 重命名逻辑调整为同时更新sqlite_schema的SQL、tbl_name和name；对内部autoindex SQL采取特殊处理，并按新表名重建autoindex名称。
   - trigger的tbl_name更新增加`sqlite_rename_test()`条件。
   - 新增`alterRtrimFragment()`，按SQLite token规则清理SQL片段尾部空白、分号、行注释和未闭合C注释，保留闭合C注释，降低SQL片段拼接改变语法的风险。
   - OPEN：注释/引号/分号边界、trigger rename、失败回滚、schema重新解析与损坏schema输入。

2. **build.c — 活动VDBE与schema reset**
   - `sqlite3ResetOneSchema()`增加安全VDBE参数；若其他活动VDBE仍使用目标schema，则延迟reset并设置pending状态，之后重试。
   - shadow-table名称检查改为按schema查询，避免TEMP或其他schema中的同名普通表遮蔽虚拟表shadow table。
   - GENERATED ALWAYS类型名识别改为tokenize，处理关键字之间存在SQL注释的情况。
   - OPEN：活动语句跨schema reset、VDBE finalize/expire时序、多schema shadow-table冲突矩阵。

3. **insert.c — 部分写入回滚与VALUES/UPSERT**
   - OP_TypeCheck可能在多行写入部分完成后产生SQLITE_CONSTRAINT_DATATYPE，因此将语句标记为may-abort。
   - VALUES转co-routine的优化条件新增COLLATE表达式限制，避免复合SELECT列排序规则传播不一致。
   - 隐藏列/生成列的写入排除改用COLFLAG_NOINSERT。
   - UPSERT excluded.*值在rowid冲突检查前应用列affinity。
   - REPLACE若此前已删除冲突行，而后续partial-index谓词或indexed expression可能报错，则标记multi-write以确保statement journal能够回滚先前删除。
   - INSERT SELECT transfer优化改为检查完整索引记录布局，并通过`sqlite3FkRequired()`判断外键参与。
   - OPEN：多行datatype失败回滚、REPLACE+partial/expression index错误注入、excluded.* affinity与rowid冲突、transfer优化边界。

4. **update.c — trigger IGNORE和generated new.***
   - UPDATE trigger返回IGNORE时，区分rowid/IPK目标与普通列目标，不再对所有情况统一清除列更新引用。
   - view的rowid表达式列号增加view列偏移。
   - BEFORE trigger若通过new.*读取generated column，因无法精确推断依赖列，改为加载全部generated columns。
   - OPEN：rowid/IPK/普通列的RAISE(IGNORE)差分、view更新、generated column依赖加载与触发器顺序。

5. **upsert.c — 冲突目标与索引列匹配**
   - 新增`upsertIdxColExpr()`统一构造索引列表达式。
   - 目标匹配增加bitmask记录，要求冲突目标每个term都能对应索引列；拒绝`UNIQUE(b,b)`与冲突目标`(b,c)`这类仅单向命中的错误匹配。
   - 目标term数超过bitmask宽度时，增加逐项慢路径验证。
   - OPEN：重复列、表达式索引、COLLATE差异、超过BMS宽度的目标列表、部分匹配与多唯一索引竞争。

## 状态与限制

- 本轮确认的是源码差异静态方向，不是漏洞结论或版本安全认证。
- 尚未生成包含原始源码/测试快照、Git blob SHA、diff及持久化diff manifest的R13归档；本文件不得被当作完整R13检查点。
- 未构建SQLite，未运行官方TCL/C testfixture，未安装工具链，未修改系统配置、服务、运行时数据库或生产代码。
- P0：本轮有限静态范围未确认。
- P1 OPEN：ALTER SQL片段清理与schema重命名；活动VDBE schema reset；INSERT datatype/REPLACE回滚；excluded.* affinity；UPDATE trigger IGNORE/generated new.*；UPSERT冲突目标匹配。
- P2 OPEN：多schema shadow-table检查；VALUES COLLATE co-routine；INSERT SELECT transfer优化。
- H2-C整体仍为FAIL / OPEN；SQLite 3.55.0仍仅为候选，不得最终pin或生产启用。


## 2026-12-20 R13 最终归档补记

此前归档未完成状态已解决。最终检查点：`backups/h2c_sqlite_3541_to_3550_source_review_r13_fullsuite_20261220.zip`；SHA-256 `45E31C024E9E4C02686F1799AFC0B0939D00C0DD25A166F5AF80042AEE117CF6`；54 entries；399,603 bytes。包含33份真实上游快照（3.55.0新增的 `test/alterdropcol3.test` 无旧版快照，manifest明确标记added）、17份diff、Git blob SHA-1 manifest、diff SHA-256/字节数/行数manifest、审查报告和独立验证脚本。ZIP CRC、路径安全、敏感文件扫描、独立TEMP解压和manifest复核PASS。平台 `compileall PASS`、完整离线unittest `686/686 PASS`（35.173s）；此结果不是SQLite官方TCL/C测试。R13已从PRELIMINARY转为归档复验PASS，静态源码风险仍OPEN，H2-C整体仍FAIL/OPEN。
