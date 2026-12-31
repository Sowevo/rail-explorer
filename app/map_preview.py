"""Render visible OSM tiles and local KML LineStrings. Never follow links in KML."""
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from io import BytesIO
import math
import os
from pathlib import Path
import re
import tempfile
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from xml.etree import ElementTree as ET

from PIL import Image, ImageDraw, ImageFont

if __package__:
    from . import data_manager as dm
    from .stations import distance
else:
    import data_manager as dm
    from stations import distance

USER_AGENT = 'RailExplorerMapPreview/1.0 (https://github.com/Sowevo/rail-explorer)'
MAX_BYTES = 32 * 1024 * 1024
NAVY = '#122a41'
MUTED = '#50637a'


def parse_kml(raw):
    if len(raw) > MAX_BYTES:
        raise ValueError('KML 超过 32 MiB。')
    if '<!DOCTYPE' in raw.upper():
        raise ValueError('不支持带 DTD 的 KML。')
    root = ET.fromstring(raw)
    styles = {f"#{s.get('id')}": s for s in root.findall('.//{*}Style') if s.get('id')}
    lines = []
    for mark in root.iterfind('.//{*}Placemark'):
        name = mark.findtext('{*}name', '').strip()
        name = re.sub(r'^第\s*\d+\s*段\s*·\s*', '', name)[:2048]
        style = mark.find('{*}Style')
        if style is None:
            style = styles.get(mark.findtext('{*}styleUrl', '').strip())
        abgr = style.findtext('{*}LineStyle/{*}color', '').strip() if style is not None else ''
        colour = '#1976d2'
        if re.fullmatch('[0-9a-fA-F]{8}', abgr):
            colour = '#' + abgr[6:8] + abgr[4:6] + abgr[2:4]
        for node in mark.iterfind('.//{*}LineString/{*}coordinates'):
            points = []
            for token in (node.text or '').split():
                lon, lat, *_ = token.split(',')
                lon, lat = float(lon), float(lat)
                if not (-180 <= lon <= 180 and -85.05112878 <= lat <= 85.05112878):
                    raise ValueError('坐标超出 Web Mercator 范围。')
                points.append((lat, lon))
            if len(points) >= 2:
                lines.append((name, colour, points))
    if not lines:
        raise ValueError('KML 没有可绘制的 LineString 轨迹。')
    return lines


