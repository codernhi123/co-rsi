# 多人合作厨房

<!-- generated:local-development-resources begin -->
## 本地开发资源

> 数据和分析工具，不是完整模拟器。

- [下载厨房工具包](/docs/schema/kits/agx-kitchen-kit.zip) — 布局读取、日志标定与近似排程示例。
- [公开厨房地图数据](/docs/schema/maps/kitchen.html) — 三张布局、设备位置、公开菜谱与时长。
<!-- generated:local-development-resources end -->

<!-- generated:kitchen-mapdata-uses begin -->
## 地图数据能做什么：厨房

用 `rows[y][x]` 和 `walkable_open/closed` 做多人路径规划与避碰：将厨师位置投到格子，规划工作台邻格路线，预约格子和边以减少冲突，按观察中的舱门状态选择掩码。连续移动和厨师碰撞仍需用本人 `training.jsonl` 校准，格子可走不保证实际无碰撞。

根据食材箱、砧板、灶台、水槽、盘架和出餐口的位置，搜索工作站分工、接力点与动线。Market 两侧需要传递物品；Ferry 需要考虑舱门开关，不能把所有格子始终视作连通。

用公开菜谱、加工时长、订单耐心与计分数值做离线排程优化：哪个厨师做哪道菜、先做哪道、何时准备食材、装盘和出餐。数据包含菜谱候选与订单间隔，不包含未来订单。用本人日志中的真实订单序列比较调度方法。

工具包的 `sim/optimize.py` 演示简化协作环境中的分工与顺序搜索。它忽略搬运、接力、连续碰撞、精确交互、动态订单和火灾，估计时间不是比赛分数。先用 `calibrate/fit.py` 从本人日志标定普通移动，再扩展和校准自己的模型；保留未参与优化的对局验证，在本地优化完成后再提交。

NPZ 与 JSON 完整对应。数值数组可用 `np.load(path, allow_pickle=False)` 读取；直接使用 `tile_codes`（ASCII 数值）、`walkable_open/closed`（[y,x] 布尔掩码）、`spawns_xy` 和 `station_xy`。完整文字与结构存入 `structure_utf8` 的 UTF-8 uint8 字节，数值存于 `i/f/b` 池，可用 `tools/read_map.py` 还原。提交时只打包 Python 和 NPZ，普通 JSON 留在本地。平台不提供模拟器或 SDK。
<!-- generated:kitchen-mapdata-uses end -->

[历史 JavaScript 参考](/docs/schema/kitchen.legacy-javascript.zh.md)。

