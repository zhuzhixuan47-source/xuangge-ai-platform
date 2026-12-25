# H2-C SQLite 3.54.1 → 3.55.0 SELECT 回归测试设计 R5

日期：2026-12-20  
状态：测试设计与旧版负向对照完成；SQLite 3.55.0 尚未构建，所有候选测试仍待官方 TCL harness 执行。  
基线源码：3.54.1 Git 镜像 commit `57520227c95396ce39ba6ecaac8d475b78dd3964`；3.55.0 Git 镜像 commit `65ceee7c97b1ec3db2c2e76a78f3c254abc1d473`。

## 1. 本轮目标与边界

针对 R4 独立审计保留的四类测试缺口，先形成可复现的上游回归用例设计，并用本机现有 SQLite 3.49.1 做旧版负向对照。

本轮没有修改 SQLite 上游源码或上游测试树；没有将候选测试伪装成已经合入 SQLite 的测试；没有运行 SQLite 3.55.0。3.49.1 的行为只用于证明候选测试具有区分能力，不能替代 3.54.1 / 3.55.0 版本对照。

## 2. EXISTS + DISTINCT + OFFSET

### 候选 SQL

```sql
CREATE TABLE t1(a);
INSERT INTO t1 VALUES(7),(7);

SELECT DISTINCT a FROM t1 LIMIT 1 OFFSET 1;
-- expected: no rows

SELECT a FROM t1 LIMIT 1 OFFSET 1;
-- expected: 7

SELECT EXISTS(
  SELECT DISTINCT a FROM t1 LIMIT 1 OFFSET 1
);
-- expected: 0

SELECT EXISTS(
  SELECT DISTINCT a FROM t1 LIMIT 1 OFFSET 0
);
-- expected: 1
```

### 语义与判定

- 去重后只有一个值；OFFSET 1 必须跳过该唯一值，因此 EXISTS 为 false。
- 若优化错误移除 DISTINCT，两个重复行会被视为两行，OFFSET 1 后仍有一行，EXISTS 会错误返回 true。
- OFFSET 0 正例用于避免测试仅验证空结果路径。
- 非 DISTINCT 查询作为对照，证明原始数据确实有两行。

### 本机旧版负向对照

- 本机 Python 3.12.10 内置 SQLite runtime：3.49.1。
- 直接 SELECT DISTINCT + LIMIT/OFFSET 返回空集；非 DISTINCT 返回 7。
- 但 EXISTS(DISTINCT ... OFFSET 1) 在 3.49.1 返回 1，与预期 0 不符。
- 这说明该用例能够捕获旧版本路径上的差异；不是 3.55.0 已修复的运行时证据。

建议加入 SQLite 上游 `test/selectE.test` 或独立 `test/selectdistinct.test`，使用 `do_execsql_test`。还应在 3.54.1 与 3.55.0 分别执行，记录版本、SQL、结果和退出码。

## 3. Trigger SRT_Discard + LIMIT + DISTINCT + RAISE 副作用

### 候选 SQL

```sql
CREATE TABLE src(id);
CREATE TABLE vals(x);
INSERT INTO vals VALUES(1),(2),(3);

CREATE TRIGGER tr AFTER INSERT ON src BEGIN
  SELECT DISTINCT
    CASE WHEN x=3
         THEN RAISE(ABORT,'distinct-side-effect')
         ELSE 1
    END
  FROM vals
  LIMIT 1 OFFSET 1;
END;

INSERT INTO src VALUES(1);
-- expected: SQLITE_CONSTRAINT_TRIGGER / "distinct-side-effect"
```

### 为什么使用 OFFSET 1

- 第 1 行产生唯一结果 1，被 OFFSET 跳过。
- 第 2 行也产生 1；DISTINCT 应将它视为重复值，不计入 LIMIT 的返回行数。
- 为满足 LIMIT 1，执行器必须继续处理第 3 行；该行的表达式触发 RAISE(ABORT)。
- 如果错误移除 DISTINCT，第 2 行会直接满足 LIMIT，执行器无需计算第 3 行，INSERT 会成功。这正是要捕获的副作用差异。

### 本机旧版负向对照

- 同一 SQL 在 SQLite 3.49.1 上 INSERT 成功，没有触发 RAISE。
- 该结果与旧版本移除 DISTINCT 后的执行路径一致。
- 3.55.0 的 select.c 在 SRT_Discard 且存在 LIMIT 时保留 DISTINCT；预期应触发 RAISE，但必须由 3.55.0 官方构建实际执行确认。

建议加入独立 TCL 测试，断言 `catchsql` 返回错误，并用 `verify_ex_errcode` 确认 `SQLITE_CONSTRAINT_TRIGGER`。同时增加无 DISTINCT 对照用例，预期 INSERT 成功，以验证用例确实依赖 DISTINCT 的执行语义。

