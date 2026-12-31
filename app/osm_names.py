"""OSM 原生名称索引。只归一化检索键，原始拼写保留用于展示。"""
import json
import unicodedata
import zlib

FIELDS = ('name', 'official_name', 'short_name', 'alt_name', 'loc_name', 'int_name', 'old_name')
DASHES = str.maketrans('‐‑‒–—−', '------')


def normalize(text):
    text = unicodedata.normalize('NFKC', text).casefold().translate(DASHES)
    # 只去除拉丁字母的组合重音，不能丢失假名浊点或其他文字的附标。
    result = []
    latin = False
    for char in unicodedata.normalize('NFD', text):
        if unicodedata.combining(char):
            if latin:
                continue
        else:
            latin = 'LATIN' in unicodedata.name(char, '')
        if 'ァ' <= char <= 'ヶ':
            char = chr(ord(char) - 96)
        result.append(char)
    return ' '.join(unicodedata.normalize('NFC', ''.join(result)).split())


def name_tags(tags):
    return {k: v for k, v in tags.items() if v and (k == 'ref' or k.partition(':')[0] in FIELDS)
            and k.partition(':')[2] not in ('source', 'etymology', 'pronunciation', 'wikidata')
            and k.count(':') <= 1}


def labels(tags, primary=None):
    pairs = []
    if primary:
        pairs.append(('name', primary))
    for tag, value in sorted(name_tags(tags).items()):
        for part in value.split(';'):
            if part.strip():
                pairs.append((tag, part.strip()))
    return tuple(dict.fromkeys(pairs))


class NameIndex:
    """重复使用同一组名称的轨道、站台共用一份标签和检索键。"""
    def __init__(self):
        self.groups = {}
        self.members = []

    def add(self, scope, ident, tags, primary=None, area=None):
        pairs = labels(tags, primary)
        if area:
            pairs = tuple(dict.fromkeys(labels(area, primary) + pairs))
        if not pairs:
            return None
        key = (scope, pairs)
        if key not in self.groups:
            self.members.append([])
            self.groups[key] = len(self.members)
        group = self.groups[key]
        self.members[group - 1].append(ident)
        return group

    def write(self, db):
        db.execute('CREATE TABLE name_sets (id INTEGER PRIMARY KEY, labels TEXT, members BLOB)')
        db.execute('CREATE TABLE name_keys (scope TEXT, folded TEXT, group_id INTEGER, '
                   'PRIMARY KEY(scope,folded,group_id)) WITHOUT ROWID')
        for (scope, pairs), group in self.groups.items():
            ids = json.dumps(self.members[group - 1], separators=(',', ':')).encode()
            db.execute('INSERT INTO name_sets VALUES (?,?,?)',
                       (group, json.dumps(pairs, ensure_ascii=False, separators=(',', ':')), zlib.compress(ids, 1)))
            keys = {('ref:' + value if tag == 'ref' else normalize(value)) for tag, value in pairs}
            db.executemany('INSERT INTO name_keys VALUES (?,?,?)', ((scope, k, group) for k in sorted(keys) if k))


def display(pairs, lang, fallback):
    code = (lang or '').strip().lower()
    while code:
        for tag, value in pairs:
            if tag.lower() == 'name:' + code:
                return value
        code = code.rpartition('-')[0]
    return fallback


def match(pairs, query, key, exact):
    best = None
    for tag, value in pairs:
        if tag == 'ref':
            if value != query:
                continue
            level = 0
        else:
            folded = normalize(value)
            if value.casefold() == query.casefold():
                level = 0
            elif folded == key:
                level = 1
            elif not exact and key in folded:
                level = 2
            else:
                continue
        family = tag.partition(':')[0]
        score = (level, family == 'old_name', tag != 'name', family not in ('name', 'ref'))
        if best is None or score < best[0]:
            best = score, dict(matched_name=value, matched_tag=tag,
                               match_type=('exact', 'normalized', 'substring')[level])
    return best


def lookup(db, scope, query, exact=False):
    query = query.strip()
    key = normalize(query)
    if not key:
        raise ValueError('请输入名称。')
    # 精确寻路走主键，只有交互搜索使用子串扫描。
    sql = 'SELECT group_id FROM name_keys WHERE scope=? AND '
    sql += 'folded=?' if exact else 'instr(folded,?)>0'
    sql += ' UNION SELECT group_id FROM name_keys WHERE scope=? AND folded=?'
    rows = db.execute('SELECT labels,members FROM name_sets WHERE id IN (' + sql + ')',
                      (scope, key, scope, 'ref:' + query))
    for raw, members in rows:
        pairs = json.loads(raw)
        hit = match(pairs, query, key, exact)
        if hit:
            score, info = hit
            for ident in json.loads(zlib.decompress(members)):
                yield ident, pairs, score, info
