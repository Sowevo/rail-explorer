# Rail Explorer CLI 试用版

无需启动网页、Docker、数据库或 Node.js。使用 Python 3.10+，建议 Python 3.12。在当前分支根目录安装到独立环境。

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

## 数据管理

- 网页和 CLI 读取同一份 SQLite v2 数据库。旧版多文件索引不再加载，使用原始 PBF 在新目录重新生成即可。数据库只需复制一个文件，文件名可改为地区名。
- 已有数据库时先用 `rail validate --db ./hamburg.rail.db` 检查版本、SQLite 完整性、记录数和空间索引。查询可用 `rail station Rathaus --db ./hamburg.rail.db`。建议只使用可信数据源。
- `rail info --data-dir ./data` 的 database 字段给出数据库文件路径。目录可直接包含 rail.db，或通过 current 链接定位。网页设置 `RAIL_DATA_DIR` 为同一目录或单个数据库文件，安装网页依赖后执行 `python app/app.py`。只读目录请另设可写的 `RAIL_LOG_DIR`。
- 本地文件用 `rail index example.osm.pbf --data-dir ./data/example`。下载和生成复用项目的建索引入口，需要 POSIX 文件锁，建议 Linux、macOS 或 WSL。
- 中日全量数据用 `rail index --region china` 或 `rail index --region japan`。首次会下载原始 PBF 并生成索引，需要数 GB 下载和额外的临时空间、内存。新索引验证通过后切换 current 并清理上一代。查询与导出可离线使用。更新前请结束同目录的查询。
- 目录优先级依次为 `--data-dir`、`RAIL_DATA_DIR`、`~/.cache/rail-explorer/<region>`。缺省地区为 custom。显式目录是最终目录，地区参数会校验索引元数据。查询也可用 --db 直接指定文件，与 --data-dir 互斥。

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

示例只表达乘车意图。站名、线路及其关联取决于本地数据。搜索允许子串，规划要求精确名称或站点 ID（如 n413828077）。同名站点按 stop_area 分组，无法唯一确定时返回候选。线路约束可选 line（线路关系名、ref 或轨道名）或 relation_id（关系数字 ID），两者互斥。换乘必须拆段。单段命令的 --via 可重复。最多 100 段，每段最多 50 个途经站。

参数解析成功后，stdout 默认输出一个 JSON 对象，也接受 --json。--help 和参数格式错误使用 argparse 的文本提示。退出码 0 表示成功，1 表示业务或文件错误，2 表示命令行语法错误。业务错误包含 code 和 error，部分提供 candidates 和从 1 开始的 leg。成功结果中 distance_m 单位为米，point 为 [纬度, 经度]，offset_m 为站点到轨道的距离。--details 增加有序轨道和 span（从 0 开始的轨道节点位置，小数为插值）。省略 -o 仅预览。输出文件不会覆盖。

## 与网页共用的部分和限制

CLI 复用建索引、附近轨道范围筛选、关系展开、轨道投影、截取与球面距离。通过 Python 包 quickjs-ng 执行网页的 journey_export.js 来合并轨迹和导出 KML。没有浏览器 Canvas 时支持十六进制颜色，其他颜色可能使用备用色。网页仍使用原来的交互式编辑与跨线连接。

站到站模式使用独立的 A* 搜索。站点优先投影到 500 米内符合条件的最近轨道，未指定 mode 时用首站匹配的类型锁定整段。按共享 OSM 节点连接，遵循明确的 oneway，排除 yard、siding、spur、crossover。每次搜索最多约 50 万节点。

未指定线路时，每对相邻站的搜索上限取直线距离的 3 倍和直线距离加 20 公里中的较大值。最近股道不通或超限时，起终站各考虑最多 4 个投影，距站中心最多比最近轨道多 25 米。优先尝试两端轨道同名、总偏移小的组合。途经站、停靠点和精确落轨的站点保持固定。改选会记录在 warnings 和 stations 的 nearest_way_id 中，way_id 为实际采用的轨道。仍超限时返回 detour_limit。山区或环线确需绕行时，可添加途经站或指定线路。指定线路后仍在该线路内选轨，不设绕行上限。

站台或并行线路可能投影到错误股道，路线关系只约束允许的轨道集合。结果是选定投影之间的最短路径推算，不检查时刻表、真实交路和列车调度，不能用作实际乘车或行车依据。没有找到路径也不代表现实中不通。

## Agent Skill 与验证

将 [skills/rail-explorer](../skills/rail-explorer/SKILL.md) 整个目录放到客户端的技能目录，例如个人 Codex 的 ~/.agents/skills/rail-explorer/，并确保 rail 在客户端 PATH 中可用。

安装 CLI 和网页依赖后运行测试。Node 仅用于网页回归和导出一致性对比。

```bash
python -m pip install . -r requirements.txt
python -m unittest discover -s tests -p 'test_*.py'
node --test tests/*.cjs
```

数据来自 [OpenStreetMap contributors](https://www.openstreetmap.org/copyright)，下载示例使用 [Geofabrik](https://download.geofabrik.de/) 提供的 OSM 提取文件。
