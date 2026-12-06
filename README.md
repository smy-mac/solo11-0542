# 冻隙交班簿

离线地下开挖培训用账簿。所有输入、公式与输出均为合成教学模型，仅用于练习交班和复盘。

## 启动

需要 Python 3.11 或更新版本及其标准库 SQLite。在仓库根目录运行，无安装步骤或外部依赖。以下示例将产物写入临时目录。

```sh
scratch=$(mktemp -d)
python3 -B -m frost_shift --db "$scratch/work.sqlite" init
python3 -B -m frost_shift --db "$scratch/work.sqlite" demo --case all > "$scratch/demo.json"
python3 -B -m frost_shift --db "$scratch/work.sqlite" show --scenario demo-temperature-late --tick 2
python3 -B -m frost_shift --db "$scratch/work.sqlite" audit --scenario demo-temperature-late --version 4
python3 -B -m frost_shift --db "$scratch/work.sqlite" audit --scenario demo-temperature-late --version 5
python3 -B -m unittest discover -s tests -v
```

`demo --case` 还接受 `station`、`curtain`、`excavation`、`temperature`、`blockage` 和 `thaw`。每种演示从其独立种子和确定的请求键执行。可在已运行过演示的库里重跑，已办事项返回原回执。独立凭证由演示夹具提供原始读数，不提供任何审批结果。

## 请求与入口

所有写请求用 `--file PATH` 传入 UTF-8 JSON。场景、请求键、孔号和凭证均为非空字符串。首次开账的预期版本为 `0`，此后使用上次成功回执的 `version`。`data` 在无业务字段的动作中可省略。

```sh
cat > "$scratch/seed.json" <<'JSON'
{"scenario":"class-a","key":"open","expected_version":0,"data":{"mode":"joint","rules":1,"holes":[{"id":"A","C":10,"K":10,"E":90,"Emax":160},{"id":"B","C":10,"K":10,"E":90,"Emax":160}],"distances":[4],"layers":[{"H":5,"a":10,"X":{"A":10,"B":10}},{"H":5,"a":10,"X":{"A":10,"B":10}}],"p0":2,"c":3,"beta":"1/10","smax":8,"Smax":18}}
JSON
python3 -B -m frost_shift --db "$scratch/work.sqlite" seed --file "$scratch/seed.json"
cat > "$scratch/step.json" <<'JSON'
{"scenario":"class-a","key":"tick-1","expected_version":1,"data":{"M":20,"D":{"A":10,"B":10},"G":{"A":40,"B":40},"temperatures":{"A":{"supply":-5,"return":-4},"B":{"supply":-5,"return":-4}}}}
JSON
python3 -B -m frost_shift --db "$scratch/work.sqlite" step --file "$scratch/step.json"
```

|命令|`data` 字段或查询参数|
|---|---|
|`seed`|`mode` 为 `joint`、`station`、`curtain`、`excavation` 之一。`rules` 为 1。`holes` 的 2–8 个条目同时定义优先序及孔序，`distances` 每项对应一对相邻孔，`layers` 含 2–4 个顺序层。|
|`step`|仅联合模式。`M` 为泵量，`D` 为逐孔请求，`G` 为逐孔地下水热量。可选 `temperatures` 按孔提交 `supply` 和 `return`。|
|`station step`|仅独立站端。与联合推进字段相同，省去 `G`。|
|`station temperature`|`loop`、实测 `tick`、原 `revision`（缺温填 0）及 `temperature` 对象。|
|`station block`|`loop` 和堵塞 `evidence` 标识。|
|`station repair`|`loop`、闭锁 `generation`、唯一试验凭证 `trial`、试验量 `mass`。|
|`curtain step`|仅独立帷幕。`credential` 含 `id`、连续 `tick`、逐孔 `Q` 和 `G`。|
|`excavation step`|仅独立开挖。`credential` 含 `id`、连续 `tick`、逐孔拍前 `old` 与拍后 `E`、`distances`，可选逐回路缺温与堵塞列表 `missing`、`blocked`。孔距须与种子一致，拍前能量须与前一拍衔接。|
|`excavation cut`、`excavation backfill`|`layer` 从 1 起。顺序实挖，最深层先回填，已回填层不能重挖。|
|`excavation thaw`、`excavation close`|空对象。全回填且已实挖才能解冻，全孔归零且当前沉降合格才能归档。|
|`excavation resume`|当前停工 `generation` 和当前 `basis_version`。须经过新拍并验证最新停工条件。|
|`survey open`|仅联合或独立开挖。`records` 为 2–100 份候选记录，每份是按原孔序排列的完整整数孔距组且不重复；`slots` 为 1–2 次复测名额。须在冻结期、第一层尚未实挖且已有热账时开立；账上同一时间只办一张，名额用尽且派单已回后方可再开。|
|`survey dispatch`|空对象。按当前热账与剩余名额选择复测跨号并记账，回执给出该计划可裁决的记录、各自结论与逐值分支。|
|`survey report`|`span` 须为本次派出的跨号，`distance` 为实测孔距。与所有尚存记录矛盾的读数被退回，不消耗版本、派单或名额。|
|`show`、`station show`、`curtain show`、`excavation show`、`survey show`|`--scenario ID`、可选 `--version V`、`--tick N`。`snapshot` 按指定拍及版本读取，`state` 和 `actual` 反映该版本提交后的当前工序及实作，`history` 保留证据；有复测工单时 `survey` 视图列出已派未回跨号、尚存完整记录、当前裁决，以及按这张复测计划到用完名额也可能无法裁决的记录。|
|`audit`|`--scenario ID`、可选 `--version V`。从原始事件重放，输出首个差异的字段和两份证据。|

