# Rail Explorer CLI 试用版

推荐按 [README](../README.md#使用命令行) 安装预发布 wheel，可自动获取中国和日本数据库。使用 Python 3.10+，建议 Python 3.12，无需 Docker、Node.js 或独立数据库服务。

如需开发或使用自有数据，在当前分支根目录安装源码到独立环境。

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
rail --help
```

也可以安装本地构建的 wheel 文件。此版需要 SQLite 的 R-Tree 扩展（标准 CPython 发行版通常已启用）。

## 先跑一个小样本

以下流程从 Geofabrik 获取列支敦士登的公开地图，通常比直接处理整个中国或日本快。站点名来自 2026-12-30 快照，最新数据可能变化。

```bash
export RAIL_DATA_DIR="$PWD/data/liechtenstein"
rail index https://download.geofabrik.de/europe/liechtenstein-latest.osm.pbf
rail info
rail station Schaan
rail line Feldkirch
rail route --from Schaan-Vaduz --via 'Forst Hilti Bahnhaltestelle' --to Nendeln --mode rail -o trip.kml
unset RAIL_DATA_DIR
```

## 在线 PNG 预览（0.2.0a11 起）

已有 KML 时无需铁路数据库，也无需重新寻路。输出路径必须是新文件。

```sh
rail preview journey.kml -o map.png
rail route --region china --from 北京南 --to 上海虹桥 --line 京沪高铁 -o trip.kml --preview trip.png
rail build journey.json --preview journey.png --size 1600x1200
```

- `route` 和 `build` 可单独使用 `--preview`，也可以与 KML、GPX、GeoJSON 输出一起使用。成功时 JSON 的 preview 返回 output、width、height、zoom、distance_m、segments。独立命令直接返回这些字段。segments 统计 LineString 数量。若底图获取失败，已导出的轨迹仍保留，响应中的 output 给出路径。
- 自动选择横版、竖版或方图，标注起终点、里程和比例尺。可指定宽高，每边 600 到 3200 像素，长边最多为短边的 2.5 倍。中文或日文显示需要系统字体，如 Noto Sans CJK，或用 RAIL_PREVIEW_FONT 指定字体文件。无可用中文字体时使用英文标记。
- 独立命令读取 UTF-8 KML（最多 32 MiB）中的 Placemark 和 LineString，保留各段线色，不连接换乘缺口。里程由各折线累加。支持内嵌 LineStyle 和本文件内的 Style 引用，不跟随外部链接。KML 未记录线路名时，仅显示行程名或起终点。
- 预览需要联网。启用 `--offline` 或 `RAIL_OFFLINE=1` 时，含 PNG 请求的命令在寻路和写文件前返回 `preview_offline`，即使已有瓦片缓存。离线时去掉 `--preview` 仍可使用本地库导出轨迹。
- 仅在请求 PNG 时按可见范围读取 [OpenStreetMap 标准瓦片](https://operations.osmfoundation.org/policies/tiles/)，不上传 KML。瓦片编号会暴露大致区域与缩放级别。正常联网模式按 HTTP 缓存策略复用瓦片。限按需单图使用，请勿批量抓取或预下载底图。保留图中 © OpenStreetMap contributors 署名。

## 预建库与自动更新（0.2.0a10 起）

[GitHub 预发布](https://github.com/Sowevo/rail-explorer/releases) 中的 wheel 默认读取 `data-preview` 清单。源码安装默认读取正式 `data` 清单。正式清单发布前，源码用户可使用本地数据库，或在运行下列示例前设置 `RAIL_MANIFEST_URL=https://github.com/Sowevo/rail-explorer/releases/download/data-preview/manifest.json`。无需 GitHub 令牌。

```sh
rail data list                  # 发布地区、版本、压缩和解压字节数
rail station 北京南 --region china  # 首次自动安装
rail route --region china --from 北京南 --to 天津 --offline
rail data list --offline        # 已安装和缓存的清单
rail data install japan         # 主动预下载
rail data check                 # 刷新清单，不安装
rail data update china          # 立即更新，也解除回退锁定
rail data update --all          # 只更新已托管的地区
rail data rollback japan        # 交换当前版和上一版，暂停自动更新
rail data clean                 # 删除多余版本和断点文件，保留当前版和上一版
rail data remove japan          # 删除该地区的托管数据库及回退版本
```

- station、line、route、nearby、build、batch 指定地区后可自动安装和更新。info 和 validate 仅查本地。预发布 wheel 的默认目录为 `~/.cache/rail-explorer-preview/<region>`，源码安装为 `~/.cache/rail-explorer/<region>`，managed.json 同时记录当前和上一版本，managed 目录的文件以压缩包 SHA-256 命名。网页可将 RAIL_DATA_DIR 指向地区目录，更新后重启。
- 默认数据日期满 7 天才检查更新，成功检查结果缓存 24 小时。设置 `RAIL_AUTO_UPDATE=1d` 可每天检查，never 禁止自动更新但仍允许首次安装。完全断网使用 `--offline` 或 `RAIL_OFFLINE=1`。自动更新失败在 stderr 提示并继续使用旧库，显式更新失败返回非零。标准输出为 JSON 或 JSONL。
- 检查空间、断点续传（服务端不支持时重下）、验证 SHA-256、解压、核对地区/日期/格式、校验 SQLite 和空间索引后才切换。下载和解压期间需同时容纳压缩包、解压后的文件和旧库。每个地区独立加锁。下载的是 OSM 派生数据库，署名 © OpenStreetMap contributors，ODbL 1.0，Geofabrik 提供原始提取文件。
- 显式 --db、--data-dir、RAIL_DATA_DIR 和自建库不触发自动管理。`rail data` 仅管理默认缓存。自建库与托管库使用不同目录。测试或镜像可用 RAIL_MANIFEST_URL 指定可信 HTTPS 清单，HTTP 仅限回环地址。SHA-256 依赖清单来源可信。

## 自行建库和本地文件

- 网页和 CLI 读取同一份 SQLite v2 数据库。旧版多文件索引不再加载，使用原始 PBF 在新目录重新生成即可。数据库只需复制一个文件，文件名可改为地区名。
- 已有数据库时先用 `rail validate --db ./hamburg.rail.db` 检查版本、SQLite 完整性、记录数和空间索引。查询可用 `rail station Rathaus --db ./hamburg.rail.db`。建议只使用可信数据源。
- `rail info --data-dir ./data` 的 database 字段给出数据库文件路径。目录可直接包含 rail.db，或通过 current 链接定位。网页设置 `RAIL_DATA_DIR` 为同一目录或单个数据库文件，安装网页依赖后执行 `python app/app.py`。只读目录请另设可写的 `RAIL_LOG_DIR`。
- 本地文件用 `rail index example.osm.pbf --data-dir ./data/example`。下载和生成复用项目的建索引入口，需要 POSIX 文件锁，建议 Linux、macOS 或 WSL。
- 中日全量数据用 `rail index --region china --data-dir ./my-china` 或 `rail index --region japan --data-dir ./my-japan`。首次会下载原始 PBF 并生成索引，需要数 GB 下载和额外的临时空间、内存。新索引验证通过后切换 current 并清理上一代。查询与导出可离线使用。更新前请结束同目录的查询。
- 目录优先级依次为 `--data-dir`、`RAIL_DATA_DIR`、对应版本的默认地区目录。缺省地区为 custom。显式目录是最终目录，地区参数会校验索引元数据。查询也可用 --db 直接指定文件，与 --data-dir 互斥。

## 从行程 JSON 生成 KML

保存下面的内容为 journey.json，或通过 `rail build -` 从标准输入读取。

```json
{
  "title": "铁路行程",
  "region": "japan",
  "legs": [
    {"from": "東京", "via": ["名古屋"], "to": "新大阪", "mode": "rail"},
    {"from": "新大阪", "to": "なんば", "mode": "subway"}
  ]
}
```

```bash
rail station 東京 --region japan
rail line 東海道 --region japan
rail build journey.json
rail build journey.json --details -o journey.kml
```

示例只表达乘车意图。站名、线路及其关联取决于本地数据。搜索允许子串，用车站规划时要求完整名称、完整别名或站点 ID（如 n413828077）。同名站点按 stop_area 分组，无法唯一确定时返回候选。线路约束可选 line 或 relation_id（关系数字 ID），两者互斥。换乘必须拆段。单段命令的 --via 可重复。最多 100 段，每段最多 50 个途经点。

除 batch 外，参数解析成功后 stdout 默认输出一个 JSON 对象，也接受 --json。--help 和参数格式错误使用 argparse 的文本提示。退出码 0 表示成功，1 表示业务或文件错误，2 表示命令行语法错误。业务错误包含 code 和 error，部分提供 candidates 和从 1 开始的 leg。成功结果中 distance_m 单位为米，point 为 [纬度, 经度]，offset_m 为站点到轨道的距离。--details 增加有序轨道和 span（从 0 开始的轨道节点位置，小数为插值）。省略 -o 仅预览。输出文件不会覆盖。

## 多语言名称（0.2.0a9 起）

用 `rail info --db rail.db` 检查 `name_index`。值为 1 时可搜索车站、站区和线路的 OSM 原名、多语言名称及别名，包括 name:en、name:ja、official_name、short_name、alt_name、loc_name、int_name、old_name 等。旧版 SQLite v2 库仍可查询原名，需换用新库或从 PBF 重建才能启用多语言索引。网页搜索框可切换在线地点、本地车站和本地线路，本地搜索按浏览器语言显示。

```sh
rail station "Guangzhou South" --db rail.db --lang en
rail line "京滬高速鉄道" --db rail.db --lang en
rail route --from Beijingnan --to 上海虹橋 --mode rail --line "京滬高速鉄道" --db rail.db --lang en
```

- `--lang` 只控制显示，搜索所有收录语言。优先用对应的 name 标签，缺少时依次回退到更通用的语言和原名。保留原始 name，显示名见 display_name。没有机器翻译或简繁转换，例中的上海虹橋来自 name:zh-Hant。
- 名称命中时，matched_name、matched_tag 和 match_type 表示匹配文字、OSM 标签和方式。exact 忽略大小写，normalized 还处理全半角、连续空白、常见横线、拉丁重音和平片假名。substring 仅供搜索。旧名可能已经停用，请核对坐标与方向。
- 寻路接受完整名称和别名，线路约束也可匹配轨道别名。优先核对 ID，特别是多个站台共用站区名称时。显式 `name:`、`ref:` 仍按原始字段匹配。

## 附近轨道与线路偏好

```bash
rail nearby --region china --point 22.9914143,113.2640375 --radius 200 --mode rail --avoid-service
rail route --region china --from 广州南 --to n5369745039 --mode rail --prefer-line 广深港高速线 --summary
```

`--point` 接受坐标、站点名或 ID。半径单位为米，默认 200，范围 1 到 5000。`--limit` 默认 20，最多 100。返回半径内匹配轨道的总数、按距离排列的投影、OSM 轨道 ID 和标签。查询默认列出侧线等设施，寻路会额外过滤部分用途。可用 `--avoid-service` 隐藏有 service 的轨道。距离近不保证连通。

### 三个选项共用的线路写法

从 0.2.0a8 起，`--line`、`--prefer-line`、`--avoid-line` 共用以下写法，适用于 route、build 和 batch。JSON 对应字段为 `line`、`prefer_line` 和 `avoid_line`。所有选择值均为字符串，纯数字请保留引号与前导零。

| 输入示例 | 解释 |
|---|---|
| `京津城际线` | 匹配完整名称、别名或原始 ref，先查 Relation，再查 Way |
| `3010` | 纯数字按 ref 查找，不作为 OSM 对象 ID |
| `r6148942` | 小写 r 加 Relation ID，展开本地轨道成员及子关系 |
| `w845559692` | 小写 w 加 Way ID，只代表这一条轨道片段 |
| `ref:r123`、`name:3010` | 明确按原始 ref 或 name 匹配，避免被当作 ID 或数字编号 |

`--line` 限定整个乘车段只能走匹配到的轨道。单个 Way 往往很短，只有所有输入点都能投影到这条轨道且方向可达时才适合直接指定。保留 `--relation-id 9405634`，等价于 `--line r9405634`。ID 查不到时不会回退到名称匹配。多个关系同名或同编号时，按 ambiguous_line 返回的 candidates 核对方向，在原选项中改用 `r<id>`。

```bash
rail route --region china --mode rail --from 广州南 --to n5369745039 --line r9405634
rail route --region china --mode rail --from 北京南 --to 天津 --avoid-line 3010
rail route --region china --mode subway --from n468916502 --to w264721081 --line w376634457
```

同一偏好或排除数组可以混用不同写法。下面的行程在广深港高速线范围内偏好指定轨道，排除另一条轨道。

```json
{"legs":[{"from":"广州南","to":"n5369745039","mode":"rail","line":"3021","prefer_line":["w845559692","w414569493"],"avoid_line":"w845559679"}]}
```

| route 参数 | 单段 JSON 字段 | 作用 |
|---|---|---|
| `--prefer-line` | `prefer_line` | 偏好集合以外的轨道按 1.25 倍里程计搜索成本 |
| `--avoid-line` | `avoid_line` | 禁用匹配轨道，包括和其他线路共用的部分 |
| `--prefer-highspeed` | `prefer_highspeed` | 没有明确 highspeed=yes 的轨道加收 20% 搜索成本 |
| `--avoid-service` | `avoid_service` | 排除全部带 service 值的轨道 |

前两项可重复，JSON 传字符串或最多 20 个字符串组成的数组，匹配规则同 `--line`。后两项是布尔值。惩罚按原始里程相加，最多增加 45%，只作用于搜索，输出里程和绕行上限按真实轨道计算。偏好不能覆盖单向、途经点、类型、排除或指定线路约束。OSM 标签缺失可能影响选择。

## 结果核查

`route`、`build` 和 `batch` 预览默认保留站点投影。每个 leg 的 `lines` 按首次经过顺序汇总轨道 name、里程及占比，缺名用 ref，再缺则为 null。相同名称合计，不代表已核实的运行线路。未指定偏好时，原有寻路成本不变。

- `--summary` 省略各站投影，适合初筛。
- `--details` 加上轨道 path 及逐段 line_sequence，相邻同名轨道合并，折返后再次出现的线路仍保留顺序。与 summary 互斥。
- `--diagnostics` 可与以上任一选项组合。每段列出候选、准备与搜索耗时、展开状态和轨道数。外层 elapsed_ms 从处理行程到完成导出计时，不含启动与打开数据库。process_peak_mib 是进程历史最高 RSS，批量时包含之前的行程，不支持的平台返回 null。

`checks` 独立检查每个乘车段，提示不阻断导出。direct_m 是按输入顺序逐对直线距离之和，包含途经点。detour_ratio 是轨道里程除以该距离，分母为零时为 null。以下阈值用于定位疑点，真实环线和折返也可能触发。

| alerts | 判断方式 |
|---|---|
| detour | 绕行比超过 1.6 且多出超过 1 公里 |
| repeated_track | 同一 OSM way 的重叠区间重复行驶累计至少 100 米 |
| backtrack | 同一 way 正反方向配对的重合距离至少 100 米，计入重复行驶 |
| large_offset | 车站偏移超过 100 米或坐标偏移超过 50 米，large_offsets 给出从 1 开始的点序号 |
| frequent_line_changes | 至少切换 5 次线路名称，平均每次不足 10 公里，忽略未命名段 |
| highspeed_change | 明确标注 highspeed=yes 和 no 的轨道之间有切换，跳过未知值 |

## 批量预览与导出

`rail batch --region china --input requests.jsonl --summary` 共用一次只读数据库连接。省略 input 或传入 - 时读取标准输入。每个非空行是单段对象或完整行程，例如

```jsonl
{"from":"广州南","via":["虎门"],"to":"n5369745039","mode":"rail","prefer_line":["广深港高速线"]}
{"legs":[{"from":"北京南","to":"天津","mode":"rail","prefer_highspeed":true}]}
```

每行输出一个 JSON，row 是从 1 开始的原始行号。单行输入或寻路错误不阻断后续行，有失败时最终退出码为 1。整批使用同一地区，不能在行内指定写入路径。选择需要的行程后用 route 或 build 单独导出。

```bash
rail build journey.json -o journey.gpx
rail build journey.json -o journey.geojson
```

扩展名选择 KML、GPX 1.1 或 GeoJSON。每段换乘或不连续几何单独写入 trkseg 或 LineString，不补连接线，不生成虚构时间。GeoJSON 坐标是经度在前，CLI 输入是纬度在前。三种格式均拒绝覆盖已有文件。

## 与网页共用的部分和限制

CLI 复用建索引、附近轨道范围筛选、关系展开、轨道投影、截取与球面距离。通过 Python 包 quickjs-ng 执行网页的 journey_export.js 来合并轨迹和导出 KML。没有浏览器 Canvas 时支持十六进制颜色，其他颜色可能使用备用色。网页仍使用原来的交互式编辑与跨线连接。

### 坐标与车站混用

自 0.2.0a6 起，起点、终点和任意途经点都接受站名、OSM 站点 ID 和 WGS84 坐标。命令行使用十进制度 `纬度,经度`，纬度为 -90 到 90，经度为 -180 到 180。负纬度可写成 `--from=-33.8,151.2`。不要直接传入 GCJ-02 或 BD-09 坐标。

以下示例从广深港高速线的区间内出发，途经虎门站和一个坐标，在另一段轨道中途结束。

```bash
rail route --region china --mode rail --from 22.8944252,113.3140847 \
  --via 虎门 --via 22.8096081,113.9197907 --to 22.7053673,113.9498735 --details
```

等价的 `rail build` 输入中，每个坐标都是一个数字对。只有一个坐标途经点时也需要嵌套数组，例如 `"via": [[22.8096081,113.9197907]]`。

```json
{
  "legs": [{
    "mode": "rail",
    "from": [22.8944252, 113.3140847],
    "via": ["虎门", [22.8096081, 113.9197907]],
    "to": [22.7053673, 113.9498735]
  }]
}
```

输出的 `legs[].stations` 保留原顺序。坐标记录有 `kind=coordinate`、`id=null`、原始 `point` 和实际落轨的 `snapped_point`。两组坐标均为纬度在前。`offset_m` 表示吸附距离。里程和 KML 从实际落轨处起算，不绘制原始位置到轨道的连线。坐标不会被替换为附近车站。

数值非法或越界返回 `invalid_coordinate`。搜索范围内没有符合约束的轨道时返回 `no_track`，附 `point` 和 `radius_m`。请检查坐标顺序、坐标系、地区和线路约束。同一处落轨的相邻点可能返回 `same_point`。

### 多源多目标 A* 与途经站

单段行程可以按顺序重复传入 `--via`，等价于 JSON 的 `via` 数组，最多 50 个途经点。换乘使用独立的 legs。以下仅演示地理约束，未核实具体车次。

```bash
rail route --region china --mode rail --from 北京南 --via 济南西 --via 南京南 --to 上海虹桥 --details
```

1. 车站在 500 米内、坐标在 100 米内寻找符合类型和线路约束的轨道，排除 yard、siding、spur、crossover。未指定 mode 时按首站最近轨道锁定类型。停靠点及精确落轨的站点固定。其余站先取最多 4 个投影，偏移不超过最近值加 25 米。若轨道与相邻站初选轨道同名，可放宽到最近值加 100 米，每站合计最多 8 个。
2. 每对相邻站运行多源多目标 A*，按动态规划为每个可达的途经站投影保留最低累计成本和前序路径，到终点后统一回溯。在同一投影处确认到站并继续，禁止站内跳轨。按共享 OSM 节点连接并遵循明确的 oneway。候选路径的成本为按偏好加权的轨道米数加上各站偏移米数之和的 10 倍。偏移只计入选轨成本，每站一次，里程和 KML 仅包含轨道。stations 中的 way_id 和 offset_m 表示实际选用的投影，改选时另有 nearest_way_id 和 warnings。
3. 未指定线路时，相邻两站间的轨道长度上限取直线距离的 3 倍与直线距离加 20 公里中的较大值。搜索受限时可能返回 detour_limit，segment 从 1 开始。确需绕行时可补充有依据的途经站或指定线路。指定线路后仅在该线路内选轨，不设绕行上限。每个 leg 的所有相邻站搜索合计最多展开 50 万个状态。

站台或并行线路可能投影到错误股道，路线关系只约束允许的轨道集合。结果是候选范围内按综合成本推算的路径，不检查时刻表、真实交路和列车调度，不能用作实际乘车或行车依据。没有找到路径也不代表现实中不通。

JSON 预览跳过轨道配色。导出 KML 或生成 PNG 时读取展示属性，查询颜色只加载线路标签，并按数据库实例缓存标签和父关系。

## Agent Skill 与验证

将 [skills/rail-explorer](../skills/rail-explorer/SKILL.md) 整个目录放到客户端的技能目录，例如个人 Codex 的 ~/.agents/skills/rail-explorer/，并确保 rail 在客户端 PATH 中可用。

安装 CLI 和网页依赖后运行测试。Node 仅用于网页回归和导出一致性对比。

```bash
python -m pip install . -r requirements.txt
python -m unittest discover -s tests -p 'test_*.py'
node --test tests/*.cjs
```

数据来自 [OpenStreetMap contributors](https://www.openstreetmap.org/copyright)，下载示例使用 [Geofabrik](https://download.geofabrik.de/) 提供的 OSM 提取文件。
