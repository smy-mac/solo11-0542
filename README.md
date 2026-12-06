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
|`show`、`station show`、`curtain show`、`excavation show`|`--scenario ID`、可选 `--version V`、`--tick N`。`snapshot` 按指定拍及版本读取，`state` 和 `actual` 反映该版本提交后的当前工序及实作，`history` 保留证据。|
|`audit`|`--scenario ID`、可选 `--version V`。从原始事件重放，输出首个差异的字段和两份证据。|
|`certify`|`--file PATH`。签发节流核定单（离线训练评分专用），请求 `data` 含 `end_tick`（1–6）、`tiers`（按拍键控的泵量档，每拍 1–4 个整数且必含原档、其余不高于原档）、可选 `reviews`（至多 4 种按拍按孔的改读数情景）。不写业务事件、不改账簿状态。|
|`certificate`|`--scenario ID`，可选 `--key K` 或 `--id CERT-ID`；都不给则列出该场景全部核定单。指定单据时返回 `issued`（签发时冻结的分值、泵量、逐拍实流/瓶颈墙厚/实挖余量与情景覆盖）和 `current`（以当前最新读数重新核对同一组已签发泵量与原作业的资格）。|

## 单位与离散规则

- 每拍 60 min，从 1 连续编号，最多 1000 拍。拍初冻结工序及已挖未回填层，拍后实作按提交版本排序，新暴露从下一拍生效。
- `M`、`D`、`C`、`mass` 为 kg/拍，范围 0–1000，`C` 至少为 1。按固定优先序取请求量、剩余泵量及有效能力三者最小值。闭锁使有效能力归零。`allocation` 中最后一路的 `remaining` 是站端余量。
- 温度为 −30 至 30 °C，供温不得高于回温。换热 `Q=4m(回温−供温)`，单位 kJ/拍。带流缺温按零换热暂计，同时停工。独立凭证 `Q` 为 0–240000 kJ/拍。每次测温保留实测拍、到达版本、来源和修订号。
- `G`、每层的逐孔 `X` 为 0–10000 kJ/拍。`W=G+ΣX`，`U=E旧+Q−W`，`E新` 裁剪到 `[0,Emax]`，记录弃冷和未抵消热。`Emax` 为 1–1000000 kJ。`K` 为 1–1000 kJ/dm²，教学半径 `isqrt(E新//K)`，单位 dm。
- 孔距为 1–100 dm。轴向搭接是左右半径之和减孔距。正搭接时逐整数格点取两圆半宽较小者，最大半宽的两倍为边墙厚；记录第一个达到最大值的格位。全排取最薄边并列出全部瓶颈。
- `H` 为 1–100 dm，`a` 为 1–1000 kPa，`p0` 为 0–1000 kPa，`c` 为 1–1000 kPa/dm。实作荷载需求 `P=p0+Σa`，承载 `A=cB`，余量 `A−P`，单位 kPa。无实挖层时无实挖承载风险。
- `beta` 为 0–1 mm/kJ，`smax` 和 `Smax` 为 0–1000000 mm，接受整数或有理数字符串。解冻时零泵量、零请求，增加 `beta×Σmax(0,E旧−E新)` mm 沉降。精确分数输出为约分字符串，等值合格。

## 回执、恢复和历史

退出码 `0` 为成功，`2` 为语法或前置拒绝，`3` 为版本或身份冲突，`4` 为存储故障，`5` 为审计差异。拒绝不消耗版本。用原键和原载荷找回丢失的成功回执。SQLite 写事务先锁库再比较版本，联合推进的站端、帷幕及开挖分录一同提交。历史测温更正从受影响拍开始逐拍结转，实际分流、施工层位和暴露沿用原始事实。历史快照及变更可按提交版本读取。事故原因追加会重设下一次复工所需的新拍门槛，停工期间仍结算换热及沉降。

## 节流核定单（离线评分）

`certify` 为联合演练签发一张可复核的节流核定单，只用实际作业经过证明可供流节省的数量；它不触发任何业务分录，实挖、热账与停复工仍按原命令办理。核定单独立保存在同一 SQLite 库的 `certificates` 表，关库重开后可用 `certificate` 查回签发依据与当前资格，原场景 `audit` 不受影响。

