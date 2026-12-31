# Rail Explorer · Agent 安装入口

如果用户要求安装，请直接执行下列步骤并汇报验收结果。只需此页面的链接。CLI 和配套 Skill 从 [Sowevo/rail-explorer 的公开预发布](https://github.com/Sowevo/rail-explorer/releases) 下载。无需登录 GitHub、克隆仓库或使用 Docker。

## 1. 取得同一版本的程序和 Skill

使用 Python 3.10+，推荐 CPython 3.12，需支持 venv、pip 和 SQLite R-Tree。准备一个新的临时下载目录，进入该目录并运行以下 Python 代码。它仅下载两个文件并校验 GitHub 公布的 SHA-256。请勿使用 releases/latest 或仅含数据清单的 data-preview。

```python
import hashlib, json, re, urllib.request, zipfile
from pathlib import Path

repo = "Sowevo/rail-explorer"
api = f"https://api.github.com/repos/{repo}/releases?per_page=100"
with urllib.request.urlopen(api, timeout=30) as response:
    releases = json.load(response)
builds = [r for r in releases if r["prerelease"] and not r["draft"]
          and re.fullmatch(r"rail-preview-\d+", r["tag_name"])]
release = max(builds, key=lambda r: int(r["tag_name"].split("-")[-1]))
assets = {a["name"]: a for a in release["assets"]}
wheel, = [n for n in assets if re.fullmatch(r"rail_explorer-[0-9a-z.]+-py3-none-any\.whl", n)]
for name in (wheel, "rail-explorer-skill.zip"):
    url = f"https://github.com/{repo}/releases/download/{release['tag_name']}/{name}"
    with urllib.request.urlopen(url, timeout=60) as response:
        data = response.read()
    if "sha256:" + hashlib.sha256(data).hexdigest() != assets[name]["digest"]:
        raise ValueError("校验失败，停止安装 " + name)
    with Path(name).open("xb") as f:
        f.write(data)
with zipfile.ZipFile("rail-explorer-skill.zip") as z:
    skill = z.read("rail-explorer/SKILL.md").decode("utf-8")
if wheel.split("-")[1] not in skill:
    raise ValueError("CLI 与 Skill 版本不匹配")
Path("rail-explorer").mkdir()
Path("rail-explorer/SKILL.md").write_text(skill, encoding="utf-8")
print(release["html_url"], wheel)
```

若 GitHub API 受限，可通过上面的 Releases 页面找到编号最大的公开 `rail-preview-数字`，下载其中的 wheel 和 rail-explorer-skill.zip，核对页面的摘要并读取压缩包里的 rail-explorer/SKILL.md。若环境不支持下载、运行命令或持久化，请说明具体限制，不要声称已完成对应步骤。

## 2. 安装与验收

在刚才的下载目录内继续运行以下 Python 代码。虚拟环境按版本独立保存，不替换系统 Python。若当前平台另有持久化目录，可调整 base。仅安装工具时无需下载中日数据库。

```python
from pathlib import Path
import os, subprocess, sys

wheel, = Path.cwd().glob("rail_explorer-*-py3-none-any.whl")
base = Path.home() / ".local" / "share" / "rail-explorer" / wheel.name.split("-")[1]
folder = base / ("Scripts" if os.name == "nt" else "bin")
python = folder / ("python.exe" if os.name == "nt" else "python")
rail = folder / ("rail.exe" if os.name == "nt" else "rail")
if not base.exists():
    subprocess.run([sys.executable, "-m", "venv", base], check=True)
if not (base / "pyvenv.cfg").is_file():
    raise RuntimeError("目标目录不是虚拟环境，请换用独立目录")
subprocess.run([python, "-m", "pip", "install", wheel], check=True)
subprocess.run([python, "-m", "pip", "check"], check=True)
print("CLI", rail)
for args in (["preview", "--help"], ["data", "list", "--offline"], ["data", "list"]):
    subprocess.run([rail, *args], check=True)
```

确认 preview 可用、离线命令返回 ok=true、在线清单包含 china 和 japan。清单连不上时单独报告，不要自行改为下载全量 PBF。

## 3. 注册 Skill 并反馈

- 读取下载目录里的 `rail-explorer/SKILL.md`，按运行平台的 Skill 规范安装整个 `rail-explorer` 目录。例如 Codex 用户级目录为 `~/.agents/skills/rail-explorer/`。保留已有的本地定制，避免盲目覆盖。将上一步打印的 rail 绝对路径记入本地 Skill 正文，确保新会话也能找到对应版本。无需永久修改 PATH。
- 若平台不支持持久注册，在本次会话中按 SKILL.md 执行并明确说明。向用户报告版本、CLI 路径、Skill 路径、检查结果，以及新会话是否需要重新加载。
- 首次收到行程任务时按需下载对应地区数据库。已有 KML 可直接用 `rail preview journey.kml -o map.png`。绘制 PNG 需要在线地图，离线模式不支持。日常操作见配套 Skill。
