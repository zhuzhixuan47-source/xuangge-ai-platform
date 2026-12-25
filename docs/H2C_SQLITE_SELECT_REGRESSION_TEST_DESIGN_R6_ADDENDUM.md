# H2-C SQLite SELECT 回归测试设计 R6 补充：Trigger CTE 帧生命周期

日期：2026-12-20  
状态：候选 TCL 用例已编写；仅用本机 SQLite 3.49.1 做语义探针；SQLite 3.54.1 / 3.55.0 官方 TCL 执行仍 OPEN。

## 1. 本轮新增证据：OP_Once 的真实作用域

对封存的 SQLite Git 镜像源码逐段复核：

### 3.54.1 src/select.c

在 materialized CTE 的复用分支中，代码直接执行：
- OP_Gosub 调用 materialization 子程序；
- 如引用不是主 cursor，执行 OP_OpenDup 创建 duplicate cursor。

该分支没有在这两条操作外包围 OP_Once，也没有在后续 pass 对 duplicate cursor 执行 OP_NullRow。

### 3.55.0 src/select.c

对应分支变为：
1. OP_Once；
2. OP_Gosub；
3. 如有第二引用，执行 OP_OpenDup；
4. 跳过后续重复的 Gosub/OpenDup；
5. OP_NullRow 在每次 pass 执行。

源码注释说明：materialization在一次 statement 或 trigger-program run 内不变化，因此 materialization子程序与OpenDup只在first pass执行；duplicate cursor每次pass都重置为未定位状态。

### 3.55.0 src/vdbe.c

- OP_Once 在 p->pFrame 存在时，将当前opcode的once bit存入当前 VdbeFrame.aOnce。
- OP_Program 每次进入trigger subprogram时，都会重新定位该frame的 aOnce 区域并将对应字节清零。
- 因此 once 的作用域是**每次trigger subprogram invocation**，而不是整个外层多行INSERT/UPDATE只执行一次。
- 对一个trigger invocation而言，同一materialized CTE的多个引用共享一次materialization；下一行触发同一trigger时，frame once bits重新初始化，CTE应按新 NEW.* 值重新materialize。

关键源码位置（以封存3.55.0 Git镜像blob为准）：
- select.c：约8584–8600行。
- vdbe.c：OP_Once约2791–2809行；OP_Program frame once-bit reset约7905–7906行。
- 3.54.1 select.c：约8231–8235行。

## 2. 新增 candidate_r6/selectdistinct.test 第三组测试

新增测试使用：
- 三行源表，触发同一row trigger三次；
- MATERIALIZED CTE从 NEW.a + vals.x 产生三个值；
- 同一CTE被两个FROM引用交叉连接，强制走共享materialization/duplicate cursor路径；
- Tcl tick()函数记录物化时实际计算次数；
- 期望每次trigger invocation只物化一次（3次函数调用），三次触发共9次；
- 每次触发应生成9个组合行，且所有值都属于当前 NEW.a 对应的那组。

候选SQL核心：

```sql
CREATE TRIGGER tr_cte AFTER INSERT ON src BEGIN
  INSERT INTO log(src,left_v,right_v)
  WITH q(v) AS MATERIALIZED (
    SELECT tick(NEW.a+x) FROM vals
  )
  SELECT NEW.a,lhs.v,rhs.v
    FROM q AS lhs CROSS JOIN q AS rhs;
END;

INSERT INTO src VALUES(10),(20),(30);
```

预期：
- tick()总调用次数为9（每个trigger invocation 3次，而不是每个CTE引用各3次，也不是整条外层INSERT只物化一次）。
- src=10/20/30各生成9行。
- 对应每组left_v/right_v的最小/最大值分别为11..13、21..23、31..33。

## 3. 本机 SQLite 3.49.1 探针结果

使用Python 3.12.10内置SQLite 3.49.1，在独立内存数据库中执行上述等价SQL：

- tick()调用序列：[11,12,13,21,22,23,31,32,33]。
- 总调用次数：9。
- 每个src值生成9行。
- 三组left/right min/max均符合预期。
- 这是旧版runtime的语义探针；说明测试预期合理，但不能证明3.54.1与3.55.0之间的差异，也不能替代两个目标版本的编译和TCL测试。

## 4. EXISTS与Trigger DISTINCT候选用例保留

同一 candidate_r6/selectdistinct.test 保留R5的前两组测试：
- EXISTS + DISTINCT + LIMIT/OFFSET，验证OFFSET作用在去重之后。
- Trigger SRT_Discard + LIMIT + DISTINCT + OFFSET + RAISE(ABORT)，并用 verify_ex_errcode ... SQLITE_CONSTRAINT_TRIGGER检查扩展错误码；另有无DISTINCT对照。

本机SQLite 3.49.1负向对照仍为：
- EXISTS DISTINCT OFFSET 1返回1，期望0。
- Trigger DISTINCT场景INSERT成功，未触发RAISE；无DISTINCT对照INSERT成功。
- 这两项在3.55.0仍待官方TCL执行确认。

