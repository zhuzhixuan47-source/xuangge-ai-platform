# H2-C SQLite 3.54.1 → 3.55.0 SELECT 核心差异审查 R4 补充

日期：2026-12-20  
关联检查点：R3 core source review；Git mirror commits 57520227c95396ce39ba6ecaac8d475b78dd3964 → 65ceee7c97b1ec3db2c2e76a78f3c254abc1d473。

## 1. 本轮补充范围

- 继续检查R3封存的src/select.c完整原始字节。
- 3.54.1文件9,127行；3.55.0文件9,491行。
- Python difflib SequenceMatcher（autojunk=False）识别80个非equal差异块，差异块旧/新行总数494。
- 逐项补充审查此前摘要未充分展开的EXISTS、DISTINCT、CTE nesting、ORDER BY省略、window表达式清理、compound SELECT转换及相关测试映射。
- 原始blob SHA已在R3独立复算：旧版c1609d9dae05c9c5d5fbf676e49ed92f91081334；新版7171e83f5cf2bea8791997fb52ec6233e5410224。

## 2. 新确认的SELECT语义保护

### 2.1 EXISTS目的地与DISTINCT

- SELECT目的地为SRT_Exists时，通常只需判断是否存在行，不需要构造完整投影列值；但若SELECT为DISTINCT，去重仍依赖投影值，不能无条件跳过相关计算。
- 新逻辑仅在非EXISTS目的地或DISTINCT存在时继续计算相关结果列。
- 该变化属于性能优化，但边界在DISTINCT语义。当前R3已封存的selectE/unionall3测试未直接覆盖所有EXISTS + DISTINCT组合；需在后续SQLite上游测试映射中补充或确认既有测试覆盖。

### 2.2 DISTINCT在EXISTS OFFSET和触发器步骤中的保留

- 不再对带OFFSET的EXISTS子查询无条件移除DISTINCT：OFFSET必须发生在去重之后，否则行数/结果会变化。
- 对SRT_Discard触发器步骤，如果存在LIMIT也不能无条件去掉DISTINCT，因为计算某行本身可能有副作用（例如RAISE()）；DISTINCT会影响哪些行被计算。
- 这是SQL副作用与查询优化边界，不能只按最终投影结果是否被消费来判断DISTINCT可删除。
- 本轮未定位到对这两个具体组合的独立新增测试文件；标记为测试映射OPEN，不将注释视为测试证据。

### 2.3 CTE数量与子查询/VIEW递归深度

- CTE展开时新增SQLITE_LIMIT_CTES检查；仅当limit>0且CTE数量达到上限才拒绝。
- 移除了此前借用SQLITE_LIMIT_EXPR_DEPTH记录嵌套CTE cursor膨胀的特殊处理，改为独立CTE数量限制。
- VIEW链可能比单条SQL文本嵌套更深，递归展开FROM子查询时也增加nNestSel并调用checkSubqueryNestingDepth。
- test/with2.test新增深度CTE视图展开测试：limit=100时返回too many CTEs；limit=0时CTE数量闸门关闭，但后续仍由64 tables in a join限制拒绝。
- 生产必须为SQLITE_LIMIT_CTES设有限且较低值；0不是安全配置。

### 2.4 compound SELECT与ORDER BY collation

- 对带ORDER BY COLLATE的compound SELECT，SelectExpander阶段把compound转换为子查询，跳过递归遍历自身，避免collation丢失。
- 新增sqlite3ConvertedOrderByColl()为转换后的ORDER BY项显式附加compound结果列的collation。
- compound merge key现在使用外层ORDER BY collation，而不是局部compound片段的multiSelectCollSeq结果。
- test/selectE.test新增EXCEPT、VIEW、materialized CTE与COLLATE nocase测试，验证排序规则在compound边界传播。

### 2.5 ORDER BY省略和window表达式清理

- 新增selectOmitOrderBy()：当ORDER BY被判定不影响结果时，将其表达式交由Parse cleanup释放，并先从Select的window表达式列表移除对应window函数引用。
- 这是为了防止后续sqlite3WindowRewrite()修改已不再属于SELECT有效ORDER BY的表达式。
- query flattener额外限制含window function的子查询，避免不安全的flatten。
- 该部分仍需在window相关上游测试中确认边界；本轮未运行TCL suite。

### 2.6 CTE materialization与多次触发器程序执行

- CTE materialization子程序新增OP_Once控制：materialization和OpenDup子程序调用只在statement/trigger program第一次运行时执行；OP_NullRow仍在每次pass执行，确保重复运行时duplicate cursor处于无row状态。
- 该代码注释描述其适用生命周期是statement或trigger program内多次执行；需要关注trigger程序重复执行和多次row update场景。
- 当前未单独完成对应触发器循环/多次statement execution测试映射，标记OPEN。

### 2.7 HAVING-to-WHERE优化开关

- HAVING表达式搬移现在显式受SQLITE_HavingToWhere开关控制。
- 新增havingtowhere.sql使用.testctrl opt关闭/开启对照，测试1与1.0在同一GROUP BY组时，typeof/函数/算术等表达式不能错误过滤组成员。
- 该测试还包含正向partial-index计划检查，确保安全可搬移的HAVING term仍可优化。

## 3. 相关实现审查状态

- select.c所有80个差异块已完成枚举；本轮补充审查了上述核心语义路径。
- 未把SequenceMatcher块计数解释为80个安全问题；部分块是注释、条件保护、构建宏或重排。
- 仍未证明所有SQL组合语义正确，因为没有运行SQLite官方TCL/C测试，也没有在3.55.0构建库上执行差分测试。
- 必须补测：EXISTS + DISTINCT + OFFSET；trigger SRT_Discard + LIMIT + DISTINCT + RAISE副作用；CTE/VIEW多层嵌套；materialized CTE在trigger program多次执行；ORDER BY省略与window函数交互。
- 不可把Python平台686/686通过当作上述SQLite SQL语义的验证。

## 4. 风险

- P0：本轮未发现。
- P1 OPEN：EXISTS/DISTINCT/OFFSET及trigger副作用保护缺少本轮直接测试映射；CTE materialization OP_Once在trigger重复执行生命周期下尚未运行上游测试；SQLite官方TCL/C suite未运行。
- P2 OPEN：ORDER BY omission/window cleanup和多层VIEW nesting仍需补充对应测试矩阵；官方Fossil/source identity和最终compile options仍未固定。
- 3.55.0仍为候选，不得最终pin或生产启用。

## 5. 修改边界

仅新增本审查文档；没有修改SQLite源文件、平台生产代码、测试代码、Windows系统配置、服务、ACL、防火墙或端口。没有下载SQLite完整源码包、安装Fossil/MSVC/SDK/TCL或运行SQLite服务。

## 6. 检查点与聊天5交接

本补充文档将与R3审查文档、35个原始审计输入、平台源码/测试一起打入R4独立检查点。聊天5需重点挑战：
1. EXISTS + DISTINCT目的地计算路径；
2. EXISTS + OFFSET与trigger SRT_Discard + LIMIT下保留DISTINCT的必要性；
3. CTE独立limit和VIEW nesting深度计数；
4. compound ORDER BY COLLATE转换；
5. selectOmitOrderBy对window表达式清理；
6. CTE materialization的OP_Once生命周期；
7. 上述关键分支是否有足够的上游测试映射。

输出PASS/FAIL/OPEN及P0/P1/P2；只读，不修改主线文件，不运行服务，不安装工具链。
