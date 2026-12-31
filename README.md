# Rail Explorer · 铁路轨迹规划与编辑

忘了记录一段高铁行程，或是地铁里 GPS 断了？用 Rail Explorer 根据 OpenStreetMap 铁路数据补画轨迹。可以让 AI Agent 按站点规划，在命令行批量处理，也可以在网页地图上逐段选轨。

*Plan and edit rail journeys on OpenStreetMap. Export KML, GPX or GeoJSON tracks and preview them on a map.*

## 快速开始

| 我想做什么 | 从哪里开始 | 能得到什么 |
| --- | --- | --- |
| 用一句话描述行程 | [让 AI Agent 安装](#让-ai-agent-安装) | Agent 调用 CLI，核对路线并交付文件 |
| 按站名、坐标或线路生成轨迹 | [使用命令行](#使用命令行) | JSON、KML、GPX、GeoJSON 和 PNG 预览 |
| 在地图上精确选轨、调整起终点 | [打开网页编辑器](#打开网页编辑器) | 交互式编辑和 KML 下载 |

CLI 和 Skill 已在 [GitHub 预发布](https://github.com/Sowevo/rail-explorer/releases) 提供，支持自动下载中国和日本的铁路数据库，无需 Docker。网页 Docker 镜像单独发布。

## 让 AI Agent 安装

把下面整段复制给能联网并执行命令的 Agent。它会按[安装指南](docs/agent-install.md)下载同一版本的 CLI 和 Skill。

```text
请按照以下地址的说明，安装 Rail Explorer CLI 和 Skill，并完成安装验证。

https://github.com/Sowevo/rail-explorer/blob/feature/rail-cli-skill/docs/agent-install.md
```

安装后可以试试这条请求。

```text
帮我补录北京南到上海虹桥的京沪高铁轨迹，核对是否有绕路或折返，给我 KML 文件和一张地图预览图。
```

## 使用命令行

需要 Python 3.10+，建议 3.12。在 [Releases](https://github.com/Sowevo/rail-explorer/releases) 找到编号最大的 `rail-preview-数字`，下载其中的 `.whl` 文件。以下示例适用于 macOS / Linux，在只放了这一个 Rail Explorer 安装包的目录中运行。

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install ./rail_explorer-*.whl
rail data list
```

### 从北京南到上海虹桥

```bash
rail line 京沪 --region china
rail route --region china --from 北京南 --to 上海虹桥 --mode rail \
  --line 京沪高铁 -o jinghu.kml --preview jinghu.png
```

第一条命令会在缺库时下载并校验中国数据库。第二条命令限定线路，输出轨迹和地图预览。用 2026-12-30 的中国数据实测，全程约 **1,309.58 公里**。如果只想先看里程和异常提示，可省略 `-o` 和 `--preview`。

### 已有 KML，直接看地图

```bash
rail preview jinghu.kml -o overview.png
```

无需铁路数据库。预览图会根据轨迹走向选择横版或竖版，保留分段和线色，标出起终点、里程与比例尺。需要指定尺寸时加 `--size 1600x1200`。

### 更多行程

| 需求 | 用法 |
| --- | --- |
| 搜索多语言站名和别名 | `rail station "Guangzhou South" --region china --lang en`。可用名称取决于 OSM 标注 |
| 指定经过的位置 | 起点、终点和每个 `--via` 都可用站名、站点 ID 或 WGS84 坐标（纬度,经度） |
| 途中换乘 | 同一段连续经过的站依次写入 `--via`。换乘拆成多个 `legs`，用 `rail build journey.json -o trip.kml`，段间不补直线 |
| 限定、偏好或排除线路 | `--line`、`--prefer-line`、`--avoid-line` 支持线路名、ref、关系 ID 和轨道 ID |
| 检查实际选轨 | `rail nearby` 查附近轨道，`--details` 查看经过的轨道，`rail batch` 批量核对 JSONL 行程 |
| 导出其他格式 | 将输出文件名改为 `trip.gpx` 或 `trip.geojson`。输出文件需使用新名称 |

[完整 CLI 示例与参数](docs/cli.md) · [Agent Skill](skills/rail-explorer/SKILL.md)

### 数据与联网

- **本地寻路**。已有数据库时，查站、寻路和轨迹导出都能离线运行。加 `--offline` 可禁止联网。在线 PNG 预览会请求覆盖轨迹区域的 OpenStreetMap 瓦片，离线模式不支持预览。
- **更新与回退**。预发布版默认使用 `~/.cache/rail-explorer-preview/`。数据满 7 天后自动检查更新，检查间隔至少 24 小时。可用 `rail data update china` 手动更新，或用 `rail data rollback china` 回退到保留的上一版。回退后暂停自动更新，手动更新可恢复。
- **其他地区**。可用 `--db` 指定已有 SQLite 文件，或用 [Geofabrik](https://download.geofabrik.de/) 的 PBF [自行建库](docs/cli.md#自行建库和本地文件)。本分支的网页源码和 CLI 可以共用一份 `rail.db`。自建库不会被自动更新覆盖。

## 打开网页编辑器

安装并启动 Docker。以下命令启动内置中国数据的网页，使用日本数据时把最后的 `:china` 换成 `:japan`。镜像支持 amd64 和 arm64。

```bash
docker run -d --name rail-explorer \
  -p 5050:5050 --restart unless-stopped \
  ghcr.io/sowevo/rail-explorer:china
```

1. 打开 [http://localhost:5050](http://localhost:5050)，搜索地点或移动地图到起点附近。
2. 右键查询附近轨道，查看线路关系，选择起始轨道和方向。
3. 沿轨道推进，遇到分支可手动选择，途中可退回、跨线连接、换乘或截取起终点。
4. 点击“下载 KML”。**行程只保存在当前页面内存中，刷新或关闭前请先导出。**

网页底图和在线地点搜索需要网络。本分支的网页还可切换到本地车站和线路搜索。使用其他地区、切换容器或更新镜像，请看 [Docker 数据管理](docs/docker.md)。

## 轨迹能代表实际车次吗？

Rail Explorer 根据地图上的铁路连接关系推算路线，无法恢复原始 GPS 记录，也无法仅凭起终点确定某趟列车的停站、站台或实际调度。建议按票据或时刻表补充途经站，核对换乘点、异常绕路和折返，再导入[世界迷雾（Fog of World）](https://fogofworld.app/zh-hans/)或其他地图工具。

## 更多文档

[网页操作指南](docs/usage.md) · [功能清单](docs/FEATURES.md) · [源码运行与开发](docs/development.md) · [GitHub Actions 与发布](docs/docker.md#github-actions)

地图数据 © [OpenStreetMap contributors](https://www.openstreetmap.org/copyright)，遵循 [ODbL 1.0](https://opendatacommons.org/licenses/odbl/1-0/)。铁路数据库使用 [Geofabrik](https://download.geofabrik.de/) 提供的 OSM 提取文件。
