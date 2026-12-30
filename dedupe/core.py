import os, hashlib, json, shutil, html, csv, time, zipfile
from dataclasses import dataclass
from concurrent.futures import ThreadPoolExecutor
from collections import defaultdict
from xml.sax.saxutils import escape as _xesc

CHUNK = 8 << 20
SAMPLE = 64 * 1024
SESSION_VERSION = 1


@dataclass
class FileInfo:
    path: str
    size: int
    mtime: float
    partial: str = ""
    full: str = ""


@dataclass
class PlanEntry:
    group: int
    fi: FileInfo
    action: str = "KEEP"     # KEEP | DELETE | MOVE
    dest: str = ""           # куда переносить при MOVE


class HashCache:
    def __init__(self, path):
        self.path = path
        self.data = {}
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    self.data = json.load(f)
            except Exception:
                self.data = {}

    def _key(self, fi):
        return f"{fi.path}|{fi.size}|{int(fi.mtime)}"

    def get(self, fi):
        return self.data.get(self._key(fi), {})

    def put(self, fi, updates):
        self.data.setdefault(self._key(fi), {}).update(updates)

    def save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.data, f)
        os.replace(tmp, self.path)


def human_size(n):
    n = float(n)
    for u in ("Б", "КБ", "МБ", "ГБ", "ТБ"):
        if n < 1024 or u == "ТБ":
            return f"{int(n)} {u}" if u == "Б" else f"{n:.1f} {u}"
        n /= 1024.0


def partial_hash(path, size):
    h = hashlib.blake2b(digest_size=16)
    with open(path, "rb") as f:
        h.update(f.read(SAMPLE))
        if size > SAMPLE:
            f.seek(max(0, size - SAMPLE))
            h.update(f.read(SAMPLE))
    return h.hexdigest()


def full_hash(path):
    h = hashlib.blake2b(digest_size=16)
    with open(path, "rb") as f:
        while True:
            b = f.read(CHUNK)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def scan(root, exclude=None, on_progress=None):
    files, stack = [], [root]
    while stack:
        d = stack.pop()
        try:
            with os.scandir(d) as it:
                for e in it:
                    if exclude and any(x in e.path for x in exclude):
                        continue
                    try:
                        if e.is_dir(follow_symlinks=False):
                            stack.append(e.path)
                        elif e.is_file(follow_symlinks=False):
                            st = e.stat()
                            files.append(FileInfo(e.path, st.st_size, st.st_mtime))
                            if on_progress and len(files) % 500 == 0:
                                on_progress("scan", len(files), 0)
                    except OSError:
                        continue
        except OSError:
            continue
    if on_progress:
        on_progress("scan", len(files), 0)
    return files


def find_duplicates(files, cache, include_empty=False, workers=4, on_progress=None):
    by_size = {}
    for fi in files:
        if fi.size == 0 and not include_empty:
            continue
        by_size.setdefault(fi.size, []).append(fi)

    candidates = [fi for g in by_size.values() if len(g) >= 2 for fi in g]
    if not candidates:
        return []

    def get_partial(fi):
        c = cache.get(fi)
        if "partial" in c:
            fi.partial = c["partial"]
            return fi
        try:
            fi.partial = partial_hash(fi.path, fi.size)
        except OSError:
            return None
        cache.put(fi, {"partial": fi.partial, "size": fi.size})
        return fi

    def get_full(fi):
        c = cache.get(fi)
        if "full" in c:
            fi.full = c["full"]
            return fi
        try:
            fi.full = full_hash(fi.path)
        except OSError:
            return None
        cache.put(fi, {"full": fi.full, "size": fi.size})
        return fi

    with ThreadPoolExecutor(max_workers=workers) as pool:
        total = len(candidates)
        if on_progress:
            on_progress("partial", 0, total)
        by_partial, done = {}, 0
        for fi in pool.map(get_partial, candidates):
            done += 1
            if on_progress and (done % 50 == 0 or done == total):
                on_progress("partial", done, total)
            if fi is not None:
                by_partial.setdefault((fi.size, fi.partial), []).append(fi)

        pgroups = [g for g in by_partial.values() if len(g) >= 2]
        full_cands = [fi for g in pgroups for fi in g]

        total = len(full_cands)
        if on_progress:
            on_progress("full", 0, total)
        by_full, done = {}, 0
        for fi in pool.map(get_full, full_cands):
            done += 1
            if on_progress and (done % 50 == 0 or done == total):
                on_progress("full", done, total)
            if fi is not None:
                by_full.setdefault((fi.size, fi.full), []).append(fi)

        return [g for g in by_full.values() if len(g) >= 2]