## 4. Materialized CTE / trigger program / OP_Once 生命周期

R4源码显示，materialized CTE 的初始化及 OpenDup 子程序需要与 trigger program 多次执行的生命周期一致；OP_NullRow 则必须在每次 pass 执行，避免重复执行时 duplicate cursor 保留上次迭代的定位状态。

当前不能仅凭普通 SELECT 的结果或平台 Python 测试证明该生命周期正确。下一版上游测试应包含：

1. 在单条多行 UPDATE/INSERT 中触发同一个 row trigger 多次。
2. trigger body 使用同一个 MATERIALIZED CTE，并通过两个引用产生 OpenDup 路径。
3. 通过测试专用非确定性函数或等价的可观测副作用，记录 CTE materialization 的执行次数；先确认 SQLite TCL harness 的函数注册与副作用规则。
4. 让每次 trigger invocation 的外部输入可区分，确保测试能发现旧 cursor 状态泄漏或错误复用。
5. 覆盖首次 invocation、第二次 invocation、后续 invocation，以及 CTE 返回空集/非空集两条路径。
6. 对照普通非 materialized CTE 和相关 CTE，防止测试把合法的每行重算误判为错误。

预期调用次数不能在未核对 OP_Once frame/reset 语义和 trigger subprogram 生命周期前写死。该项继续 OPEN；不使用臆测的计数断言。

## 5. selectOmitOrderBy 与 Window 表达式清理

R4源码指出，selectOmitOrderBy() 在移除无效 ORDER BY 前，必须从 Select 的 window 表达式列表解除相应引用，避免后续 sqlite3WindowRewrite() 访问已不再属于有效 ORDER BY 的表达式。

建议构造三组上游测试：

- **省略路径**：FROM 子查询含 window 表达式 ORDER BY，外层目的地不依赖该子查询排序；确认优化后结果正确且无崩溃。
- **保留路径**：外层 LIMIT/OFFSET、聚合或其他语义使 ORDER BY 必须保留；确认 window 排序与结果顺序不变。
- **多引用路径**：同一 window 定义被 SELECT 列和 ORDER BY 引用，优化移除 ORDER BY 引用后，SELECT 列中的 window 仍正常工作。

执行要求：
- 使用优化开关启用/禁用对照（需先确认相关优化控制项和测试框架支持）。
- 覆盖空表、单行、重复排序键和多行。
- 若普通结果断言不能证明 cleanup 分支确实运行，使用 debug build 的 TreeTrace/VDBE 或 sanitizer 构建补充执行证据。
- 不以“没有崩溃”作为唯一正确性判据。

当前未形成经过 3.55.0 编译验证的最小 SQL；该项保持 OPEN。

## 6. 旧版负向对照汇总

| 用例 | SQLite 3.49.1 观察 | 预期用途 |
|---|---|---|
| EXISTS + DISTINCT + OFFSET | 返回 1，语义期望 0 | 捕获 DISTINCT 被错误忽略 |
| Trigger DISTINCT + LIMIT + OFFSET + RAISE | INSERT 成功，修复后预期触发 RAISE | 捕获 SRT_Discard 路径错误移除 DISTINCT |
| Materialized CTE trigger 重入 | 尚未建立可靠预期断言 | OPEN |
| ORDER BY/window cleanup | 尚未建立可靠最小 SQL | OPEN |

## 7. 验收门槛

- 将候选用例放入独立工作分支或临时上游测试副本，不直接改动用户当前平台主线源码。
- 固定官方 Fossil manifest/source identity 后，构建 3.54.1 与 3.55.0 对照版本。
- 对两个版本分别运行候选 TCL 测试，记录完整命令、编译配置、SQLite source ID、输出与退出码。
- 预期 3.54.1 至少在前两个负向对照中暴露旧行为；3.55.0 必须通过修复后的断言。
- 运行相关完整上游 TCL/C 测试，而不是只运行新增用例。
- 在官方版本身份、构建参数、上游测试和目标 Windows VFS/WAL 验证全部关闭前，3.55.0 仍是候选版本，不得最终 pin 或生产启用。

## 8. 本轮结论

- 已形成两个有明确旧版负向对照的 SQL 回归用例设计。
- 本机 3.49.1 对照复现了两项旧行为：EXISTS + DISTINCT + OFFSET 返回错误真值；trigger SRT_Discard 场景没有执行应保留的 RAISE 副作用。
- Materialized CTE / OP_Once 和 ORDER BY/window cleanup 仍需进一步最小化测试，不编造预期。
- 没有运行 3.54.1 / 3.55.0，没有运行 SQLite 官方 TCL/C suite。
- H2-C整体仍 FAIL/OPEN；生产保持关闭。
