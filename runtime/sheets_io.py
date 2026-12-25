"""Pure layout, optical measurements and image codecs. No ledger or DB access."""
from __future__ import annotations
import base64
import hashlib
import json
import math
import zlib
from pathlib import Path
from html import escape as _esc

bad = ValueError

def sniff(raw: bytes) -> Optional[str]:
    """认内容：pdf / jpg / png / heic；认不出 → None。"""
    if raw[:5] == b"%PDF-":
        return "pdf"
    if raw[:3] == b"\xff\xd8\xff":
        return "jpg"
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if raw[4:8] == b"ftyp" and raw[8:12] in (b"heic", b"heix", b"hevc", b"hevx", b"mif1", b"msf1", b"heim", b"heis"):
        return "heic"
    return None


def ext_of_name(name: str) -> str:
    s = Path(name).suffix.lower().lstrip(".")
    return "jpg" if s == "jpeg" else s


def layout(week: str, entries: List[Dict[str, Any]], token: str) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """签课表版式（老课达原样）：按日期分两栏，每行 时间｜学生｜签字｜请假框；1240×1754 页面坐标。"""
    items: List[Dict[str, Any]] = []
    rows: List[Dict[str, Any]] = []

    def T(x, y, t, size):
        items.append({"t": "text", "x": x, "y": y, "s": t, "size": size})

    def R(x, y, w, h):
        items.append({"t": "rect", "x": x, "y": y, "w": w, "h": h})
    order: List[str] = []
    groups: Dict[str, List[Dict[str, Any]]] = {}
    for e in entries:
        if e["date"] not in groups:
            order.append(e["date"])
        groups.setdefault(e["date"], []).append(e)
    columns: List[List[str]] = [[], []]
    weights = [0.0, 0.0]
    for d in sorted(order, key=lambda d: (-len(groups[d]), order.index(d))):
        c = 0 if weights[0] <= weights[1] else 1
        columns[c].append(d)
        weights[c] += len(groups[d]) + 1.4
    rh = min(64, min((1510 - 65 * len(col)) / max(1, sum(len(groups[d]) for d in col)) for col in columns))
    if rh < 38:
        raise bad("本周人数过多，签字空间不足，请分批生成")
    T(465, 80, "每周上课签到表", 28)
    T(410, 108, week + " 起 · 请假请勾选方框", 17)
    T(55, 106, "编号 " + token, 13)
    T(1035, 106, "v0.1", 13)
    for ci, col in enumerate(columns):
        x = 55 + ci * 578
        y = 145.0
        for d in sorted(col):
            day = sorted(groups[d], key=lambda e: (e["time"], e["id"]))
            T(x + 4, y + 24, d[5:] + " " + day[0]["day"], 22)
            y += 33
            bounds = [x, x + 135, x + 245, x + 497, x + 540]
            for j, label in enumerate(["时间", "学生", "签字", "请假"]):
                T(bounds[j] + 4, y + 20, label, 17)
            R(x, y, 540, 28)
            y += 28
            for e in day:
                R(x, y, 540, rh)
                for bx in bounds[1:-1]:
                    items.append({"t": "line", "x1": bx, "y1": y, "x2": bx, "y2": y + rh})
                T(x + 4, y + rh / 2 + 6, e["time"], 17)
                T(x + 139, y + rh / 2 + 6, e["name"], min(21, 100 / max(1, len(e["name"]))))
                box = [x + 507, y + rh / 2 - 10, 20, 20]
                R(*box)
                rows.append({"entry": e, "sign": [x + 249, y + 4, 244, rh - 8], "leave": box})
                y += rh
            y += 4
    T(55, 1694, "签字表示已上课；请假勾选方框。空白待确认。请保留四角黑色定位标记。", 16)
    return items, rows