def choose_keep(group, policy="oldest"):
    if policy == "oldest":
        return min(range(len(group)), key=lambda i: group[i].mtime)
    if policy == "newest":
        return max(range(len(group)), key=lambda i: group[i].mtime)
    if policy == "shortest":
        return min(range(len(group)), key=lambda i: (len(group[i].path), group[i].path))
    if policy == "shallowest":
        return min(range(len(group)), key=lambda i: (group[i].path.count(os.sep), group[i].path))
    return 0


def default_actions(groups, policy="oldest"):
    """Политика -> стартовые действия: один KEEP на группу, остальные DELETE."""
    actions = {}
    for g in groups:
        k = choose_keep(g, policy)
        for i, fi in enumerate(g):
            actions[fi.path] = "KEEP" if i == k else "DELETE"
    return actions


def reset_group_actions(group, policy):
    k = choose_keep(group, policy)
    out = {}
    for i, fi in enumerate(group):
        out[fi.path] = "KEEP" if i == k else "DELETE"
    return out


def build_plan(groups, actions, dests=None):
    dests = dests or {}
    plan = []
    for gi, g in enumerate(groups, 1):
        for fi in g:
            act = actions.get(fi.path, "KEEP")
            plan.append(PlanEntry(gi, fi, act, dests.get(fi.path, "") if act == "MOVE" else ""))
    return plan


# ---------------------------------------------------------------- статистика

def plan_stats(plan):
    """Сводка по плану: веса, освобождаемое место, доля дублей."""
    total = sum(e.fi.size for e in plan)
    freed = sum(e.fi.size for e in plan if e.action == "DELETE")
    moved = sum(e.fi.size for e in plan if e.action == "MOVE")
    keep = sum(e.fi.size for e in plan if e.action == "KEEP")
    by_group = defaultdict(list)
    for e in plan:
        by_group[e.group].append(e)
    return {
        "files": len(plan),
        "groups": len(by_group),
        "total_bytes": total,
        "keep_bytes": keep,
        "delete_bytes": freed,
        "move_bytes": moved,
        "after_bytes": total - freed,          # что останется после чистки
        "share": (freed * 100.0 / total) if total else 0.0,
    }


def group_stats(plan):
    """Список словарей по группам: gid, файлов, вес, delete шт, освободится."""
    by_group = defaultdict(list)
    for e in plan:
        by_group[e.group].append(e)
    out = []
    for gid in sorted(by_group):
        ents = by_group[gid]
        out.append({
            "group": gid,
            "files": len(ents),
            "bytes": sum(e.fi.size for e in ents),
            "deletes": sum(1 for e in ents if e.action == "DELETE"),
            "freed": sum(e.fi.size for e in ents if e.action == "DELETE"),
        })
    return out


# ---------------------------------------------------------------- экспорт

def plan_to_html(plan, root, out_path):
    st = plan_stats(plan)
    by_group = defaultdict(list)
    for e in plan:
        by_group[e.group].append(e)
    n_del = sum(1 for e in plan if e.action == "DELETE")
    n_mv = sum(1 for e in plan if e.action == "MOVE")
    rows = []
    for gid in sorted(by_group):
        ents = by_group[gid]
        gbytes = sum(e.fi.size for e in ents)
        rows.append(f'<tr class="grp"><td colspan="5">Группа {gid} · '
                    f'{len(ents)} × {human_size(ents[0].fi.size)} · '
                    f'вес {human_size(gbytes)}</td></tr>')
        for e in ents:
            cls = {"KEEP": "keep", "DELETE": "del", "MOVE": "move"}.get(e.action, "")
            extra = f' &rarr; {html.escape(e.dest)}' if e.action == "MOVE" and e.dest else ""
            rows.append(f'<tr class="{cls}"><td>{e.action}{extra}</td>'
                        f'<td>{html.escape(e.fi.path)}</td>'
                        f'<td>{human_size(e.fi.size)}</td><td>{e.fi.mtime:.0f}</td>'
                        f'<td>{html.escape(e.fi.full[:16])}</td></tr>')
    doc = f"""<!doctype html><meta charset="utf-8"><title>Dedupe dry-run</title>
<style>
body{{font:14px monospace;margin:1rem}}
table{{border-collapse:collapse;width:100%}}
td{{padding:2px 8px;border-bottom:1px solid #eee}}
tr.keep{{background:#e8f5e9}}
tr.del{{background:#ffebee;color:#b71c1c}}
tr.move{{background:#fff8e1;color:#e65100}}
tr.grp td{{background:#263238;color:#fff;font-weight:bold}}
</style>
<h2>Dry-run: {html.escape(root)}</h2>
<p>Групп: {st["groups"]} · файлов: {st["files"]} ·
 общий вес: {human_size(st["total_bytes"])} ·
 DELETE: {n_del} · MOVE: {n_mv}</p>
<p><b>Освободится: {human_size(st["delete_bytes"])}
 ({st["share"]:.1f}%)</b> · останется: {human_size(st["after_bytes"])}</p>
<table>{''.join(rows)}</table>"""
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(doc)