## 5. Window cleanup 继续OPEN

已进一步核对3.55.0：
- selectOmitOrderBy()遍历被省略的ORDER BY表达式；
- 对表达式树中的 EP_WinFunc 调用 sqlite3WindowRemoveExprFromSelect()；
- resolve.c中的walker callback对相关Window对象调用 sqlite3WindowUnlinkFromSelect()；
- 目的是避免后续 sqlite3WindowRewrite() 再修改已不属于有效ORDER BY的window表达式。

已在SQLite 3.49.1对下列SQL形态做结果/EXPLAIN QUERY PLAN探针：

```sql
SELECT a
FROM (
  SELECT a
  FROM t1
  ORDER BY row_number() OVER (ORDER BY a DESC)
) AS s
ORDER BY a;
```

以及外层仍有独立window结果列的变体。查询返回值正确，但3.49.1的EXPLAIN QUERY PLAN仍显示inner window coroutine/sort。当前证据不足以证明3.55.0中selectOmitOrderBy清理分支在该SQL上被触发，也不足以把“结果正确”当作Window列表已解绑的证明。

因此本轮不把该SQL列为已验证回归；需要3.55.0 debug/TREE_TRACE或稳定VDBE证据确认cleanup分支，再固定测试。避免依赖不稳定的EXPLAIN文本断言。

## 6. TCL运行环境与限制

- 本机没有发现 tclsh / tclsh86，SQLite官方TCL harness未运行。
- candidate_r6/selectdistinct.test目前只是按SQLite测试框架风格编写的候选文件，不是已提交/已合入上游测试。
- verify_ex_errcode与do_catchsql_test用法已对照封存的官方 test/tester.tcl 和 test/trigger1.test检查；但候选文件整体语法仍需在官方testfixture/TCL环境执行确认。
- 未安装TCL、Fossil、MSVC或Windows SDK；未下载完整SQLite源码树；未修改PATH或系统配置。

## 7. 本轮结论

- 新增了两项旧版负向对照之外的materialized CTE trigger生命周期候选测试。
- 精确厘清OP_Once：once-bit在每次OP_Program进入trigger subprogram时重置，因此每个trigger invocation各自执行一次materialization/duplicate cursor初始化；不是整条多行语句全局一次。
- 本机3.49.1通过CTE探针的语义预期（9次tick、27条结果组合）。
- Window cleanup仍OPEN；没有编造最小可证明触发cleanup的测试。
- SQLite 3.54.1/3.55.0未构建，官方TCL/C suite未运行，3.55.0仍不得最终pin或生产启用。
- H2-C整体仍FAIL/OPEN，生产保持关闭。


## 8. R6.1：Window cleanup 的可观察副作用候选用例

本轮找到比“只断言查询结果”的候选更强的观察方式：在只用于内层 ORDER BY 的 window expression 中调用带副作用的测试函数。

候选SQL：

```sql
SELECT a
FROM (
  SELECT a
  FROM t1
  ORDER BY sum(tick(a)) OVER (ORDER BY a)
) AS s
ORDER BY a;
```

判定逻辑：
- 外层 ORDER BY a 已决定最终输出顺序，内层 ORDER BY 不影响最终结果。
- 3.55.0 的 selectOmitOrderBy 应移除内层 ORDER BY。
- 被移除的 ORDER BY 表达式中的 Window 对象必须同步从 Select.pWin unlink，后续 sqlite3WindowRewrite 不应再重写/计算该窗口。
- 因此3.55.0优化路径预期返回1,2,3且 tick()调用次数为0。
- 若优化关闭，或旧实现仍保留该Window对象，tick()会执行三次；可作为负向对照。
- 第二条候选同时在外层保留独立 row_number() window，确认只移除内层无用window，不影响外层window结果。

本机SQLite 3.49.1负向对照：
- 第一条查询返回1,2,3，但tick()被调用3次，调用顺序为[3,1,2]。
- 外层保留row_number()的变体返回(1,1),(2,2),(3,3)，内层tick()仍调用3次。
- 这与未清理内层Window对象的旧路径一致，提供了可观察负向对照。
- 3.55.0预期tick()调用0次仍是源码推断，尚未运行目标构建。

新增候选文件：
- `docs/audit_inputs/sqlite_3_54_1_3_55_0/candidate_r6/selectwindowomit.test`
- 该文件使用SQLite TCL harness的 `db function`、`do_execsql_test` 和 `do_test`风格；未在本机运行，因为没有tclsh/testfixture。
- 候选测试明确保持OPEN，直到3.55.0官方testfixture运行证明tick()为0，且优化禁用对照确实调用tick()。

这使Window cleanup从“没有可观察候选”推进为“有旧版负向对照的候选测试”，但没有提前关闭目标版本验证。