def cells(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out = []
    for r in rows:
        s, l, i = r["sign"], r["leave"], r["entry"]["id"]
        out += [{"id": i + "/sign", "rect": [s[0] + 2, s[1] + 2, s[2] - 4, s[3] - 4], "image": True, "frame": [s[0] - 4, s[1] - 4, s[2] + 8, s[3] + 8]},
                {"id": i + "/leave", "rect": [l[0] + 4, l[1] + 4, l[2] - 8, l[3] - 8], "frame": l, "follow": i + "/sign"},
                {"id": i + "/leaveview", "rect": [l[0] - 3, l[1] - 3, l[2] + 6, l[3] + 6], "image": True, "follow": i + "/leave"}]
    return out


MARKERS = [(34, 34, 24), (1206, 34, 18), (1206, 1720, 21), (34, 1720, 15)]


def render(raw,lang):
    m = json.loads(raw)
    token = m["id"]
    items = m.get("items") or layout(m["week"], m["entries"], token)[0]
    out = []
    for x, y, s in MARKERS:
        out.append('<rect x="%g" y="%g" width="%g" height="%g"/>' % (x - s / 2, y - s / 2, s, s))
    raw = [0xa6, 0x5c] + list(bytes.fromhex(token))
    raw.append((zlib.crc32(bytes(raw)) & 0xffffffff) & 0xff)
    bits = [(b >> i) & 1 for b in raw for i in range(7, -1, -1)]
    for i, b in enumerate(bits):
        if b:
            out.append('<rect x="%g" y="26" width="6" height="20"/>' % (428 + i * 6))
    for it in items:
        t = it.get("t")
        if t == "text":
            out.append('<text x="%g" y="%g" font-size="%g">%s</text>' % (it["x"], it["y"], it.get("size") or 18, _esc(str(it.get("s", "")))))
        elif t == "rect":
            out.append('<rect x="%g" y="%g" width="%g" height="%g"%s/>' % (it["x"], it["y"], it["w"], it["h"], "" if it.get("fill") else ' fill="none" stroke="#000" stroke-width="1"'))
        elif t == "line":
            out.append('<line x1="%g" y1="%g" x2="%g" y2="%g" stroke="#000" stroke-width="1"/>' % (it["x1"], it["y1"], it["x2"], it["y2"]))
    title = _esc(m.get("title") or ("每周上课签到表 " + m.get("week", "")))
    return (('<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><title>%s</title><script>window.CODA_NO_LANG_TOGGLE=1;window.CODA_LANG="@@LANG@@"</script><script src="/assets/i18n.js"></script><style>'
             '@page{size:A4 portrait;margin:0}html,body{margin:0;padding:0;background:#fff}'
             'svg{display:block;width:210mm;height:297mm}svg text{font-family:"PingFang SC","Hiragino Sans GB","Microsoft YaHei","Noto Sans CJK SC","Noto Sans SC",sans-serif;fill:#000}'
             '.tip{font:15px -apple-system,"Microsoft YaHei",sans-serif;padding:12px 16px;background:#fff7e0;border-bottom:1px solid #f0d58a;display:flex;gap:12px;align-items:center}'
             '.tip button{font:inherit;padding:6px 16px;border-radius:8px;border:0;background:#223047;color:#fff;cursor:pointer}'
             '@media print{.tip{display:none}}</style></head><body>'
             '<div class="tip"><span>打印设置：纸张 <b>A4</b>，缩放 <b>实际大小 / 100%%</b>，边距 <b>无</b>。四个角的黑块要完整打出来。</span><button onclick="print()">打印</button></div>'
             '<svg viewBox="0 0 1240 1754" xmlns="http://www.w3.org/2000/svg">%s</svg>'
             '<script>addEventListener("load",()=>setTimeout(()=>print(),400))</script></body></html>') % (title, "".join(out))).replace("@@LANG@@", "en" if lang == "en" else "zh")


def unreliable(rows: List[Dict[str, Any]], shift: Dict[str, Tuple[float, float]]) -> set:
    bad_ = set()
    cols: List[List[Dict[str, Any]]] = []
    for r in rows:
        if cols and abs(cols[-1][-1]["sign"][0] - r["sign"][0]) < 50:
            cols[-1].append(r)
        else:
            cols.append([r])

    def med(v):
        return sorted(v)[len(v) // 2]
    for col in cols:
        edge = set()
        for r in col:
            s = r["sign"]
            dx, dy = shift.get(r["entry"]["id"], (0, 0))
            h = s[3] + 8
            if abs(dy) >= min(24, max(3, int(0.4 * h))) or abs(dx) >= min(24, max(3, int(0.4 * (s[2] + 8)))):
                edge.add(r["entry"]["id"])
        bad_ |= edge
        for k, r in enumerate(col):
            i = r["entry"]["id"]
            h = r["sign"][3] + 8
            dx, dy = shift.get(i, (0, 0))
            near = [shift.get(x["entry"]["id"], (0, 0)) for j, x in enumerate(col) if j != k and abs(j - k) <= 3 and x["entry"]["id"] not in edge]
            if len(near) >= 2 and (abs(dx - med([n[0] for n in near])) > 0.25 * h or abs(dy - med([n[1] for n in near])) > 0.25 * h):
                bad_.add(i)
    return bad_


def _num(v: Any, lo: float, hi: float) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and lo <= v <= hi


def check_result(m: Dict[str, Any], result: Any) -> List[Dict[str, Any]]:
    """浏览器量好的格子：格子要是这张表的，ink 0…1，shift 两个有限数（±200），截图是 PNG data URI。"""
    if not isinstance(result, dict) or not isinstance(result.get("cells"), list):
        raise bad("识别结果不完整，请重新导入")
    want = {c["id"] for c in m["cells"]}
    seen = set()
    for c in result["cells"]:
        if not isinstance(c, dict) or not isinstance(c.get("id"), str) or c["id"] not in want or c["id"] in seen:
            raise bad("识别结果和这张表的格子对不上，请重新导入")
        seen.add(c["id"])
        if "ink" in c and not _num(c["ink"], 0, 1):
            raise bad("识别结果里的笔迹数不对，请重新导入")
        if "shift" in c:
            s = c["shift"]
            if not isinstance(s, (list, tuple)) or len(s) != 2 or not all(_num(x, -200, 200) for x in s):
                raise bad("识别结果里的位移不对，请重新导入")
        if c.get("image") not in (None, ""):
            im = c["image"]
            if not isinstance(im, str) or not im.startswith("data:image/png;base64,"):
                raise bad("识别结果里的截图不对，请重新导入")
            try:
                rawim = base64.b64decode(im.split(",", 1)[1], validate=True)
            except Exception:  # noqa: BLE001
                raise bad("识别结果里的截图不对，请重新导入")
            if rawim[:8] != b"\x89PNG\r\n\x1a\n":
                raise bad("识别结果里的截图不对，请重新导入")
    sign_n = sum(1 for c in result["cells"] if c["id"].endswith("/sign"))
    if sign_n != len(m["rows"]):
        raise bad("识别结果和这张表的格子对不上，请重新导入")
    return result["cells"]



def manifest(week,raw):
    entries=json.loads(raw)
    for row in entries:
        row["id"]=hashlib.sha1("|".join((row["course"],row["name"],row["date"])).encode()).hexdigest()[:12]
    if len({r["id"] for r in entries}) != len(entries):
        return None
    seed=dict(version="0.1",week=week,entries=entries)
    token=hashlib.sha256(json.dumps(seed,ensure_ascii=False,sort_keys=True).encode()).hexdigest()[:10]
    try:
        items,rows=layout(week,entries,token)
    except ValueError:
        return None
    return json.dumps(dict(version="0.1",template="签课表",week=week,entries=entries,id=token,
        filename=f"签课表_{week}_{token}.pdf",width=1240,height=1754,rows=rows,cells=cells(rows),
        items=items,title="每周上课签到表 "+week),ensure_ascii=False,separators=(",",":"))

def optical(raw,result):
    try:
        m=json.loads(raw)
        cl=check_result(m,json.loads(result))
        shift={c["id"][:-5]:tuple(c.get("shift",(0,0))) for c in cl if c["id"].endswith("/sign")}
        return json.dumps(sorted(unreliable(m["rows"],shift)))
    except (ValueError,TypeError,KeyError,AttributeError):
        return None

def describe(name,raw):
    try:
        data=base64.b64decode(raw,validate=True)
        ext=sniff(data)
        if not ext or ext!=ext_of_name(name):
            return None
        return json.dumps(dict(ext=ext,size=len(data)))
    except (TypeError,ValueError):
        return None

def register(db,root):
    db.create_function("sheet_measure",3,measure)
    db.create_function("sheet_layout",2,manifest)
    db.create_function("sheet_html",2,render)
    db.create_function("sheet_optical",2,optical)
    db.create_function("sheet_info",2,describe)
    db.create_function("sheet_page",2,lambda raw,p:hashlib.sha256(base64.b64decode(raw,validate=True)+f"#page{p}".encode()).hexdigest())


def measure(data,ext,layouts):
    """Invoke the configured form reader with isolated input and templates."""
    import os
    import tempfile
    import subprocess
    import re
    tool=os.environ.get("LESSONS_FORM_TOOL")
    if not tool or not Path(tool).is_absolute() or not Path(tool).is_file():
        return None
    if ext not in ("pdf","jpg","png","heic"):
        return None
    with tempfile.TemporaryDirectory() as tmp:
        path=Path(tmp)/("photo."+ext)
        path.write_bytes(base64.b64decode(data,validate=True))
        templates=Path(tmp)/"layouts"
        templates.mkdir()
        for token,layout_data in json.loads(layouts).items():
            if re.fullmatch("[a-f0-9]{10}",token):
                (templates/(token+".json")).write_text(json.dumps(dict(cells=layout_data)))
        def invoke(action,**kw):
            try:
                msg=json.dumps(dict(action=action,data=dict(file=str(path),**kw)))
                r=subprocess.run([tool],input=msg,capture_output=True,text=True,timeout=120,check=True)
                obj=json.loads(r.stdout)
                if isinstance(obj,dict) and not obj.get("error"):
                    return obj
            except (subprocess.SubprocessError,OSError,ValueError):
                pass
            return {}
        pages=invoke("pages").get("pages") if ext=="pdf" else 1
        if type(pages)!=int or not 1<=pages<=40:
            return None
        return json.dumps([invoke("scan",page=i,layouts=str(templates)) for i in range(pages)],
                          ensure_ascii=False,separators=(",",":"))