def plan_to_csv(plan, out_path):
    with open(out_path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["group", "action", "path", "size", "mtime", "hash", "dest"])
        for e in plan:
            w.writerow([e.group, e.action, e.fi.path, e.fi.size,
                        int(e.fi.mtime), e.fi.full, e.dest])


# ---------------------------------------------------------------- XLSX

_CT_TMPL = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
<Default Extension="xml" ContentType="application/xml"/>
<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
{sheets}
<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>
</Types>"""

_ROOT_RELS = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>
</Relationships>"""

_WB_TMPL = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"
 xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
<sheets>{sheets}</sheets></workbook>"""

_RELS_TMPL = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
{rels}</Relationships>"""

_STYLES = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
<fonts count="3">
<font><sz val="11"/><name val="Calibri"/></font>
<font><b/><sz val="11"/><name val="Calibri"/></font>
<font><b/><sz val="11"/><color rgb="FFFFFFFF"/><name val="Calibri"/></font>
</fonts>
<fills count="6">
<fill><patternFill patternType="none"/></fill>
<fill><patternFill patternType="gray125"/></fill>
<fill><patternFill patternType="solid"><fgColor rgb="FF263238"/><bgColor indexed="64"/></patternFill></fill>
<fill><patternFill patternType="solid"><fgColor rgb="FFE8F5E9"/><bgColor indexed="64"/></patternFill></fill>
<fill><patternFill patternType="solid"><fgColor rgb="FFFFEBEE"/><bgColor indexed="64"/></patternFill></fill>
<fill><patternFill patternType="solid"><fgColor rgb="FFFFF8E1"/><bgColor indexed="64"/></patternFill></fill>
</fills>
<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>
<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>
<cellXfs count="5">
<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>
<xf numFmtId="0" fontId="2" fillId="2" borderId="0" xfId="0" applyFont="1" applyFill="1"/>
<xf numFmtId="0" fontId="0" fillId="3" borderId="0" xfId="0" applyFill="1"/>
<xf numFmtId="0" fontId="0" fillId="4" borderId="0" xfId="0" applyFill="1"/>
<xf numFmtId="0" fontId="0" fillId="5" borderId="0" xfId="0" applyFill="1"/>
</cellXfs>
<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>
</styleSheet>"""


def _xattr(s):
    return _xesc(str(s), {'"': "&quot;", "'": "&apos;"})


def _col_name(i):
    s, i = "", i + 1
    while i:
        i, r = divmod(i - 1, 26)
        s = chr(65 + r) + s
    return s


def _col_index(ref):
    n = 0
    for ch in ref:
        if ch.isalpha():
            n = n * 26 + (ord(ch.upper()) - 64)
        else:
            break
    return n - 1


def _norm_cell(cell):
    if isinstance(cell, tuple):
        v = cell[0]
        st = cell[1] if len(cell) > 1 else 0
        num = cell[2] if len(cell) > 2 else isinstance(v, (int, float))
        return v, st, num
    return cell, 0, isinstance(cell, (int, float))


def _sheet_xml(cols, rows):
    out = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
           '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">',
           '<sheetViews><sheetView workbookViewId="0">'
           '<pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/>'
           '</sheetView></sheetViews>']
    if cols:
        out.append("<cols>")
        for i, w in enumerate(cols, 1):
            out.append(f'<col min="{i}" max="{i}" width="{w}" customWidth="1"/>')
        out.append("</cols>")
    out.append("<sheetData>")
    for r, row in enumerate(rows, 1):
        out.append(f'<row r="{r}">')
        for c, cell in enumerate(row):
            v, st, num = _norm_cell(cell)
            ref = f"{_col_name(c)}{r}"
            if num and v != "" and v is not None:
                out.append(f'<c r="{ref}" s="{st}"><v>{v}</v></c>')
            elif v == "" or v is None:
                out.append(f'<c r="{ref}" s="{st}"/>')
            else:
                out.append(f'<c r="{ref}" s="{st}" t="inlineStr">'
                           f'<is><t xml:space="preserve">{_xesc(str(v))}</t></is></c>')
        out.append("</row>")
    out.append("</sheetData></worksheet>")
    return "".join(out)


def _write_xlsx(out_path, sheets):
    ct_over = "\n".join(
        f'<Override PartName="/xl/worksheets/sheet{i}.xml" '
        f'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        for i in range(1, len(sheets) + 1))
    wb_sheets = "".join(
        f'<sheet name="{_xattr(s["name"])}" sheetId="{i}" r:id="rId{i}"/>'
        for i, s in enumerate(sheets, 1))
    rels = "".join(
        f'<Relationship Id="rId{i}" '
        f'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
        f'Target="worksheets/sheet{i}.xml"/>'
        for i in range(1, len(sheets) + 1))
    rels += (f'<Relationship Id="rId{len(sheets)+1}" '
             f'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" '
             f'Target="styles.xml"/>')
    tmp = out_path + ".tmp"
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", _CT_TMPL.format(sheets=ct_over))
        z.writestr("_rels/.rels", _ROOT_RELS)
        z.writestr("xl/workbook.xml", _WB_TMPL.format(sheets=wb_sheets))
        z.writestr("xl/_rels/workbook.xml.rels", _RELS_TMPL.format(rels=rels))
        z.writestr("xl/styles.xml", _STYLES)
        for i, s in enumerate(sheets, 1):
            z.writestr(f"xl/worksheets/sheet{i}.xml", _sheet_xml(s["cols"], s["rows"]))
    os.replace(tmp, out_path)


def plan_to_xlsx(plan, out_path, root=""):
    """План в XLSX: «План» (колонки + веса), «Сводка», «Группы»."""
    st = plan_stats(plan)
    by_group = defaultdict(list)
    for e in plan:
        by_group[e.group].append(e)

    H = 1
    rows = [[("Группа", H), ("Действие", H), ("Путь", H), ("Размер", H),
             ("Байт", H), ("Вес группы", H), ("Изменён", H), ("Хэш", H), ("Куда", H)]]
    for gid in sorted(by_group):
        ents = by_group[gid]
        gbytes = sum(e.fi.size for e in ents)
        rows.append([(f"Группа {gid} · {len(ents)} × {human_size(ents[0].fi.size)}"
                      f" · вес {human_size(gbytes)}", H)] + [("", H)] * 8)
        for e in ents:
            stl = {"KEEP": 2, "DELETE": 3, "MOVE": 4}.get(e.action, 0)
            rows.append([
                (gid, stl, True),
                (e.action, stl),
                (e.fi.path, stl),
                (human_size(e.fi.size), stl),
                (e.fi.size, stl, True),
                (gbytes, stl, True),
                (time.strftime("%Y-%m-%d %H:%M", time.localtime(e.fi.mtime)), stl),
                (e.fi.full[:16], stl),
                (e.dest, stl),
            ])

    n_keep = sum(1 for e in plan if e.action == "KEEP")
    n_del = sum(1 for e in plan if e.action == "DELETE")
    n_mv = sum(1 for e in plan if e.action == "MOVE")

    summary = [
        [("Параметр", H), ("Значение", H)],
        [("Корень", 0), (root, 0)],
        [("Дата экспорта", 0), (time.strftime("%Y-%m-%d %H:%M:%S"), 0)],
        [("Групп", 0), (st["groups"], 0, True)],
        [("Файлов в группах", 0), (st["files"], 0, True)],
        [("KEEP, шт", 0), (n_keep, 0, True)],
        [("DELETE, шт", 0), (n_del, 0, True)],
        [("MOVE, шт", 0), (n_mv, 0, True)],
        [("Общий вес файлов в группах", 0), (human_size(st["total_bytes"]), 0)],
        [("Общий вес, байт", 0), (st["total_bytes"], 0, True)],
        [("Вес KEEP (останется)", 0), (human_size(st["keep_bytes"]), 0)],
        [("Вес MOVE (переносится)", 0), (human_size(st["move_bytes"]), 0)],
        [("Вес DELETE (освободится)", 0), (human_size(st["delete_bytes"]), 0)],
        [("Освободится, байт", 0), (st["delete_bytes"], 0, True)],
        [("Останется после чистки", 0), (human_size(st["after_bytes"]), 0)],
        [("Останется, байт", 0), (st["after_bytes"], 0, True)],
        [("Доля дублей, %", 0), (round(st["share"], 2), 0, True)],
    ]

    gstats = group_stats(plan)
    grows = [[("Группа", H), ("Файлов", H), ("Вес группы", H),
              ("Вес группы, байт", H), ("DELETE, шт", H),
              ("Освободится", H), ("Освободится, байт", H)]]
    for g in gstats:
        grows.append([
            (g["group"], 0, True),
            (g["files"], 0, True),
            (human_size(g["bytes"]), 0),
            (g["bytes"], 0, True),
            (g["deletes"], 0, True),
            (human_size(g["freed"]), 0),
            (g["freed"], 0, True),
        ])
    grows.append([
        ("ИТОГО", H),
        (st["files"], H, True),
        (human_size(st["total_bytes"]), H),
        (st["total_bytes"], H, True),
        (sum(g["deletes"] for g in gstats), H, True),
        (human_size(st["delete_bytes"]), H),
        (st["delete_bytes"], H, True),
    ])

    _write_xlsx(out_path, [
        {"name": "План", "cols": [8, 10, 80, 12, 14, 14, 18, 20, 40], "rows": rows},
        {"name": "Сводка", "cols": [32, 90], "rows": summary},
        {"name": "Группы", "cols": [10, 10, 14, 18, 12, 16, 20], "rows": grows},
    ])


# ---------------------------------------------------------------- чтение плана

def _read_xlsx_rows(path):
    import xml.etree.ElementTree as ET
    NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    with zipfile.ZipFile(path) as z:
        names = sorted(n for n in z.namelist()
                       if n.startswith("xl/worksheets/sheet") and n.endswith(".xml"))
        if not names:
            raise ValueError("в файле нет листов")
        shared = []
        if "xl/sharedStrings.xml" in z.namelist():
            sroot = ET.fromstring(z.read("xl/sharedStrings.xml"))
            for si in sroot.findall(f"{NS}si"):
                shared.append("".join(t.text or "" for t in si.iter(f"{NS}t")))
        root = ET.fromstring(z.read(names[0]))
        rows = []
        for row in root.iter(f"{NS}row"):
            cells = {}
            for c in row.findall(f"{NS}c"):
                ref = c.get("r") or ""
                col = _col_index(ref) if ref else len(cells)
                t = c.get("t")
                if t == "inlineStr":
                    is_el = c.find(f"{NS}is")
                    val = ("".join(x.text or "" for x in is_el.iter(f"{NS}t"))
                           if is_el is not None else "")
                elif t == "s":
                    v = c.find(f"{NS}v")
                    val = shared[int(v.text)] if v is not None and v.text else ""
                else:
                    v = c.find(f"{NS}v")
                    val = v.text if v is not None and v.text else ""
                cells[col] = val
            if cells:
                rows.append([cells.get(i, "") for i in range(max(cells) + 1)])
        return rows


def _actions_from_rows(rows):
    def find(header, *names):
        for n in names:
            if n in header:
                return header.index(n)
        return None

    hidx, header = None, None
    for i, r in enumerate(rows):
        low = [str(c).strip().lower() for c in r]
        if (find(low, "действие", "action") is not None
                and find(low, "путь", "path") is not None):
            hidx, header = i, low
            break
    if hidx is None:
        raise ValueError("не найден заголовок с колонками «Путь» и «Действие»")

    ia = find(header, "действие", "action")
    ip = find(header, "путь", "path")
    idest = find(header, "куда", "dest")

    out = {}
    for r in rows[hidx + 1:]:
        def cell(i):
            return str(r[i]).strip() if i is not None and i < len(r) else ""
        act = cell(ia).upper()
        if act not in ("KEEP", "DELETE", "MOVE"):
            continue
        p = cell(ip)
        if p:
            out[p] = (act, cell(idest))
    return out


def import_plan(path):
    """CSV или XLSX -> {path: (action, dest)}."""
    if path.lower().endswith(".csv"):
        with open(path, newline="", encoding="utf-8") as f:
            rows = list(csv.reader(f))
    else:
        rows = _read_xlsx_rows(path)
    return _actions_from_rows(rows)


# ---------------------------------------------------------------- сессия

def save_session(path, root, policy, groups, actions, dests, known=None):
    data = {
        "version": SESSION_VERSION,
        "saved_at": time.time(),
        "root": root,
        "policy": policy,
        "known": sorted(known) if known else [],
        "groups": [[{"path": f.path, "size": f.size, "mtime": f.mtime,
                     "partial": f.partial, "full": f.full} for f in g]
                   for g in groups],
        "actions": dict(actions),
        "dests": dict(dests),
    }
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, path)
    return data


def load_session(path):
    with open(path, "r", encoding="utf-8") as f:
        d = json.load(f)
    d["groups"] = [[FileInfo(x["path"], x["size"], x["mtime"],
                             x.get("partial", ""), x.get("full", ""))
                    for x in g] for g in d.get("groups", [])]
    d.setdefault("actions", {})
    d.setdefault("dests", {})
    d.setdefault("known", [])
    d.setdefault("policy", "oldest")
    d.setdefault("root", "")
    return d


def reconcile(groups, actions, dests, known, files):
    """Сверка сессии с диском.
    Возвращает (groups, actions, dests, missing, new_files, changed)."""
    disk = {fi.path: fi for fi in files}
    known_set = set(known) | {f.path for g in groups for f in g}
    missing, changed, out_groups = [], [], []
    for g in groups:
        ng = []
        for f in g:
            d = disk.get(f.path)
            if d is None:
                missing.append(f.path)
                continue
            if d.size != f.size or int(d.mtime) != int(f.mtime):
                changed.append(f.path)
                f.size, f.mtime = d.size, d.mtime
                f.partial = f.full = ""      # заставит перехэшировать
            ng.append(f)
        if len(ng) >= 2:
            out_groups.append(ng)
        else:
            missing.extend(x.path for x in ng)
    kept = {f.path for g in out_groups for f in g}
    actions = {p: a for p, a in actions.items() if p in kept}
    dests = {p: d for p, d in dests.items() if p in kept}
    new_files = [fi for fi in files if fi.path not in known_set]
    return out_groups, actions, dests, missing, new_files, changed


# ---------------------------------------------------------------- выполнение

def _unique(dst):
    if not os.path.exists(dst):
        return dst
    base, ext = os.path.splitext(dst)
    i = 1
    while os.path.exists(f"{base}.{i}{ext}"):
        i += 1
    return f"{base}.{i}{ext}"


def execute_plan(plan, root, quarantine_dir):
    """DELETE -> карантин, MOVE -> dest. Возвращает словарь с перемещениями."""
    moved_q, moved_dest, errors = [], [], []
    for e in plan:
        if e.action == "KEEP":
            continue
        try:
            rel = os.path.relpath(e.fi.path, root)
            if e.action == "DELETE":
                dst = _unique(os.path.join(quarantine_dir, rel))
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                shutil.move(e.fi.path, dst)
                moved_q.append((e.fi.path, dst))
            elif e.action == "MOVE":
                if not e.dest:
                    errors.append((e.fi.path, "не указана папка назначения"))
                    continue
                dst = _unique(os.path.join(e.dest, rel))
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                shutil.move(e.fi.path, dst)
                moved_dest.append((e.fi.path, dst))
        except Exception as ex:
            errors.append((e.fi.path, str(ex)))
    return {"quarantine": moved_q, "moved": moved_dest, "errors": errors}


def restore(moved):
    restored = []
    for src, dst in moved:
        if os.path.exists(dst) and not os.path.exists(src):
            os.makedirs(os.path.dirname(src), exist_ok=True)
            shutil.move(dst, src)
            restored.append(src)
    return restored