受理条件（首版）：`joint` 模式；从开账到 `end_tick`（≤6 拍）各拍帧阶段均为 `freeze`；区间内没有堵塞或缺温记录；区间内至少有一笔成功的 `excavation cut`。申请的 `tiers` 按拍给出允许试算的整数泵量档（每拍 ≤4 档，必含该拍原泵量，其余档不得高于原档）；可选 `reviews` 至多 4 种复核测温情景，每种是 `{"<tick>":{"<hole>":{"supply":..,"return":..}}}` 的定位改读数，代入时其余读数保持签发时的值。

核定固定已记的逐孔需求、温度、地下水 `G` 与每笔实挖/回填的办理位置（暴露层位取各拍帧记录的在位层，作业改变的暴露从后续拍生效）。对全部档位组合用 `station.distribute`/`station.exchange` 重新配流换热，用 `curtain.heat` 的能量上下限与 `isqrt(E//K)` 整数半径、`curtain.wall` 逐拍结转墙厚，再用 `excavation.loading` 核对每拍在位层和每笔实挖目标层的承载余量；任一拍出现缺温/停工条件或某笔原作业在原位置承载不足，该泵组即不可证明。计分取区间内逐孔实流之和相对原账的差额，签发其中最大正节流量及对应一整组泵量；没有正节流量时回执 `status` 为 `no_scorable_plan` 并说明无可计分方案。回执保留每组候选的可行性摘要，以及签发泵组各拍实流、能量、瓶颈墙厚和各次实挖余量。

同分方案的情景取舍：先在签发读数下取最大节流量泵组；对每种复核情景先算原供流——原供流在某情景下也撑不住原作业时，该情景在 `original_unsupported_reviews` 单独列出，不参与覆盖比较。其余情景下，能覆盖更多情景（严格包含并至少多一种）的方案优先；覆盖互不包含时由实现做稳定取舍：泵量向量自首拍起字典序最大者（供流靠前）优先，再按枚举序。回执 `selected.covers`/`selected.losses` 标明所选方案撑得住哪些情景、在哪些情景失去哪笔实挖的承载依据。

签发后经正常 `station temperature` 办理正式更正，再查 `certificate --scenario S --key K`：`issued` 永远是签发时冻结的分值、泵量与证据（可按旧版查询）；`current` 只用新版读数重新核对**同一组已签发泵量和原作业**，不重新搜索方案——若所选泵组在新读数下使某拍试算墙厚归零、某层实挖失去依据，`current.qualified` 为 `false` 并给出失败原因；即使新读数下换一组泵量仍能省同样多的流，旧单也不会复活，需另开新单。

双孔验收样例（种子即 `demo.config()` 的 A/B 两孔：`C=K=10,E=90,Emax=160`，孔距 4，两层各 `X=10`，`p0=2,c=3`）：前三拍每孔请求 10、供回温 −5/−4、原泵量 20；前两拍 `G` 各 20，第二拍后实挖第一层，第三拍 `G` 各 30。原账第二拍两孔能量 130、墙厚 4。头两拍档位 `[0,10,20]`、第三拍仅 `[20]` 时，最大可证节流量为 20：`20/0/20` 与 `0/20/20` 的第二拍能量均为 90、墙厚 4 可实挖；`10/10/20` 因优先序配流得到第二拍能量 130/50、墙厚 0，被拒。两个复核情景分别只把第一拍或第二拍 A 孔回液改为 −5：原供流两者都能支撑；`20/0/20` 只撑第二拍下修，`0/20/20` 只撑第一拍下修。`tests/test_certificate.py` 以标准库 unittest 锁定上述数值、取舍与更正后的旧版查询/资格失效流程。

## 后续范围

串联支路回温传播、冷冻机离散功率调度、分深度地下水热迁移、异形孔列的二维绕流缺口、临时支撑安装与卸载分载、分区解冻排序、沉降监测反演、多工区共享站容量协调。