def project(lines):
    projected = []
    previous = None
    for _, _, points in lines:
        path = []
        for lat, lon in points:
            x = (lon + 180) / 360
            # 跨越日期变更线时使用相邻的世界副本。
            if previous is not None:
                x += round(previous - x)
            previous = x
            y = (1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2
            path.append((x, y))
        projected.append(path)
    return projected


def viewport(paths, size):
    left, top = [min(p[i] for path in paths for p in path) for i in (0, 1)]
    right, bottom = [max(p[i] for path in paths for p in path) for i in (0, 1)]
    dx, dy = right - left, bottom - top
    if size:
        match = re.fullmatch(r'(\d{3,4})[xX](\d{3,4})', size)
        if not match or not all(600 <= int(n) <= 3200 for n in match.groups()):
            raise ValueError('尺寸应为 宽x高，每边 600 至 3200 像素。')
        output = tuple(map(int, match.groups()))
        if max(output) > 2.5 * min(output):
            raise ValueError('预览图长边不能超过短边的 2.5 倍。')
        scale = max(output) / 1240
        w, h = round(output[0] / scale), round(output[1] / scale) - 152
    else:
        w, h = (770, 1160) if dy > dx * 1.3 else (1040, 568) if dx > dy * 1.5 else (900, 900)
        output = (round(w * 1.5), round((h + 152) * 1.5))
    zoom = 19
    while zoom and (dx * (256 << zoom) > w - 144 or dy * (256 << zoom) > h - min(160, h * .5)):
        zoom -= 1
    world = 256 << zoom
    ox = round((left + right) * world / 2 - w / 2)
    oy = round((top + bottom) * world / 2 - h / 2)
    return w, h, output, zoom, ox, oy


def decode(data):
    with Image.open(BytesIO(data), formats=['PNG']) as image:
        if image.size != (256, 256):
            raise ValueError('OSM 瓦片尺寸不正确。')
        return image.convert('RGB')


def tile(key):
    z, x, y = key
    folder = dm.cache() / 'tiles' / 'osm' / str(z) / str(x)
    path = folder / f'{y}.png'
    meta = path.with_suffix('.json')
    headers = {'User-Agent': USER_AGENT}
    old = None
    if path.is_file():
        try:
            old = decode(path.read_bytes())
            info = dm.load(meta)
            if time.time() < info.get('expires', 0):
                return old
            if info.get('etag'):
                headers['If-None-Match'] = info['etag']
            if info.get('modified'):
                headers['If-Modified-Since'] = info['modified']
        except (OSError, ValueError):
            pass
    url = f'https://tile.openstreetmap.org/{z}/{x}/{y}.png'
    try:
        with urlopen(Request(url, headers=headers), timeout=15) as response:
            data = response.read(1024 * 1024)
            image = decode(data)
            response_headers = response.headers
    except HTTPError as exc:
        if exc.code != 304 or old is None:
            raise
        response_headers = exc.headers
        image = old
    control = response_headers.get('Cache-Control', '').lower()
    if 'no-store' not in control:
        folder.mkdir(parents=True, exist_ok=True)
        if image is not old:
            with tempfile.TemporaryDirectory(dir=folder) as temp:
                stage = Path(temp) / 'tile'
                stage.write_bytes(data)
                os.replace(stage, path)
        match = re.search(r'\bmax-age=(\d+)', control)
        ttl = int(match[1]) if match else 7 * 86400
        dm.save(meta, dict(expires=time.time() + (0 if 'no-cache' in control else ttl),
                           etag=response_headers.get('ETag', headers.get('If-None-Match')),
                           modified=response_headers.get('Last-Modified', headers.get('If-Modified-Since'))))
    return image


def basemap(w, h, z, ox, oy):
    canvas = Image.new('RGB', (w, h), '#e7edf2')
    count = 1 << z
    positions = {}
    for x in range(ox // 256, (ox + w - 1) // 256 + 1):
        for y in range(max(0, oy // 256), min(count, (oy + h - 1) // 256 + 1)):
            positions.setdefault((z, x % count, y), []).append((x * 256 - ox, y * 256 - oy))
    dm.log(f'绘制 OpenStreetMap 底图，缩放级别 {z}，可见瓦片 {len(positions)} 张。')
    with ThreadPoolExecutor(max_workers=2) as pool:
        for key, image in zip(positions, pool.map(tile, positions)):
            for xy in positions[key]:
                canvas.paste(image, xy)
    return Image.blend(canvas, Image.new('RGB', canvas.size, 'white'), .24)


@lru_cache(maxsize=24)
def font(size, bold=False):
    weight = 'Bold' if bold else 'Regular'
    for path in (os.getenv('RAIL_PREVIEW_FONT'), f'NotoSansCJK-{weight}.ttc', 'msyh.ttc',
                 'PingFang.ttc', 'Hiragino Sans GB.ttc', 'YuGothM.ttc',
                 'DejaVuSans-Bold.ttf' if bold else 'DejaVuSans.ttf'):
        if path:
            try:
                return ImageFont.truetype(path, size, index=2 if path.startswith('NotoSansCJK-') else 0)
            except OSError:
                pass
    return ImageFont.load_default(size=size)


def shorten(text, face, width):
    if face.getlength(text) <= width:
        return text
    text = text[:80]
    while text and face.getlength(text + '…') > width:
        text = text[:-1]
    return text + '…' if text else ''


def render(raw, target, size=None, subtitle=None, metres=None):
    if target.suffix.lower() != '.png':
        raise ValueError('预览文件必须以 .png 结尾。')
    if target.exists():
        raise FileExistsError(f'预览文件已存在：{target}')
    if not target.parent.is_dir():
        raise FileNotFoundError(f'预览目录不存在：{target.parent}')
    lines = parse_kml(raw)
    paths = project(lines)
    w, h, output, zoom, ox, oy = viewport(paths, size)
    world = 256 << zoom
    if metres is None:
        metres = sum(distance(a, b) for _, _, pts in lines for a, b in zip(pts, pts[1:]))
    layer = basemap(w, h, zoom, ox, oy)
    # 双倍像素绘制线条与文字，再统一缩放。
    image = Image.new('RGB', (2*w, 2*(h+152)), 'white')
    image.paste(layer.resize((w*2, h*2), Image.Resampling.BICUBIC), (0, 208))
    draw = ImageDraw.Draw(image)
    face = font(32)
    cjk = bytes(face.getmask('站')) != bytes(face.getmask('图'))
    names = [lines[0][0].split(' → ')[0], lines[-1][0].split(' → ')[-1]]
    labels = ['起', '终'] if cjk else ['Start', 'End']
    if not cjk and any(not n.isascii() for n in names):
        dm.log('缺少中文字体，预览使用英文标记。可设置 RAIL_PREVIEW_FONT。')
        names = ['', '']

    def text(x, y, value, sz, colour=NAVY, bold=False, anchor='lm', limit=None):
        f = font(sz*2, bold)
        if limit:
            value = shorten(value, f, limit*2)
        draw.text((x*2, y*2), value, font=f, fill=colour, anchor=anchor)

    title = ' → '.join(names) if names[0] != names[1] else names[0]
    title = title or ('轨道行程' if cjk else 'Rail journey')
    caption = '轨迹预览' if cjk else 'KML preview'
    if subtitle and (cjk or subtitle.isascii()):
        caption = subtitle + '   /   ' + caption
    draw.rounded_rectangle((52, 46, 64, 166), 6, lines[0][1])
    km = f'{metres/1000:,.2f} km'
    sz = 30 if w >= 580 else 20
    text(49, 33, title, sz, bold=True, limit=max(70, w-100-font(sz*2, True).getlength(km)/2))
    text(50, 70, caption, 17, MUTED, limit=w-205)
    text(w-26, 42, km, sz, bold=True, anchor='rm')
    text(w-26, 75, 'Rail Explorer', 15, MUTED, anchor='rm')

    def pixel(point):
        return round((point[0]*world-ox)*2), round((point[1]*world-oy+104)*2)

    segments = [(list(map(pixel, path)), line[1]) for line, path in zip(lines, paths)]
    for width in (22, 15, 11):
        for points, colour in segments:
            shade = tuple(int(colour[i:i+2], 16)*2//3 for i in (1, 3, 5))
            draw.line(points, 'white' if width == 22 else shade if width == 15 else colour,
                      width=width, joint='curve')
    endpoints = [segments[0][0][0], segments[-1][0][-1]]
    for i, (x, y) in enumerate(endpoints):
        side = 1 if y > 208+h else -1
        if abs(y-endpoints[1-i][1]) < 200 and abs(x-endpoints[1-i][0]) < 520:
            side = 1 if i else -1
        cy = y + side*84
        cy = max(254, min(cy, 208+2*h-46))
        name = shorten(names[i], font(40, True), min(380, w-118))
        prefix = labels[i]
        box = round(font(32, True).getlength(prefix) + font(40, True).getlength(name)) + 68
        left = max(10, min(x-box//2, 2*w-box-10))
        draw.line([(x,y),(x,cy)], NAVY, 6)
        draw.rounded_rectangle((left,cy-40,left+box,cy+40), 16, NAVY)
        text(left/2+11, cy/2, prefix, 16, '#b5cedf', True)
        text((left+box)/2-11, cy/2, name, 20, 'white', True, 'rm')
        draw.ellipse((x-22,y-22,x+22,y+22), 'white', NAVY, 5)
        draw.ellipse((x-11,y-11,x+11,y+11), lines[0 if i == 0 else -1][1])

    mpp = 40075016.686 / world / math.cosh(math.pi*(1-2*(oy+h/2)/world))
    power = 10**math.floor(math.log10(145*mpp))
    step = max(n*power for n in (1,2,5) if n*power <= 145*mpp)
    y = h + 132
    end = 24 + step/mpp
    draw.line([(48,2*y-10),(48,2*y),(end*2,2*y),(end*2,2*y-10)], NAVY, 4)
    text(end+10, y-2, f'{step/1000:g} km' if step >= 1000 else f'{step:g} m', 14)
    text(w-20, y-2, '© OpenStreetMap contributors' + ('   ·   openstreetmap.org/copyright' if w>710 else ''),
         14 if w>500 else 11, MUTED, anchor='rm')
    with tempfile.TemporaryDirectory(dir=target.parent) as temp:
        stage = Path(temp) / 'map.png'
        image.resize(output, Image.Resampling.LANCZOS).save(stage)
        os.link(stage, target)
    return dict(output=str(target), width=output[0], height=output[1], zoom=zoom,
                distance_m=round(metres, 1), segments=len(lines))