## 单位与离散规则

- 每拍 60 min，从 1 连续编号，最多 1000 拍。拍初冻结工序及已挖未回填层，拍后实作按提交版本排序，新暴露从下一拍生效。
- `M`、`D`、`C`、`mass` 为 kg/拍，范围 0–1000，`C` 至少为 1。按固定优先序取请求量、剩余泵量及有效能力三者最小值。闭锁使有效能力归零。`allocation` 中最后一路的 `remaining` 是站端余量。
- 温度为 −30 至 30 °C，供温不得高于回温。换热 `Q=4m(回温−供温)`，单位 kJ/拍。带流缺温按零换热暂计，同时停工。独立凭证 `Q` 为 0–240000 kJ/拍。每次测温保留实测拍、到达版本、来源和修订号。
- `G`、每层的逐孔 `X` 为 0–10000 kJ/拍。`W=G+ΣX`，`U=E旧+Q−W`，`E新` 裁剪到 `[0,Emax]`，记录弃冷和未抵消热。`Emax` 为 1–1000000 kJ。`K` 为 1–1000 kJ/dm²，教学半径 `isqrt(E新//K)`，单位 dm。
- 孔距为 1–100 dm。轴向搭接是左右半径之和减孔距。正搭接时逐整数格点取两圆半宽较小者，最大半宽的两倍为边墙厚；记录第一个达到最大值的格位。全排取最薄边并列出全部瓶颈。
- `H` 为 1–100 dm，`a` 为 1–1000 kPa，`p0` 为 0–1000 kPa，`c` 为 1–1000 kPa/dm。实作荷载需求 `P=p0+Σa`，承载 `A=cB`，余量 `A−P`，单位 kPa。无实挖层时无实挖承载风险。
- `beta` 为 0–1 mm/kJ，`smax` 和 `Smax` 为 0–1000000 mm，接受整数或有理数字符串。解冻时零泵量、零请求，增加 `beta×Σmax(0,E旧−E新)` mm 沉降。精确分数输出为约分字符串，等值合格。
- 复测裁决以当前拍热账孔半径为准：每份尚存记录按整格墙厚与瓶颈重算，再按第一层承载条件判定；全部足够为 `sign`，全部不足为 `reject`，其余为 `pending`。有工单时第一层实挖须裁决为 `sign`，待核或明确不足均拒办，其余开挖条件不变。工单与已回读数在后续拍继续有效，承载结论按当前热账重算。

## 回执、恢复和历史

退出码 `0` 为成功，`2` 为语法或前置拒绝，`3` 为版本或身份冲突，`4` 为存储故障，`5` 为审计差异。拒绝不消耗版本。用原键和原载荷找回丢失的成功回执。SQLite 写事务先锁库再比较版本，联合推进的站端、帷幕及开挖分录一同提交。历史测温更正从受影响拍开始逐拍结转，实际分流、施工层位和暴露沿用原始事实。历史快照及变更可按提交版本读取。事故原因追加会重设下一次复工所需的新拍门槛，停工期间仍结算换热及沉降。

## 后续范围

串联支路回温传播、冷冻机离散功率调度、分深度地下水热迁移、异形孔列的二维绕流缺口、临时支撑安装与卸载分载、分区解冻排序、沉降监测反演、多工区共享站容量协调。