Python 源码、ZIP、权重与消息准入边界，以及打包自己的文件，见 [共同提交指南](#/docs/python-submissions)。

本页同时供参赛者和 AI 助手使用：规则、完整字段、地图、JSON Schema、示例与提交协议集中在一份文档。可[下载全文](/docs/kitchen.zh.md)，或将全文交给 AI 编写策略；[观察 schema](/docs/schema/kitchen.observation.schema.json) 与[动作 schema](/docs/schema/kitchen.action.schema.json) 也可单独下载。平台不提供模拟器或 SDK，请根据规则文档和自己对局的日志、回放来改进。机器规则身份由 API 提供，示例以 `current` 表示，不用作公开标题。 唯一 Python 最小示例下载见第 11 节；上传是否可用以比赛实际公布的接口为准。

## 1. 概述

四个独立席位各控制一名厨师，合作完成三关订单。目标是提高团队完成率。榜分是排位分：赛前按同队四人的排位分预估本局完成率，实际完成率高于预估则四人一起加分、低于则一起扣分；平台补位账号的排位分固定不变（公式、离场与队友保护见第 10 节）。同分按计分场次降序、稳定报名顺序处理。四席共享原始团队结果，策略上下文、变量和源码各自隔离。

## 2. 一局的流程

默认配置按 `harbor → market → ferry` 顺序运行 1800、2100、2400 tick；频率 10 Hz，对应 180、210、240 秒。每关结束记录分数与星级并重建下一关的订单、物品和连击；最后一关结束 `done=true`，四席 `scores` 相同、`ranks` 均为 0。

![一局时序：冻结观察、调用与统一结算](/docs/img/kitchen-timeline.svg)

每个 tick 先冻结同一份公开观察，再逐席调用仍存活的 `act(o)`；所有动作校验后才统一推进世界。推进顺序固定为：舱门切换与推出、两次半步移动与墙体推出/厨师分离、冻结声明竞争和交互（非 `use` 先于 `use`）、投掷十二小步、散落原料上限、烹饪与焦糊、火势年龄和传播、传送带、脏盘回收、订单倒计时与生成、signal 写入、守恒审计。策略异常、超时或结构非法只 fault 当前席位，当前动作替换为空对象，之后不再调用该席，其他席继续。

## 3. 规则详解

### 交互协议（Interaction contract）

目标应为工作台自身的整数坐标，包括原料箱、盘架和回收口；地面物品应取位置的 `floor(x), floor(y)`。交互在两次半步移动结束后结算。对于实体格矩形 `[x,x+1] × [y,y+1]`，将厨师中心投影到矩形最近点，二者的欧氏距离须不超过 **0.65 格**；不扣除厨师半径。无需预先面向目标，交互会将朝向转向目标。地面拾取要求中心到物品不超过 **0.8 格**；地面放置要求中心到目标格中心不超过 **1.2 格**。灭火器采用独立喷洒射程，不受工作台触及距离限制。

|动作与手持物|目标|满足条件后的效果|
|---|---|---|
|空手 `grab`|原料箱|生成并持有一份生原料。|
|空手 `grab`|非空盘架 `Y` 或回收口 `U`|取出栈中最后一个盘子。|
|空手 `grab`|有物品的台面、砧板、灶台、传送带或关闭舱门|拿起物品，包括锅、平底锅和灭火器。|
|空手 `grab`|地面格|拿起该格内距离最近且可触及的物品；同距按物品 id 排序。|
|持物 `grab`|空台面 `C`、传送带或关闭舱门|放下物品。|
|持物 `grab`|空砧板 `B`|仅接受可切配的生原料，不接受盘子或锅。|
|持物 `grab`|空灶台 `H`|仅接受锅或平底锅。|
|持物 `grab`|地面或打开的舱门|放在目标格中心，不与其他地面物品组合。|
|持原料 `grab`|工作台上的锅、平底锅或盘子|按下述条件投料或组合，成功后原料实体被消耗。|
|持盘 `grab`|工作台上已切配、可装盘的原料|原料加入手持盘子，原料实体被消耗。|
|持盘 `grab`|工作台上的成品锅或平底锅|将成品倒入手持盘，空锅留在原格。|
|持成品锅或平底锅 `grab`|工作台上的盘子|将成品倒入目标盘，空锅继续手持。|
|持脏盘 `grab`|未满水槽 `W`|盘子入队并初始化清洗进度。|
|持有食物的干净盘 `grab`|出餐口 `P`|交付完全匹配的当前订单，否则保留盘和食物。|
|持原料 `grab`|垃圾桶 `X`|删除原料，清空手部。|
|持有内容物的盘、锅或平底锅 `grab`|垃圾桶 `X`|只清空内容物，容器继续手持；盘子保留 clean 状态，锅重置全部烹饪字段。|
|空手 `use`|有可切配生原料的砧板|增加一个切配进度单位。|
|空手 `use`|非空水槽|对最早入队的盘增加一个清洗进度单位；完成后移到配对盘架。|
|持灭火器 `use`|整数瞄准格|朝格中心喷洒，灭火器继续手持，无弹药计数。|
|持原料 `throw`|连续坐标目标点|沿该方向投掷；目标距离不缩短固定最大射程。|

原料箱、盘架和回收口不接受放置。水槽只收脏盘，容量为四个盘子。空手操作垃圾桶、不适当目标及失败组合不会改变手持物。着火实体格拒绝普通交互，唯一例外为空手拿起灭火器。使用 `grab` 可将灭火器放回空台面。

### 竞争与反馈（Contests and feedback）

交互在两次半步移动后、修改库存前采集争用请求。固体台面按可达性、火焰限制和资源可用性筛选，合格请求按台面坐标和动作分组；同一组的请求互相取消。地面拾取按冻结状态选中的物品 ID，放置按地面目标格分组。各自丢入同一垃圾桶可独立执行，灭火喷射和抛掷也不占用争用组。不同阶段按先抓取／抛掷、后使用的顺序处理，所以同一拍放下原料后可以开始切菜。

`act_ok` 是内部及回放字段，**策略观察的 `chefs[]` 和 `me` 均不包含它**。`act`、`target` 只回显声明，不表示成功。应比较下一拍手持 id、物品位置与内容、进度、订单和事件。没有通用失败事件；`contest`、`serve_rejected` 是显式例外，普通距离不足不会发出失败事件。

<!-- kitchen-detail:8 -->
说明：`chefs.act/target` 只回显上一拍声明；冻结观察不含其他席位的本拍意图或私有任务锁。`signal` 没有平台定义的任务编码，不能由未识别信号推断队友任务。

### 物品词汇、烹饪与出餐（Item vocabulary, cooking and service）

原料 `name` 只使用 `tomato`、`onion`、`mushroom`、`cabbage`、`shrimp`、`rice`，不是本地化显示名。原料 `state` 为 `raw`、`chopped` 或 `burnt`，创建时即包含值为零的 `chop`。切配保留 id。锅状态为 `empty`、`cooking`、`done`、`burnt`；**`mess` 是计算所得的成品类型，不是物品状态**。盘子使用 `clean` 和 `contents`，没有 `state`；灭火器也无这些字段。所有现存实体均在 `items[]` 中，包括手持、栈中、就餐、地面和飞行物品；`me.held` 指向 `loc:{"chef":seat}` 的实体。id 在消耗或删除前稳定，但新关会重新编号。

锅和平底锅的 `contents` 始终保留原料键，例如 `["tomato","tomato"]`，煮熟后也不替换。盘子内容使用精确成分字符串：`tomato:chopped`、`cabbage:chopped`、`rice:cooked`、`shrimp:fried`、`tomato_soup`、`onion_mushroom_soup`；盘中食物被火烧后变为 `["burnt"]`。`recipes.<id>.name` 是显示名，原始 JSON 中可能包含中文；策略须使用配方 id 和成分键，不应采用子串匹配或翻译名称。

锅接受切配后的番茄、洋葱、蘑菇及生米，最多三份；平底锅只接受一份切配后的虾，不接受米。米饭和虾因此必须分别烹饪。焦糊原料或锅不接受投料。每次投料按常数表增加 required，设为 `cooking`，重置 `done_age` 和 `warning`，但**保留累计 progress**。未焦糊且未满的成品锅也可继续投料。只有未着火灶台上的锅推进烹饪；当 `progress >= required` 时即成为 `done`，不等待满锅。三份番茄生成番茄汤，两份洋葱加一份蘑菇生成洋葱蘑菇汤，一份米生成熟米，一份平底锅虾生成煎虾；其他成品锅组合为不可装盘的 `mess`。第四份原料被拒绝，不会直接改变状态。建议先备齐原料，或装料期间将锅移离灶台。

干净盘可在两个手持方向接受切配后的番茄或卷心菜，也可在两个倒出方向接受成品。最多三个不重复成分；汤必须单独装盘，汤与其他食物的组合会失败。清洗始终作用于 `stack[0]`；物品的 `wash` 与水槽行显示同一进度。成功 `use` **25** 次后盘子变干净、移除 `wash`，并进入 `level.pairs` 指定的盘架。

`done_age` 在煮熟时归零，只在之后仍位于未着火灶台的成品状态下递增。锅的警告和焦糊年龄为 **100/160**，平底锅为 **80/120**。移走会暂停烹饪及成品老化。焦糊保留锅，但内容物不可用且点燃所在格；先灭火，再拿锅到 `X` 清空，最后放回灶台。

出餐方式为持干净食物盘对 `P` 执行 `grab`。排序后的成分必须与当前订单完全相同，匹配时先选剩余时间最短者，再选最低订单 id。先增加 `streak`，再计算 `floor(base × 0.3 × remaining / patience) × min(streak,4)`，因此第一次正确出餐也可能有小费。错误菜品增加 `wrong_serve`，但不消耗盘子、不改变分数或连击。正确出餐清空手部，盘子清空并变脏进入就餐状态，**100** 拍后进入 `U`。回收流程为 `grab U → grab W → 空手 use W`。订单过期使当前关分数减 **10**、最低为零，并清空连击。

### 移动、投掷与环境机制（Movement, throws and hazards）

坐标单位为格，原点在左上角，x 向右、y 向下，格中心为 `(x+0.5,y+0.5)`。厨师为半径 **0.3** 的圆。移动分量在 `[-1,1]` 内，长度大于一的向量归一化，小于一则按比例减速；速度为每拍 **0.36** 格。每拍两次半步，墙体与厨师分离次数均有界。当前墙体处理最多重试八轮，遇到循环提前停止；必要时在先前可达地板分量中寻找合法投影。厨师分离有界，因此狭窄地形仍可能短暂重叠，静止厨师也可能阻挡通道；没有通行优先权或自动绕路。完全重叠时低席位向左、高席位向右分离。坐标舍入到四位小数。冲刺须移动长度大于 `0.1` 且冷却为零，持续 **3** 拍、倍率 **2.6**，冷却设置为 **12 + 3**；合法但移动不足的冲刺请求无效果。

<!-- kitchen-detail:3 -->
每次墙体推出遍历以当前中心的整数格为基准，按 y 再 x 枚举 3×3 邻域；中心落在实体格内部时，按 `(距离,fx,fy)` 字典序最小的面推出，并列依次偏向左、上、下、右。厨师分离使用最多三轮 Jacobi：每轮先累积所有厨师配对的对称位移，再统一应用并分别做墙体推出。

<!-- kitchen-detail:4 -->
冲刺冷却在新请求判定前递减，触发后同拍先递减冲刺剩余拍数，再做冲刺移动。从零冷却且移动长度大于 0.1 请求冲刺后，接下来三次观察依次为 `(dash_ticks,dash_cooldown)=(2,15),(1,14),(0,13)`；已有冷却为 1 的拍也可在递减后触发新冲刺。

传送带是**不可通行的实体格**，不输送厨师。使用 `grab` 放置或拿取格上实体。每 **10** 拍沿箭头移动最多一格，目标必须为相邻、空闲且未着火的传送带格；循环处理可利用同拍腾出的空间。地面或飞行物品不随传送带移动。

<!-- kitchen-detail:7 -->
每个传送带拍按坐标元组 `(x,y)` 升序反复扫描，直至整遍没有变化；每拍以物品 id 集合去重，限制每件物品最多移动一次，不按行优先或物品 id 顺序扫描格子。

舱门打开时为地面，关闭时为可放物的实体格。观察为 `{state:"open"|"closed",next_toggle_tick:<关内拍数>}`；周期和行号见下方从源码生成的地图数据。关闭时将重叠厨师推出到该行上方或下方；该行地面物品在目标格空闲时转为格上实体，否则向上或向下移出。打开时格上物品落在该格中心，并清除舱门火焰。投掷可穿过打开的舱门，关闭时则按实体落点处理。

<!-- kitchen-detail:5 -->
Ferry 舱门初始打开，以关内 `tick % 500 < 300` 判开；第 300 拍在移动前关闭，第 500 拍重新打开。关门时符合重叠条件且位于中心线 `y=5.5` 或其上方的厨师向上推出，下方的向下推出；地面物品按 id 的数字部分升序处理，决定谁先占用舱门格。

只能投掷原料，沿目标连续坐标方向以 **1.2** 的速度、**5.0** 的最大距离飞行。每拍十二小步，先检查半径 **0.45** 内空手且非投掷者的厨师，再检查实体碰撞；接取候选按距离、x、y、席位排序。撞到实体时，可将可切生原料放上空砧板，将原料放上其他非灶台空承载格，或投入相容锅、平底锅、盘。失败则落在碰撞前的自由位置；射程耗尽则落在当前位置。拾取时目标取落点所在整数格。超过 **24** 个散落原料时，先清地面再清飞行物，各类内部按最早 id 清除。

火焰初始 hp 为 `1.0`、age 为 `-1`，每 **40** 个正年龄拍向四邻可燃格蔓延：台面、原料箱、砧板、灶台、传送带和关闭舱门。火会烧坏原料、有食物的盘和锅，但不删除锅；不会伤害厨师，也不增加独立移动障碍，移动仍由格子实体属性控制。持灭火器 `use` 从厨师中心朝目标格中心瞄准，不依赖旧朝向，交互也更新朝向。喷洒覆盖距离不超过 **3.0**、方向余弦至少 **0.8191520442889918** 的火焰（半角 35 度），每次扣 **0.25** hp；瞄准格无需满足工作台触及距离，也不检查墙体遮挡。

<!-- kitchen-detail:6 -->
烹饪阶段点燃的新火在本拍火焰阶段从 age=-1 增至 0；传播阶段点燃的新火本拍仍为 -1，下拍才增龄至 0。火源按坐标元组 `(x,y)` 升序，候选依次按上、右、下、左入队，最后按队列点燃；同格首次点燃生效，重复候选无效。公开 `fires[]` 不含 age，应按事件与上述阶段复现。

### 订单、重置与随机性（Orders, resets and randomness）

第零拍生成首单，后续先递减倒计时再处理过期和生成。第二单在关内第 30 拍出现，此后使用地图间隔，最多 **5** 张有效订单。少于两单时会将下一单提前至最多 30 拍后。配方按原始有序列表，由 Python `random.Random(f"{seed}:{level_index}:{level_id}").choice` 选择；种子、配置、动作相同则确定，未来订单及对局种子不可观察。

<!-- kitchen-detail:9 -->
说明：首单与后续配方抽样共用同一 Python `Random` 流；复现环境为项目支持的 Python 3.12。下列固定 `seed:index:level_id` 测试向量给出按原始候选顺序连续抽样的前五个配方，不表示种子可被策略观察；自写 xorshift 的同编号种子不是官方订单序列。

<!-- generated:recipe_vectors begin -->
|种子串|前五个配方键|
|---|---|
|`0:0:harbor`|onion_mushroom_soup, tomato_soup, garden_salad, garden_salad, tomato_soup|
|`0:1:market`|tomato_soup, garden_salad, shrimp_rice, tomato_soup, garden_salad|
|`0:2:ferry`|garden_salad, onion_mushroom_soup, tomato_soup, harbor_platter, harbor_platter|
|`2:0:harbor`|tomato_soup, onion_mushroom_soup, tomato_soup, tomato_soup, tomato_soup|
|`2:1:market`|tomato_soup, garden_salad, garden_salad, garden_salad, garden_salad|
|`2:2:ferry`|tomato_soup, harbor_platter, harbor_platter, garden_salad, onion_mushroom_soup|
<!-- generated:recipe_vectors end -->

换关后厨师空手回到给定出生点，移动及动作状态重置。订单、物品 id、关分、小费和连击重新开始，订单 id 从零计数。`tick` 保持全局连续，`level.tick` 从零开始，已完成关分保留在 `score.levels`。策略顶层变量跨关保留，应在 `level.index` 改变时清理地图相关缓存。各席 `Math.random` 使用独立确定性随机流，由对局种子、席位和规范化模拟身份单向派生，不与队友或订单生成器共用。

## 4. 常数表

下列表由权威规则数据、关卡 JSON 和可信流限制生成，标记之间禁止手改。

<!-- generated:constants begin -->
|名称|数值|单位|含义|
|---|---|---|---|
|`PARTICIPANT_COUNT`|4|seats|厨师席位数|
|`TEAM_IDS`|0,0,0,0|team ids|四席均属于队伍 0|
|`TICK_HZ`|10|Hz|决策与物理频率|
|`RADIUS`|0.3|tile|厨师碰撞半径|
|`SPEED`|0.36|tile/tick|普通移动速度|
|`DASH_MULT`|2.6|multiplier|冲刺速度倍率|
|`DASH_TICKS`|3|tick|冲刺持续时间|
|`DASH_COOLDOWN`|12|tick|冲刺基础冷却|
|`REACH`|0.65|tile|实体台面交互距离|
|`FLOOR_REACH`|0.8|tile|地面拾取距离|
|`CHOP_TICKS`|25|tick|切菜阈值|
|`WASH_TICKS`|25|tick|洗盘阈值|
|`SOUP_VEG_TICKS`|60|tick/ingredient|每份蔬菜所需时间|
|`RICE_TICKS`|80|tick|米饭所需时间|
|`FIRE_SPREAD_TICKS`|40|tick|火势传播周期|
|`BELT_PERIOD`|10|tick|传送带周期|
|`DINING_TICKS`|100|tick|脏盘回收延迟|
|`MAX_ORDERS`|5|orders|同时订单上限|
|`EXPIRY_PENALTY`|10|points|过期订单扣分|
|`TIP_RATE`|0.3|ratio|小费倍率|
|`MAX_STREAK`|4|services|小费连击倍率上限|
|`LOOSE_CAP`|24|items|地面与飞行原料上限|
|`POT_WARN`|100|tick|锅警戒年龄|
|`POT_BURN`|160|tick|锅焦糊年龄|
|`PAN_FRY`|50|tick|平底锅虾加工时间|
|`PAN_WARN`|80|tick|平底锅警戒年龄|
|`PAN_BURN`|120|tick|平底锅焦糊年龄|
|`SPRAY_RANGE`|3.0|tile|灭火器范围|
|`SPRAY_POWER`|0.25|hp|每次喷洒削减火势 hp|
|`THROW_SPEED`|1.2|tile/tick|投掷速度|
|`THROW_RANGE`|5.0|tile|最大投掷距离|
|`CATCH_RADIUS`|0.45|tile|接物半径|
|`SPRAY_COS`|0.8191520442889918|unitless|灭火器瞄准余弦阈值|
<!-- generated:constants end -->

<!-- generated:recipes begin -->
|菜谱键|名称|组件|基础分|耐心 tick|
|---|---|---|---|---|
|`garden_salad`|田园沙拉|cabbage:chopped, tomato:chopped|20|700|
|`tomato_soup`|番茄浓汤|tomato_soup|25|900|
|`onion_mushroom_soup`|洋葱蘑菇汤|onion_mushroom_soup|30|950|
|`shrimp_rice`|香煎虾饭|rice:cooked, shrimp:fried|35|1100|
|`harbor_platter`|港湾拼盘|cabbage:chopped, rice:cooked, shrimp:fried|45|1300|
<!-- generated:recipes end -->

<!-- generated:levels begin -->
|关卡|名称|尺寸|时长 tick|订单间隔 tick|候选菜谱|星级阈值|出生点|
|---|---|---|---|---|---|---|---|
|`harbor`|码头小馆|13×9|1800|170|garden_salad, tomato_soup, onion_mushroom_soup|250/450/620|(2.5,1.5); (10.5,1.5); (2.5,7.5); (10.5,7.5)|
|`market`|夜市分隔厨房|15×9|2100|160|garden_salad, tomato_soup, shrimp_rice|250/450/700|(2.5,2.5); (4.5,6.5); (10.5,2.5); (10.5,6.5)|
|`ferry`|渡轮厨房|15×11|2400|140|garden_salad, tomato_soup, onion_mushroom_soup, shrimp_rice, harbor_platter|300/600/1080|(3.5,1.5); (11.5,2.5); (3.5,8.5); (11.5,8.5)|
<!-- generated:levels end -->

<!-- generated:initial_items begin -->
|关卡|初始实体|
|---|---|
|`harbor`|pot×2, extinguisher×1, plate×4|
|`market`|pot×2, pan×1, extinguisher×2, plate×4|
|`ferry`|pot×3, pan×2, extinguisher×1, plate×5|
<!-- generated:initial_items end -->

<!-- generated:tiles begin -->
|字符|含义|
|---|---|
|`.`|floor|
|`C`|counter|
|`T/O/M/L/S/R`|tomato/onion/mushroom/cabbage/shrimp/rice crate|
|`B`|board|
|`H`|stove|
|`W`|sink|
|`Y`|plate rack|
|`U`|return stack|
|`P`|pass|
|`X`|bin|
|`> < ^ v`|conveyor|
|`=`|hatch|
|`#`|wall or outside|
<!-- generated:tiles end -->

## 5. 场地与地图

![三关地图、坐标轴和关键点位](/docs/img/kitchen-map.svg)

原点是每张图左上格角，x 向右、y 向下，格中心为 `(x+0.5,y+0.5)`；单位是 tile。完整地图逐拍位于 `level.rows[]`，静态字段还有 `width`、`height`、`pairs`、`ret`、`hatch`、`recipes` 和 `stars`。`B/H/W/Y/U/P/X` 分别是砧板、灶台、水槽、盘架、回收口、出餐口和垃圾桶；`T/O/M/L/S/R` 是六类原料箱，箭头为传送带，`=` 为舱门。图中标注每关全部设施、四个出生点、原点和轴向。

关键点位坐标由 `level.rows` 下发：`pairs` 是水槽到盘架映射，`ret` 是回收口，出生点为连续坐标。订单和物品通过 `items[].loc` 与 `orders[]` 下发，不另发地图副本。

<!-- generated:maps begin -->
### 完整地图数据（Complete map data）
坐标从零开始，x 向右、y 向下。下方逐字给出第 y 行，格中心为 (x+0.5,y+0.5)。三图为同一班次的连续三关，并非三个独立班次。

#### harbor

```text
CCCTCOCMCLCCC
C...........P
B...........P
B..CCHHCC...C
C...........C
C..CCBCCC...Y
C...........W
C...........U
CCXCCCCCCCCCC
```

|字符|坐标 (x,y)|
|---|---|
|`B`|(0,2), (0,3), (5,5)|
|`C`|(0,0), (1,0), (2,0), (4,0), (6,0), (8,0), (10,0), (11,0), (12,0), (0,1), (3,3), (4,3), (7,3), (8,3), (12,3), (0,4), (12,4), (0,5), (3,5), (4,5), (6,5), (7,5), (8,5), (0,6), (0,7), (0,8), (1,8), (3,8), (4,8), (5,8), (6,8), (7,8), (8,8), (9,8), (10,8), (11,8), (12,8)|
|`H`|(5,3), (6,3)|
|`L`|(9,0)|
|`M`|(7,0)|
|`O`|(5,0)|
|`P`|(12,1), (12,2)|
|`T`|(3,0)|
|`U`|(12,7)|
|`W`|(12,6)|
|`X`|(2,8)|
|`Y`|(12,5)|

初始出生点、水槽→盘架配对、回收口、舱门时序及实体位置：

```text
{
  "spawns": [[2.5, 1.5], [10.5, 1.5], [2.5, 7.5], [10.5, 7.5]],
  "pairs": {"12,6": "12,5"},
  "return": [12, 7],
  "hatch": null,
  "items": [
    {"kind": "pot", "at": [5, 3]},
    {"kind": "pot", "at": [6, 3]},
    {"kind": "extinguisher", "at": [0, 7]},
    {"kind": "plate", "rack": [12, 5]},
    {"kind": "plate", "rack": [12, 5]},
    {"kind": "plate", "rack": [12, 5]},
    {"kind": "plate", "rack": [12, 5]}
  ]
}
```

#### market

```text
CTCLCSCCCCHHHCC
C......C......P
B......C......P
B.....>>>.....C
C......C......Y
R......C......W
C......C......U
C......C.....XC
CXCBCCCCCCCCCCC
```

|字符|坐标 (x,y)|
|---|---|
|`>`|(6,3), (7,3), (8,3)|
|`B`|(0,2), (0,3), (3,8)|
|`C`|(0,0), (2,0), (4,0), (6,0), (7,0), (8,0), (9,0), (13,0), (14,0), (0,1), (7,1), (7,2), (14,3), (0,4), (7,4), (7,5), (0,6), (7,6), (0,7), (7,7), (14,7), (0,8), (2,8), (4,8), (5,8), (6,8), (7,8), (8,8), (9,8), (10,8), (11,8), (12,8), (13,8), (14,8)|
|`H`|(10,0), (11,0), (12,0)|
|`L`|(3,0)|
|`P`|(14,1), (14,2)|
|`R`|(0,5)|
|`S`|(5,0)|
|`T`|(1,0)|
|`U`|(14,6)|
|`W`|(14,5)|
|`X`|(13,7), (1,8)|
|`Y`|(14,4)|

初始出生点、水槽→盘架配对、回收口、舱门时序及实体位置：

```text
{
  "spawns": [[2.5, 2.5], [4.5, 6.5], [10.5, 2.5], [10.5, 6.5]],
  "pairs": {"14,5": "14,4"},
  "return": [14, 6],
  "hatch": null,
  "items": [
    {"kind": "pot", "at": [10, 0]},
    {"kind": "pot", "at": [11, 0]},
    {"kind": "pan", "at": [12, 0]},
    {"kind": "extinguisher", "at": [9, 8]},
    {"kind": "extinguisher", "at": [0, 7]},
    {"kind": "plate", "rack": [14, 4]},
    {"kind": "plate", "rack": [14, 4]},
    {"kind": "plate", "rack": [14, 4]},
    {"kind": "plate", "rack": [14, 4]}
  ]
}
```

#### ferry

```text
CTCOCMCLCSCRCCC
C.............P
B.............P
B....CCBCC....C
C.............X
C=============C
C.............C
H....CHHHC....Y
H.............W
C.............U
CXCCCCCCCCCCCCC
```

|字符|坐标 (x,y)|
|---|---|
|`=`|(1,5), (2,5), (3,5), (4,5), (5,5), (6,5), (7,5), (8,5), (9,5), (10,5), (11,5), (12,5), (13,5)|
|`B`|(0,2), (0,3), (7,3)|
|`C`|(0,0), (2,0), (4,0), (6,0), (8,0), (10,0), (12,0), (13,0), (14,0), (0,1), (5,3), (6,3), (8,3), (9,3), (14,3), (0,4), (0,5), (14,5), (0,6), (14,6), (5,7), (9,7), (0,9), (0,10), (2,10), (3,10), (4,10), (5,10), (6,10), (7,10), (8,10), (9,10), (10,10), (11,10), (12,10), (13,10), (14,10)|
|`H`|(0,7), (6,7), (7,7), (8,7), (0,8)|
|`L`|(7,0)|
|`M`|(5,0)|
|`O`|(3,0)|
|`P`|(14,1), (14,2)|
|`R`|(11,0)|
|`S`|(9,0)|
|`T`|(1,0)|
|`U`|(14,9)|
|`W`|(14,8)|
|`X`|(14,4), (1,10)|
|`Y`|(14,7)|

初始出生点、水槽→盘架配对、回收口、舱门时序及实体位置：

```text
{
  "spawns": [[3.5, 1.5], [11.5, 2.5], [3.5, 8.5], [11.5, 8.5]],
  "pairs": {"14,8": "14,7"},
  "return": [14, 9],
  "hatch": {"row": 5, "period": 500, "open_ticks": 300},
  "items": [
    {"kind": "pot", "at": [6, 7]},
    {"kind": "pot", "at": [7, 7]},
    {"kind": "pot", "at": [0, 7]},
    {"kind": "pan", "at": [8, 7]},
    {"kind": "pan", "at": [0, 8]},
    {"kind": "extinguisher", "at": [14, 6]},
    {"kind": "plate", "rack": [14, 7]},
    {"kind": "plate", "rack": [14, 7]},
    {"kind": "plate", "rack": [14, 7]},
    {"kind": "plate", "rack": [14, 7]},
    {"kind": "plate", "rack": [14, 7]}
  ]
}
```
<!-- generated:maps end -->

## 6. 观察格式

`act(o)` 每拍收到冻结 JSON；真实策略观察在共同字段上增加当前 `seat` 和同席复制对象 `me`。以下字段表覆盖递归路径：

|路径|类型/单位|下发与可见性|
|---|---|---|
|`level.count`, `level.index`, `level.duration_ticks`, `level.height`|整数配置|每拍下发，关内固定|
|`level.remaining_ticks`, `items[].contents`, `score.levels`, `score.streak`, `score.tips`, `score.total`|时钟、数组与分数|每拍下发，动态共享状态|
|`game_id`, `rules_version`|string|每拍；公共身份字段|
|`tick`, `time`|integer / seconds|每拍；全局时钟|
|`level.id/index/count`|字符串与非负整数|每拍；当前关卡身份与序号|
|`level.tick/duration_ticks/remaining_ticks`|非负整数 tick|每拍；当前关卡时钟|
|`level.width/height`|正整数 tile|每拍；地图尺寸|
|`level.rows[]`|字符串；x 向右、y 向下|每拍；完整地图|
|`level.pairs`, `level.ret[]`, `level.hatch`|映射、整数坐标、舱门对象或 null|每拍；公共场地状态|
|`level.recipes[]`, `level.stars[]`|菜谱键数组、三档分数|每拍；当前关卡配置|
|`chefs[]`|四个对象；x/y 为 tile 坐标、facing 为弧度|每拍；四席位置、手持 id、上拍动作和冲刺状态，队友可见|
|`chefs[].seat`, `chefs[].x`, `chefs[].y`, `chefs[].facing`, `chefs[].held`, `chefs[].dash_cooldown`, `chefs[].dash_ticks`, `chefs[].act`, `chefs[].target`|席位、坐标、朝向、物品 id、计数或 null|每拍；冻结快照，队友可见|
|`items[]`|对象；位置按 loc 联合类型|每拍；共享台面、订单所需物品和加工状态，不含策略源码|
|`items[].loc.tile`, `items[].loc.stack`, `items[].loc.chef`, `items[].loc.floor`, `items[].loc.flight`, `items[].loc.dining`|互斥位置联合；坐标为 tile，flight 为坐标/速度|每拍；共享实体位置，flight 不公开内部 range|
|`fires[][]`|`[x,y,hp]`|每拍；共享火势|
|`stacks`|对象；盘架/回收为数量，水槽为 `{id,wash}`|每拍；共享库存|
|`orders[]`|id、recipe、剩余/耐心 tick|每拍；当前订单，不泄露未来|
|`orders[].id`, `orders[].recipe`, `orders[].remaining_ticks`, `orders[].patience_ticks`|整数、菜谱键、tick|每拍；当前订单|
|`recipes.<id>.name`, `recipes.<id>.components[]`, `recipes.<id>.base`, `recipes.<id>.patience_ticks`|名称、组件数组、基础分、耐心 tick|每拍；五道菜的静态表|
|`score.level/total/streak/tips/levels[]`|非负整数分数与关卡分数组|每拍；四席共享团队分数|
|`signals[]`|seat、0..15|每拍；上一拍非 null signal，fault 席位不再写新 signal|
|`events[]`|tick、level、type 加事件专属字段|每拍最近 64 项；传送带移动事件被过滤|
|`events[].tick`, `events[].level`, `events[].type`, `events[].id`, `events[].order`, `events[].recipe`, `events[].patience_ticks`|事件时钟、关卡、类型和订单字段|随事件类型出现；只读共享事件|
|`seat`, `me`|当前席位与同一 chef 对象|每拍；仅本席附加字段|
|`me.seat`, `me.x`, `me.y`, `me.facing`, `me.held`, `me.dash_cooldown`, `me.dash_ticks`, `me.act`, `me.target`|当前席位的 chef 字段|每拍；本席附加字段|

物品通过 `id` 关联厨师手持、格子和栈；下表列出按种类出现的字段，未出现不是零值。位置 `loc` 恰有一个分支，不能把手持物品排除出 `items[]`。

|字段|类型与单位|含义/出现条件|
|---|---|---|
|`items[].id`, `items[].kind`, `items[].loc`|string、种类、位置对象|所有物品；种类为 ingredient/pot/pan/plate/extinguisher|
|`items[].name`, `items[].state`, `items[].chop`|原料键、状态、非负整数进度|原料；成功 use 增加 chop，达到 25 即 chopped|
|`items[].contents`, `items[].progress`, `items[].required`|成分数组、非负整数 tick|锅/平底锅；progress 与 required 比较，内容原料键不变|
|`items[].done_age`, `items[].warning`|非负整数 tick、boolean|锅/平底锅；熟后灶台年龄与警告|
|`items[].clean`, `items[].contents`, `items[].wash`|boolean、成分数组、非负整数进度|盘子；wash 仅清洗期间出现，洗好后删除|
|`items[].loc.flight.x/y/vx/vy/from`|tile、tile/tick、席位整数 0..3|飞行原料；不含内部剩余 range|
|`level.hatch.state`, `level.hatch.next_toggle_tick`|open/closed、关内 tick|有舱门的关卡；无舱门时 hatch=null|
|`signals[].seat`, `signals[].signal`, `fires[][]`|席位 0..3、整数 0..15、[tile,tile,hp]|当前非空信号；火 hp 为正且不超过 1|

完整 JSON 来自 `Arena(20260928,{})` 默认三关班次、席位 0 的第零拍。初始实体和全部字段均保留，仅机器身份以 `current` 代替发布标签；由文档生成器可复现。

<!-- generated:observation begin -->
```json
{
  "game_id": "kitchen",
  "rules_version": "current",
  "tick": 0,
  "time": 0.0,
  "level": {
    "id": "harbor",
    "index": 0,
    "count": 3,
    "tick": 0,
    "duration_ticks": 1800,
    "remaining_ticks": 1800,
    "width": 13,
    "height": 9,
    "rows": ["CCCTCOCMCLCCC", "C...........P", "B...........P", "B..CCHHCC...C", "C...........C", "C..CCBCCC...Y", "C...........W", "C...........U", "CCXCCCCCCCCCC"],
    "pairs": {"12,6": "12,5"},
    "ret": [12, 7],
    "hatch": null,
    "recipes": ["garden_salad", "tomato_soup", "onion_mushroom_soup"],
    "stars": [250, 450, 620]
  },
  "chefs": [
    {"seat": 0, "x": 2.5, "y": 1.5, "facing": 0.0, "held": null, "dash_cooldown": 0, "dash_ticks": 0, "act": null, "target": null},
    {"seat": 1, "x": 10.5, "y": 1.5, "facing": 0.0, "held": null, "dash_cooldown": 0, "dash_ticks": 0, "act": null, "target": null},
    {"seat": 2, "x": 2.5, "y": 7.5, "facing": 0.0, "held": null, "dash_cooldown": 0, "dash_ticks": 0, "act": null, "target": null},
    {"seat": 3, "x": 10.5, "y": 7.5, "facing": 0.0, "held": null, "dash_cooldown": 0, "dash_ticks": 0, "act": null, "target": null}
  ],
  "items": [
    {"id": "i1", "kind": "pot", "contents": [], "progress": 0, "required": 0, "state": "empty", "done_age": 0, "warning": false, "loc": {"tile": [5, 3]}},
    {"id": "i2", "kind": "pot", "contents": [], "progress": 0, "required": 0, "state": "empty", "done_age": 0, "warning": false, "loc": {"tile": [6, 3]}},
    {"id": "i3", "kind": "extinguisher", "loc": {"tile": [0, 7]}},
    {"id": "i4", "kind": "plate", "clean": true, "contents": [], "loc": {"stack": "rack", "tile": [12, 5]}},
    {"id": "i5", "kind": "plate", "clean": true, "contents": [], "loc": {"stack": "rack", "tile": [12, 5]}},
    {"id": "i6", "kind": "plate", "clean": true, "contents": [], "loc": {"stack": "rack", "tile": [12, 5]}},
    {"id": "i7", "kind": "plate", "clean": true, "contents": [], "loc": {"stack": "rack", "tile": [12, 5]}}
  ],
  "fires": [],
  "stacks": {"sink@12,6": [], "rack@12,5": 4, "return@12,7": 0},
  "orders": [{"id": 0, "recipe": "garden_salad", "remaining_ticks": 700, "patience_ticks": 700}],
  "recipes": {
    "garden_salad": {"name": "\u7530\u56ed\u6c99\u62c9", "components": ["cabbage:chopped", "tomato:chopped"], "base": 20, "patience_ticks": 700},
    "tomato_soup": {"name": "\u756a\u8304\u6d53\u6c64", "components": ["tomato_soup"], "base": 25, "patience_ticks": 900},
    "onion_mushroom_soup": {"name": "\u6d0b\u8471\u8611\u83c7\u6c64", "components": ["onion_mushroom_soup"], "base": 30, "patience_ticks": 950},
    "shrimp_rice": {"name": "\u9999\u714e\u867e\u996d", "components": ["rice:cooked", "shrimp:fried"], "base": 35, "patience_ticks": 1100},
    "harbor_platter": {"name": "\u6e2f\u6e7e\u62fc\u76d8", "components": ["cabbage:chopped", "rice:cooked", "shrimp:fried"], "base": 45, "patience_ticks": 1300}
  },
  "score": {"level": 0, "total": 0, "streak": 0, "tips": 0, "levels": []},
  "signals": [],
  "events": [
    {"tick": 0, "level": 0, "type": "level_start", "id": "harbor"},
    {"tick": 0, "level": 0, "type": "order_new", "order": 0, "recipe": "garden_salad", "patience_ticks": 700}
  ],
  "seat": 0,
  "me": {"seat": 0, "x": 2.5, "y": 1.5, "facing": 0.0, "held": null, "dash_cooldown": 0, "dash_ticks": 0, "act": null, "target": null}
}
```
<!-- generated:observation end -->

观察 schema：`/docs/schema/kitchen.observation.schema.json`。对象关闭额外字段；动态 map 用正则属性名表达，物品位置使用互斥联合类型。

### 观察语义与事件（Observation semantics and events）

字段表中的所有字段每拍下发，并非只在初始化出现。地图身份、尺寸、时长、行、配方、星级阈值、水槽盘架配对和回收坐标在关内固定；剩余时间、舱门、物品、订单和分数随状态变化。`level.pairs` 将水槽坐标字符串 `"x,y"` 映射到干净盘架坐标字符串；`level.ret` 为脏盘回收格。`chefs[].target` 可包含浮点数，因为它会回显投掷目标；grab/use 的动作目标仍须为整数。

事件均含全局 `tick`、关索引 `level`、`type`。事件的 `order` 对应 `orders[].id`，应与关索引一起缓存。事件是最近一次刷出的批次，排除传送带移动后仅保留最后 64 条，并非累计历史。换关首拍仍可能带上一关结束事件，须核对事件自身 `level`。厨师对象没有 `fault` 字段；`fault` 事件记录席位，不能仅由没有信号认定故障。零信号会正常送达；省略 `signal` 会在该拍清空信号，信号变化事件可携带 `null`。

下表由引擎事件发出位置生成，各事件负载不同。`from` 可为物品 id、`"floor"`、格坐标或 `{"crate":[x,y]}` 等对象；`to` 可为坐标或位置对象。`tile` 是目标格坐标。`resource` 给出资源类别（`item`、`tile`、`floor`）与 ID。切配、清洗进度事件定期及完成时发出，不是每次成功 use 都发出。`belt_move` 只在回放中保留，从策略观察过滤；`end` 为终局事件。

|事件类型|附加负载字段（不含 tick/level/type）|
|---|---|
|`belt_move`|`from`, `item`, `to`|
|`bin`|`item`, `seat`, `waste`|
|`burnt`|`item`, `tile`|
|`catch`|`item`, `seat`|
|`chop`|`done`, `item`, `progress`, `seat`|
|`combine`|`into`, `item`, `seat`|
|`contest`|`act`, `seats`, `tile`, `resource`|
|`cooked`|`item`, `product`, `tile`|
|`despawn`|`item`, `waste`, `where`|
|`end`|`score`, `service_ratio`|
|`fault`|`seat`|
|`fire_out`|`seat`, `tile`|
|`fire_spread`|`from`, `tile`|
|`fire_start`|`tile`|
|`grab`|`from`, `item`, `seat`|
|`hatch`|`state`|
|`hatch_push`|`seat`, `to`|
|`land`|`floor`, `item`, `tile`|
|`level_end`|`delivered`, `expired`, `id`, `score`, `stars`|
|`level_start`|`id`|
|`order_expired`|`order`, `penalty`, `recipe`|
|`order_new`|`order`, `patience_ticks`, `recipe`|
|`place`|`item`, `seat`, `to`|
|`plate_return`|`plate`, `tile`|
|`pour`|`component`, `from`, `into`, `seat`|
|`serve`|`order`, `plate`, `points`, `recipe`, `seat`, `streak`, `tip`|
|`serve_rejected`|`contents`, `plate`, `seat`|
|`signal`|`seat`, `signal`|
|`spray`|`aim`, `seat`, `tiles`|
|`throw`|`item`, `seat`, `target`|
|`warning`|`item`, `tile`|
|`wash`|`done`, `plate`, `progress`, `seat`|

### 内嵌观察 Schema

<!-- kitchen-observation-schema begin -->
```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "/docs/schema/kitchen.observation.schema.json",
  "title": "Cooperative kitchen observation",
  "type": "object",
  "additionalProperties": false,
  "required": ["game_id", "rules_version", "tick", "time", "level", "chefs", "items", "fires", "stacks", "orders", "recipes", "score", "signals", "events", "seat", "me"],
  "properties": {
    "game_id": {"type": "string"},
    "rules_version": {"type": "string"},
    "tick": {"type": "integer", "minimum": 0},
    "time": {"type": "number", "minimum": 0},
    "level": {"$ref": "#/$defs/level"},
    "chefs": {"type": "array", "minItems": 4, "maxItems": 4, "items": {"$ref": "#/$defs/chef"}},
    "items": {"type": "array", "items": {"$ref": "#/$defs/item"}},
    "fires": {"type": "array", "items": {"type": "array", "prefixItems": [{"type": "integer"}, {"type": "integer"}, {"type": "number", "minimum": 0}], "items": false}},
    "stacks": {"type": "object", "additionalProperties": false, "patternProperties": {"^(?:sink|rack|return)@-?[0-9]+,-?[0-9]+$": {"anyOf": [{"type": "integer", "minimum": 0}, {"type": "array", "items": {"$ref": "#/$defs/sink_entry"}}]}}},
    "orders": {"type": "array", "items": {"$ref": "#/$defs/order"}},
    "recipes": {"type": "object", "additionalProperties": false, "patternProperties": {"^[a-z_]+$": {"$ref": "#/$defs/recipe"}}},
    "score": {"$ref": "#/$defs/score"},
    "signals": {
      "type": "array",
      "items": {"type": "object", "additionalProperties": false, "required": ["seat", "signal"], "properties": {"seat": {"type": "integer", "minimum": 0, "maximum": 3}, "signal": {"type": "integer", "minimum": 0, "maximum": 15}}}
    },
    "events": {"type": "array", "items": {"$ref": "#/$defs/event"}},
    "seat": {"type": "integer", "minimum": 0, "maximum": 3},
    "me": {"$ref": "#/$defs/chef"}
  },
  "$defs": {
    "coord2": {"type": "array", "prefixItems": [{"type": "number"}, {"type": "number"}], "items": false, "minItems": 2, "maxItems": 2},
    "tile2": {"type": "array", "prefixItems": [{"type": "integer", "minimum": -1, "maximum": 40}, {"type": "integer", "minimum": -1, "maximum": 40}], "items": false, "minItems": 2, "maxItems": 2},
    "level": {
      "type": "object",
      "additionalProperties": false,
      "required": ["id", "index", "count", "tick", "duration_ticks", "remaining_ticks", "width", "height", "rows", "pairs", "ret", "hatch", "recipes", "stars"],
      "properties": {
        "id": {"type": "string"},
        "index": {"type": "integer", "minimum": 0},
        "count": {"type": "integer", "minimum": 1},
        "tick": {"type": "integer", "minimum": 0},
        "duration_ticks": {"type": "integer", "minimum": 1},
        "remaining_ticks": {"type": "integer", "minimum": 0},
        "width": {"type": "integer", "minimum": 1},
        "height": {"type": "integer", "minimum": 1},
        "rows": {"type": "array", "items": {"type": "string"}},
        "pairs": {"type": "object", "additionalProperties": false, "patternProperties": {"^-?[0-9]+,-?[0-9]+$": {"type": "string", "pattern": "^-?[0-9]+,-?[0-9]+$"}}},
        "ret": {"$ref": "#/$defs/tile2"},
        "hatch": {
          "anyOf": [{"type": "null"}, {"type": "object", "additionalProperties": false, "required": ["state", "next_toggle_tick"], "properties": {"state": {"enum": ["open", "closed"]}, "next_toggle_tick": {"type": "integer", "minimum": 0}}}]
        },
        "recipes": {"type": "array", "items": {"type": "string"}},
        "stars": {"type": "array", "prefixItems": [{"type": "integer"}, {"type": "integer"}, {"type": "integer"}], "items": false, "minItems": 3, "maxItems": 3}
      }
    },
    "chef": {
      "type": "object",
      "additionalProperties": false,
      "required": ["seat", "x", "y", "facing", "held", "dash_cooldown", "dash_ticks", "act", "target"],
      "properties": {
        "seat": {"type": "integer", "minimum": 0, "maximum": 3},
        "x": {"type": "number"},
        "y": {"type": "number"},
        "facing": {"type": "number"},
        "held": {"anyOf": [{"type": "null"}, {"type": "string"}]},
        "dash_cooldown": {"type": "integer", "minimum": 0},
        "dash_ticks": {"type": "integer", "minimum": 0},
        "act": {"anyOf": [{"type": "null"}, {"enum": ["grab", "use", "throw"]}]},
        "target": {"anyOf": [{"type": "null"}, {"$ref": "#/$defs/coord2"}]}
      }
    },
    "loc": {
      "anyOf": [
        {"type": "object", "additionalProperties": false, "required": ["tile"], "properties": {"tile": {"$ref": "#/$defs/tile2"}}},
        {"type": "object", "additionalProperties": false, "required": ["stack", "tile"], "properties": {"stack": {"type": "string", "enum": ["rack", "return", "sink"]}, "tile": {"$ref": "#/$defs/tile2"}}},
        {"type": "object", "additionalProperties": false, "required": ["chef"], "properties": {"chef": {"type": "integer", "minimum": 0, "maximum": 3}}},
        {"type": "object", "additionalProperties": false, "required": ["floor"], "properties": {"floor": {"$ref": "#/$defs/coord2"}}},
        {
          "type": "object",
          "additionalProperties": false,
          "required": ["flight"],
          "properties": {
            "flight": {
              "type": "object",
              "additionalProperties": false,
              "required": ["x", "y", "vx", "vy", "from"],
              "properties": {"x": {"type": "number"}, "y": {"type": "number"}, "vx": {"type": "number"}, "vy": {"type": "number"}, "from": {"type": "integer", "minimum": 0, "maximum": 3}}
            }
          }
        },
        {"type": "object", "additionalProperties": false, "required": ["dining"], "properties": {"dining": {"const": true}}}
      ]
    },
    "item": {
      "type": "object",
      "additionalProperties": false,
      "required": ["id", "kind", "loc"],
      "properties": {
        "id": {"type": "string"},
        "kind": {"enum": ["ingredient", "plate", "pot", "pan", "extinguisher"]},
        "loc": {"$ref": "#/$defs/loc"},
        "name": {"type": "string"},
        "state": {"type": "string"},
        "chop": {"type": "integer", "minimum": 0},
        "clean": {"type": "boolean"},
        "wash": {"type": "integer", "minimum": 0},
        "contents": {"type": "array", "items": {"type": "string"}},
        "progress": {"type": "integer", "minimum": 0},
        "required": {"type": "integer", "minimum": 0},
        "done_age": {"type": "integer", "minimum": 0},
        "warning": {"type": "boolean"}
      }
    },
    "sink_entry": {"type": "object", "additionalProperties": false, "required": ["id", "wash"], "properties": {"id": {"type": "string"}, "wash": {"type": "integer", "minimum": 0}}},
    "order": {
      "type": "object",
      "additionalProperties": false,
      "required": ["id", "recipe", "remaining_ticks", "patience_ticks"],
      "properties": {"id": {"type": "integer", "minimum": 0}, "recipe": {"type": "string"}, "remaining_ticks": {"type": "integer"}, "patience_ticks": {"type": "integer", "minimum": 1}}
    },
    "recipe": {
      "type": "object",
      "additionalProperties": false,
      "required": ["name", "components", "base", "patience_ticks"],
      "properties": {"name": {"type": "string"}, "components": {"type": "array", "items": {"type": "string"}}, "base": {"type": "integer", "minimum": 0}, "patience_ticks": {"type": "integer", "minimum": 1}}
    },
    "score": {
      "type": "object",
      "additionalProperties": false,
      "required": ["level", "total", "streak", "tips", "levels"],
      "properties": {
        "level": {"type": "integer", "minimum": 0},
        "total": {"type": "integer", "minimum": 0},
        "streak": {"type": "integer", "minimum": 0},
        "tips": {"type": "integer", "minimum": 0},
        "levels": {"type": "array", "items": {"type": "integer", "minimum": 0}}
      }
    },
    "endpoint": {
      "type": "object",
      "additionalProperties": false,
      "minProperties": 1,
      "maxProperties": 1,
      "properties": {"tile": {"$ref": "#/$defs/tile2"}, "floor": {"$ref": "#/$defs/coord2"}, "sink": {"$ref": "#/$defs/tile2"}, "rack": {"$ref": "#/$defs/tile2"}, "return": {"$ref": "#/$defs/tile2"}, "crate": {"$ref": "#/$defs/tile2"}}
    },
    "event": {
      "type": "object",
      "additionalProperties": false,
      "required": ["tick", "level", "type"],
      "properties": {
        "tick": {"type": "integer", "minimum": 0},
        "level": {"type": "integer", "minimum": 0},
        "type": {"type": "string"},
        "id": {"type": ["string", "integer"]},
        "seat": {"type": "integer", "minimum": 0, "maximum": 3},
        "signal": {"type": ["integer", "null"], "minimum": 0, "maximum": 15},
        "order": {"type": "integer", "minimum": 0},
        "recipe": {"type": "string"},
        "patience_ticks": {"type": "integer"},
        "penalty": {"type": "integer"},
        "item": {"type": "string"},
        "plate": {"type": "string"},
        "into": {"type": "string"},
        "component": {"type": "string"},
        "points": {"type": "integer"},
        "tip": {"type": "integer"},
        "streak": {"type": "integer"},
        "score": {"type": "integer"},
        "stars": {"type": "integer"},
        "delivered": {"type": "integer"},
        "expired": {"type": "integer"},
        "tile": {"anyOf": [{"$ref": "#/$defs/tile2"}, {"type": "string"}]},
        "resource": {
          "type": "object",
          "additionalProperties": false,
          "required": ["kind", "id"],
          "properties": {"kind": {"enum": ["item", "tile", "floor"]}, "id": {}},
          "if": {"properties": {"kind": {"const": "item"}}},
          "then": {"properties": {"id": {"type": "string"}}},
          "else": {"properties": {"id": {"$ref": "#/$defs/tile2"}}}
        },
        "to": {"anyOf": [{"$ref": "#/$defs/endpoint"}, {"$ref": "#/$defs/coord2"}]},
        "from": {"anyOf": [{"$ref": "#/$defs/tile2"}, {"$ref": "#/$defs/endpoint"}, {"type": "string"}]},
        "target": {"$ref": "#/$defs/coord2"},
        "floor": {"$ref": "#/$defs/coord2"},
        "where": {"type": "string"},
        "waste": {"anyOf": [{"type": "string"}, {"type": "array", "items": {"type": "string"}}]},
        "tiles": {"type": "array", "items": {"$ref": "#/$defs/tile2"}},
        "aim": {"$ref": "#/$defs/coord2"},
        "open_orders": {"type": "integer"},
        "service_ratio": {"type": "number"},
        "act": {"type": "string"},
        "seats": {"type": "array", "items": {"type": "integer", "minimum": 0, "maximum": 3}},
        "done": {"type": "boolean"},
        "product": {"type": ["string", "null"]},
        "progress": {"type": "integer", "minimum": 0},
        "contents": {"type": "array", "items": {"type": "string"}},
        "state": {"enum": ["open", "closed"]}
      }
    }
  }
}
```
<!-- kitchen-observation-schema end -->

## 7. 动作格式

动作 JSON 字段均可选；缺失字段表示不请求该行为，`null` 不等同于缺失。`move` 为两个有限数、每轴 `[-1,1]`；`dash` 为布尔；`act` 只能 `grab`、`use`、`throw`，且必须和 `target` 成对。前两者 target 是整数 `[x,y]`、每轴 `-1..40`；throw target 是有限浮点 `[x,y]`、每轴 `-2..40`；`signal` 为整数 0..15。未知字段、数组长度、非有限数、越界值或未知动作使席位 fault；世界条件失败（距离、容量、错配盘）只写 `act_ok=false`。合法：`{"move":[0.6,0],"dash":false,"signal":3}`、`{"act":"grab","target":[12,5]}`。非法：`{"act":"cook","target":[5,3]}`、`{"move":[2,0]}`、`{"act":"grab"}`。

动作 schema：`/docs/schema/kitchen.action.schema.json`；测试同时验证合法动作和引擎拒绝的非法动作。

完整返回动作按 `json.dumps(action, ensure_ascii=True, separators=(",", ":"))` 的 ASCII 转义 JSON 计量；包含键名、引号、括号、逗号和反斜杠，**≤2,736 B 允许，2,737 B 起判本席离场**（`invalid_action`），其他席继续。JSON Schema 只检查结构，不证明字节预算合格。不要用 UTF-8 长度代替此门；原 `action_bytes=65536` 的 UTF-8 输出硬限仍独立生效。例：456 个 NUL 的内容会转成 2,736 B，但加字符串两端引号即 2,738 B，已超限；456 不是通用字符额度。该例说明计量方式，字符串本身也不是合法厨房动作。

### 内嵌动作 Schema

<!-- kitchen-action-schema begin -->
```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "/docs/schema/kitchen.action.schema.json",
  "title": "Cooperative kitchen action",
  "type": "object",
  "additionalProperties": false,
  "properties": {"move": {}, "dash": {}, "signal": {}, "act": {}, "target": {}},
  "anyOf": [
    {"additionalProperties": false, "properties": {"move": {"$ref": "#/$defs/move"}, "dash": {"type": "boolean"}, "signal": {"type": "integer", "minimum": 0, "maximum": 15}}},
    {
      "additionalProperties": false,
      "required": ["act", "target"],
      "properties": {"move": {"$ref": "#/$defs/move"}, "dash": {"type": "boolean"}, "signal": {"type": "integer", "minimum": 0, "maximum": 15}, "act": {"enum": ["grab", "use"]}, "target": {"$ref": "#/$defs/tile"}}
    },
    {
      "additionalProperties": false,
      "required": ["act", "target"],
      "properties": {"move": {"$ref": "#/$defs/move"}, "dash": {"type": "boolean"}, "signal": {"type": "integer", "minimum": 0, "maximum": 15}, "act": {"const": "throw"}, "target": {"$ref": "#/$defs/throw_target"}}
    }
  ],
  "$defs": {
    "move": {"type": "array", "prefixItems": [{"type": "number", "minimum": -1, "maximum": 1}, {"type": "number", "minimum": -1, "maximum": 1}], "items": false, "minItems": 2, "maxItems": 2},
    "tile": {"type": "array", "prefixItems": [{"type": "integer", "minimum": -1, "maximum": 40}, {"type": "integer", "minimum": -1, "maximum": 40}], "items": false, "minItems": 2, "maxItems": 2},
    "throw_target": {"type": "array", "prefixItems": [{"type": "number", "minimum": -2, "maximum": 40}, {"type": "number", "minimum": -2, "maximum": 40}], "items": false, "minItems": 2, "maxItems": 2}
  }
}
```
<!-- kitchen-action-schema end -->

## 8. 运行环境

Python 入口为 zip 根目录的 `agent.py`。可选 `init(context)` 每席执行一次，必需 `act(observation)` 返回原动作 JSON 对象。每席拥有独立、常驻的 Python 进程，模块变量只属于该席。切关会重建世界，因此 `level.id` 变化时应清理物品 id 和路径缓存。队友可能是完全不同的提交；只能通过公开观察协调，不认识的信号不能解释成任务锁。

公开初始化 context 只允许 `seed`、`weights_dir`、`contract_id`、`seat`、`role`。用 seed 构建席位私有的确定性随机流，不期待未来订单、其他席源码、对象存储 key 或宿主路径。开发原型只提供其中子集，厨房桥接层补齐已冻结的公开字段。

官方规则母版使用 Python 与 numpy，也可以替换为自己的方法。JSON 输出只能包含字典、列表、字符串、有限 Python 数值、布尔和 null；numpy 标量用 `float(value)` 或 `int(value)`，数组用 `.tolist()`。动作应直接返回，不能打印到承载有界 NDJSON IPC 的 stdout。不要修改观察。所有席位先得到冻结的公共世界，之后才同时应用动作。

首版权重只允许 NPZ。从 `weights_dir` 加载时使用 `numpy.load(path, allow_pickle=False)`，复制需要的数值数组后关闭归档。禁止 pickle、wheel、原生库及可执行模型格式。本文不承诺网络、任意宿主文件、子进程或安装命令的访问能力。

<a id="public-input-boundaries"></a>
### 公开输入与恢复

以当前 `recipes` 映射和关卡配方键作为支持的词汇；只为所列五种配方写常数的策略不会自动支持未来新增配方。显示名不是标识符。可选 `init(context)` 只需使用必要字段：其中 `seed` 用于私有随机流，不是可观察的对局种子或未来订单时间表。策略可以忽略它，只使用 `seat`。

观察不提供未来订单、订单生成器状态、队友源码/私有状态、队友当前意图与任务锁、通用动作成功标志、飞行剩余射程或火龄。响应式处理可直接使用当前火势 hp 和物品状态。根据事件重建火龄需要相关历史和阶段记账；截断的事件批次不保证保留这些历史。不能用虚构值补齐隐藏字段。

可见库存是共享信息，不是独占预留或可达承诺。核算手持、地面、飞行和工作台原料可减少重复取料，但不可达或无人接收的库存也可能抑制必要的补料。上一拍声明只弱提示工作可能继续，不代表成功或当前锁。每次调用重新读取手持 id、位置、内容和进度；根据显式竞争与公开状态让路重试，不假定队友理解自己的信号。

缓存路径、保守距离判断和局部避让只是近似，不等于复刻两半步求解器或其他三席动作。厨师分离、舱门变化、传送带移动和同格多个地面物品都可能改变最终交互。应根据下一拍观察重规划、排除不可达任务，并在换关时清理关卡缓存；这些做法不保证移动请求成功。仅按当前舱门状态寻路是响应式做法，不会提前安排未来通行。

### Python 与 CPU 预算

在隔离运行时测量初始化、每次决策、累计 worker CPU 和峰值 RSS；导入、numpy 初始化、JSON 与 IPC 也耗预算。单次上限不补充席位累计预算。当前厨房引擎每席上限为 43 CPU 秒，6300 次决策平均约 6.83 ms，尚须扣除初始化与 IPC。单次回调上限仍为 200 ms，初始化为 2 秒，均不是平均配额。Python 部署预算须以运行时资格和比赛元数据为准，候选建议不表示已启用登记。

每席的 Python 限额由服务器固定：初始化 2 秒 CPU，每次 `act` 200 ms CPU，整局累计 43 秒（含初始化），内存 128 MiB（含 Python 解释器与 numpy，无交换空间），单次 `act` 5 秒墙钟（初始化 20 秒）。CPU 按容器内全部进程的实测 CPU 时间累计。上传前请在本地自建环境中用自己对局日志里的观察逐条调用 `act`，用 `time.process_time()` 累计 CPU，用 `resource.getrusage(resource.RUSAGE_SELF).ru_maxrss`（Linux 单位为 KiB）查看峰值内存，并预留余量。

## 9. 时间与资源上限

厨房引擎与分数门保持不变：完整三关班次 6300 拍、四席、最多 25200 次调用；每席 43 CPU 秒，整局软/硬 CPU 为 1500/1501 秒，wall 上限为 1800 秒。完整进程还计入仿真与序列化；仿真时间、CPU 与墙钟彼此独立。

私有决策行最多 65536 字节，其中完整 ASCII 转义后的动作 JSON 最多 2736 字节。该游戏边界比原型 IPC 的 64 KiB 响应信封更紧，原型请求信封为 1 MiB。多余 JSON 字段、过长或非有限数值应被拒绝，不能裁剪成合法动作。

私有决策原始流上限为 1 GiB，公开 static/frames/events 分别为 16/256/128 MiB，完整 wire 信封为 2 GiB；JSON 深度最多 32。源码归档与 Python 进程内存由取得资格的运行时决定，不沿用历史 JavaScript 堆/源码上限。开发原型使用 512 MiB 地址空间上限及父端 CPU/RSS 采样，不能据此声称生产 cgroup 隔离已完成。

决策异常、超时或非法动作只令该席 fault，当前应用 `{}` 并停止后续调用。真实失败调用保留 fault 行，调用前失败不伪造调用。其他席继续；可信平台故障必须传播，不能转换为学生空动作。计分、弃权与队友保护见第 10 节。

<a id="action-validation-layers"></a>
紧凑返回可包含移动二元组、可选 dash 和至多一组动词/目标，也可为 `{}`；`signal` 仍按第 7 节可选。移动分量取整精度后限制在 `[-1,1]`，`grab`/`use` 使用整数目标，不返回观察或私有记忆。紧凑结构仅是静态体积论证：实际完整 ASCII 转义 JSON 必须同时通过 2736 字节门和 schema；任一通过都不证明另一项通过。

## 10. 计分与排名

每关星数为达到阈值的数量（0–3），换关仅累计关分，订单、连击和物品重置。默认三星分母为 `620+700+1080=2400`，本局完成率 `c = completion_ratio = round(total_score/2400,6)`，可以超过 1。原始终局保留 `team_score`、四席相同的 `scores`、`ranks=[0,0,0,0]`，无个人赢家；这与个人榜分是两个量。

正式 Python 对局若由引擎锁席（中途离场），锁席者按完成率 0 计算排位分，其他在场席这一局排位分只加不减。

榜分为排位分 `R`（2026-11-24 起）：赛前取四席排位分平均值 `T`，预估完成率 `ĉ = 1/(1+e^(−x))`，`x = ln(0.662/0.338) + 0.554 × (T−1000)/400`；本局每席 `ΔR = 240 × (c − ĉ)`，该 agent 前 10 个计分局按 2 倍计；平台补位账号的 `R` 不变。例如四席平均 1000 时 `ĉ=0.662`，`c=0.80` 则每人约 +33。新账号起点为 1000；此前已有计分局的账号起点按切换前的历史平均个人分换算：`1000 + 400 × 历史平均个人分 / 0.124`（个人分 = 当局完成率 − 另外三位队友赛前平均完成率），保持原榜单顺序。连续 3 局实际完成率比预估高 0.1 以上，下一局匹配到高一档的局，未达到即回到原档。团队完成率和原始团队分照常显示，厨房不使用 OpenSkill、不统计个人胜率。

正常完成且有平台 FORFEIT 回执时，按 FORFEIT 厨房规则处理：离场者计分场次加 1，原始分累计和归一化分累计均加 0，排位分按完成率 0 计算；留场队友仅在 `c > 本人赛前平均完成率` 时计入，且这一局排位分只加不减；等于或低于均保护，该局不改变其计分场次或排位分。保护比较用原始完成率；保护局仍有真实团队结果。四席全部离场则整局作废，不更新评分、不生成正常结果，不重跑或补赛。平台原因作废也不计分。厨房不另造个人胜率。

自动匹配需要四个不同 owner 的有效报名；不能手选队友，也不能用集中策略冒充四席。第 1 个计分局起即上榜，同分排序见第 1 节。

### 历史个人分字段 / Historical personal score fields

历史 JavaScript 厨房计分局在公开结果中带 `result.personal_scores`（每席本局个人分 B = 本局完成率 − 另外三位队友赛前平均完成率，字段见 [公开结果 schema](/docs/schema/kitchen.result.schema.json)），这些局的结算卡按它显示。Python 赛季的对局不生成该字段，结算卡也不显示个人分；排位分只按上面的 `ΔR` 变化。

### 独立队友（Independent teammates）

其他席位，包括所有队友，均由其他参赛者各自编写的独立策略控制。本次提交只控制分配给自己的厨师。不能假设其他席位运行相同代码、共享变量、服从角色分配或理解私有信号编码。引擎只保证每席可发送一个 `0..15` 整数并在下一次观察送达，不为数值指定协作含义。协作只能依据公开状态及明确约定的协议，须处理未知信号，不得依赖相同代码协作。

## 11. 示例策略

简单沙拉策略：寻路、取菜、切菜、装盘和出餐；不处理复杂烹饪、火灾或队友分工。

入口签名为 `def act(observation):`，返回本文动作对象。

下载唯一的[最小示例 ZIP](/docs/schema/kitchen.example.zip)（[agent.py](/docs/schema/kitchen.example.agent.py)）。ZIP 可原样上传，无需安装额外工具。

在赛事页面创建或选择自己的 Agent，上传 ZIP，等待准入通过，然后选择接受的版本并激活参赛。赛车 ZIP 根目录为 agent.py 和 design.json；其他三赛仅为 agent.py。也可按课程说明把下载源码完整复制到同名编辑器文件。

### 示例实测成绩

隔离测试环境，所有席位使用同一示例；名次从 1 开始，平局同名次。分数为 runner 原始对局分，成绩不是强度承诺。

| 种子 | 名次（0 号席位） | 分数（0 号席位） | 拒绝数 | 故障数 |
| --- | --- | --- | --- | --- |
| 1677570423 | 1 | 0 | 0 | 0 |
| 2134268165 | 1 | 25 | 0 | 0 |
| 1604561782 | 1 | 78 | 0 | 0 |

## 12. 提交流程

准备一个 zip，根目录为 `agent.py`，可选数值 `.npz` 权重放在 `weights/`。在赛事的 Python 编辑器报名、上传并等待准入，通过后选择版本用于后续对局。打包、实际端点和限额见 [Python 提交指南](#/docs/python-submissions)；赛事页面决定当前可用性。

```python
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED

with ZipFile("kitchen.zip", "w", ZIP_DEFLATED) as bundle:
    bundle.write("agent.py", "agent.py")
    for path in sorted(Path("weights").glob("*.npz")):
        bundle.write(path, "weights/" + path.name)
```

检查 `act` 返回原合法动作 JSON，数值有限、不打印、不引入原生依赖；申请准入前完成 schema/ASCII 边界及配对健康完整班次验证。不能把 Python 字符串发给历史 JavaScript 的 `source` 字段。上传后核对准入状态与不可变 bundle 身份；不确定的重试沿用原幂等键和 ZIP。

Python 接口公布后，先在浏览器报名，同内容重试保留同一幂等 key，检查版本准入，等待自动匹配，读取结果与回放。413/415/422 先修正负载；401/403 检查身份权限，404 检查可用性，409 核对状态冲突，429 遵守 Retry-After，可重试的 503 使用有界退避。账号 key 不能写入包内。

`GET /api/v1/games/kitchen` 提供比赛身份、席位数、teams、roles、默认配置、规则、示例、基线与公布的上限；上传前核对其运行时。正式班次固定三关，测试关卡子集不是正式选项。只能导出本人冻结席位：training JSONL 包含 metadata、真实 decision 的观察/raw/applied 动作/fault、outcome 与完成信息；完整轨迹缺失返回 409，公开回放不公开私有决策。

<a id="packaging-and-evidence-limits"></a>
### 打包与证据边界

厨房要求 `act(observation)`，没有独立 design getter，也不要求 `design.json`。可选 `init(context)`、数值权重与方法声明不改变动作合同。共用提交指南说明源码/ZIP/权重/消息准入上限，链接的 API 指南说明上传与准入接口；这些与游戏动作 schema 是不同层次。未提供的附件应记为缺失材料，不能声称已经读取或验证。



## 13. 策略改进

平台不提供模拟器或 SDK，仅运行正式对局或评测。你可以根据规则文档、自己对局的 `training.jsonl` 和回放，在本地自建近似环境，把地图或赛道作为环境进行训练与优化。结合适用的[公开赛道数据](/docs/schema/maps/racing.html)、[公开 FPS 地图数据](/docs/schema/maps/fps.html)以及[赛车工具包](/docs/schema/kits/agx-racing-kit.zip)、[FPS 工具包](/docs/schema/kits/agx-fps-kit.zip)；这些数据与分析工具不等于完整模拟器。其他项目可从规则和自己对局的公开静态地图、事件与合法观察逐步建模。

先复刻观察、动作合法性、状态转移、计时和计分，再用固定种子与相同动作比较逐步观察、事件和最终结果，定位近似模型的偏差。赛车可先优化某个弯道、制动或进站；FPS 可先做导航、视野和交战；RTS 可先做采集、建造与战斗；厨房可先做寻路、工序和分工，再逐步组合完整策略。

在自建环境中反复做自博弈、离线参数搜索与策略优化，也可以用本人合法决策数据蒸馏策略或训练强化学习（RL）模型，优化充分后再打包提交。训练与推理只使用决策当时合法可见的信息；全知回放可用于核对环境，不能作为策略输入，也不能据此逆造隐藏观察。保留种子、地图和版本，用未参与优化的对局检查泛化；本地成绩受近似误差影响，最终以平台正式评测为准。

## 14. 常见问题

1. **为什么空的 jobs 列表不是失败？** 自动匹配要等到有四个符合条件的参赛者才会开局，人数不足时会等待。
2. **为什么四个厨师不能共享一个策略对象？** 每席 Python 进程和状态隔离，队友只能从公开观察协调。
3. **两个席位同时抓同一格会怎样？** 争用同一台面且动作相同，或争用同一地面物品时，合格请求互相取消。不同地面物品可在同一拍分别拿取。
4. **为什么放锅后进度不动？** 只有 cooking 锅/平底锅位于未着火灶台才推进；移走或着火会暂停。
5. **订单为什么比间隔更早出现？** 少于两张订单时 next_order 会提前到当前 tick 后不超过 30。
6. **为什么公开 JSON 的 flight 没有 range？** range 是引擎内部飞行状态，公开观察只给 x/y/vx/vy/from。
7. **非法动作和世界失败有什么区别？** 结构非法会 fault 并停止该席；距离或容量失败只设置内部 act_ok=false，应比较下一拍状态。
8. **榜分为什么与团队完成率不同？** 榜分是排位分，按本局完成率与赛前预估之差增减，预估由四席排位分决定；原始团队分仍可查看，见第 10 节。
9. **为什么传送带物品顺序看起来跳格？** 每 10 tick 循环处理连续空格，跳过火格和已移动物品。
10. **灭火器喷洒是否会和抓取竞争？** 喷洒是可交换操作，不参与同格 grab/use 竞争；抓取着火台面上的灭火器仍有独立合法条件。
11. **同一种菜为什么分数不同？** tip 取决于剩余耐心与 streak；出餐匹配剩余时间最短的同配方订单。
12. **资源上限以哪里为准？** 以比赛页面显示的上限和本文第 9 节为准。
13. **超时、非法动作或动作过大怎么办？** 本席本班次离场且该局计零；留场队友按第 10 节完成率保护，全席离场作废。动作同时满足 schema 和 2,736 B ASCII JSON 门；首次原因与训练记录见第 9 节。

提交前确认：`act(o)` 返回有限数值的对象；`act` 与 `target` 成对；动作通过 schema 与 ASCII 字节门；处理换关和未知队友信号；源码、初始化及累计 CPU 在预算内；先报名再上传，只导出本人冻结席位。

## 对局日志与回放

平台不提供模拟器或 SDK，仅运行正式对局或评测。你可以根据规则文档、自己对局的 `training.jsonl` 和回放，在本地自建近似环境，把地图或赛道作为环境进行训练与优化。结合适用的[公开赛道数据](/docs/schema/maps/racing.html)、[公开 FPS 地图数据](/docs/schema/maps/fps.html)以及[赛车工具包](/docs/schema/kits/agx-racing-kit.zip)、[FPS 工具包](/docs/schema/kits/agx-fps-kit.zip)；这些数据与分析工具不等于完整模拟器。其他项目可从规则和自己对局的公开静态地图、事件与合法观察逐步建模。

先复刻观察、动作合法性、状态转移、计时和计分，再用固定种子与相同动作比较逐步观察、事件和最终结果，定位近似模型的偏差。赛车可先优化某个弯道、制动或进站；FPS 可先做导航、视野和交战；RTS 可先做采集、建造与战斗；厨房可先做寻路、工序和分工，再逐步组合完整策略。

在自建环境中反复做自博弈、离线参数搜索与策略优化，也可以用本人合法决策数据蒸馏策略或训练强化学习（RL）模型，优化充分后再打包提交。训练与推理只使用决策当时合法可见的信息；全知回放可用于核对环境，不能作为策略输入，也不能据此逆造隐藏观察。保留种子、地图和版本，用未参与优化的对局检查泛化；本地成绩受近似误差影响，最终以平台正式评测为准。

从[我的比赛](#/my-competitions)进入赛事历史，或打开该局 #/matches/<job_id>。公开下载提供 frames（24 Hz 画面）、events（事件）和 static（地图/赛道、阵容与元数据）；播放器使用 descriptor/index 和分块流。公开录像是观赛信息，不是策略当时可见的输入。登录后，本人对局另有「下载我的日志」：training.jsonl 仅包含当前账号实际拥有的冻结席位，公开观赛权限不能获得他人日志。

`GET /api/v1/python-submissions/competitions/{competition_id}/history` 查询赛果、故障与 replay_available；公开流使用 `/api/v1/python-submissions/recordings/{job_id}/{frames|events|static}`。本人席位用 `/api/v1/python-submissions/jobs/{job_id}/training-seats` 查询，日志用同前缀 `/jobs/{job_id}/training.jsonl` 下载；可带 `seat=<本人席号>`。沿用登录会话或账户 API key，支持 gzip；游客或他人席位 404、轨迹缺失/损坏 409、30 天下载窗口到期 410。归档状态与在线下载窗口不同。

按 JSONL 逐行读取：首行 metadata 绑定赛局、种子和本人席位，decision 行给出当时合法 observation、action、席位与决策顺序，末行 outcome 给出结果。先把事件和录像定位到出错时刻，再比较对应决策的观测与动作；赛车检查所选赛道、design_rejected、进站、轮胎与停滞，FPS 检查回合、视野、移动、购买、携包与死亡事件。跨局比较时保留种子、赛道/地图和冻结版本，不把全知录像或未来事件作为策略输入。通用接口见[公共 API](#/docs/common)。
