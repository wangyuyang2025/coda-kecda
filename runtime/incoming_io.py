"""Local file primitives for the incoming Rattle module. No database writes."""
import base64
import datetime as dt
import struct
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import threading
import subprocess
import tempfile
from uuid import uuid4


def encode(obj):
    return json.dumps(obj, separators=(',', ':'), ensure_ascii=False)


def child(base, *paths):
    for value in paths:
        if not value or Path(value).is_absolute() or '..' in Path(value).parts or '\0' in value:
            raise ValueError
        for part in Path(value).parts:
            base = base / part
            if base.is_symlink():
                raise ValueError
    return base


def part(value):
    if not value or value in ('.','..') or '/' in value or any(ord(c)<32 for c in value):
        raise ValueError
    return value


def digest(path, advance=None):
    with path.open('rb') as file:
        if advance is None:
            return hashlib.file_digest(file, 'sha256').hexdigest()
        checksum=hashlib.sha256()
        while chunk:=file.read(1024*1024):
            checksum.update(chunk)
            advance(len(chunk))
        return checksum.hexdigest()


def exif_time(path: Path) -> dt.datetime | None:
    try:
        with open(path, "rb") as f:
            raw = f.read(512 * 1024)
    except OSError:
        return None
    base = None
    if raw[:2] == b"\xff\xd8":
        i = 2
        while i + 4 < len(raw) and raw[i] == 0xFF:
            marker, size = raw[i + 1], struct.unpack(">H", raw[i + 2:i + 4])[0]
            if marker == 0xE1 and raw[i + 4:i + 10] == b"Exif\x00\x00":
                base = i + 10
                break
            i += 2 + size
    elif raw[:4] in (b"II*\x00", b"MM\x00*"):
        base = 0
    if base is None:
        return None
    tiff = raw[base:]
    if len(tiff) < 8:
        return None
    e = "<" if tiff[:2] == b"II" else ">"

    def ifd(off):
        out = {}
        if off + 2 > len(tiff):
            return out
        n = struct.unpack(e + "H", tiff[off:off + 2])[0]
        for k in range(n):
            p = off + 2 + 12 * k
            if p + 12 > len(tiff):
                break
            tag, typ, cnt = struct.unpack(e + "HHI", tiff[p:p + 8])
            val = tiff[p + 8:p + 12]
            if typ == 2:
                o = struct.unpack(e + "I", val)[0] if cnt > 4 else None
                out[tag] = (tiff[o:o + cnt] if o is not None else val[:cnt]).split(b"\x00")[0].decode("ascii", "ignore")
            elif typ == 4:
                out[tag] = struct.unpack(e + "I", val)[0]
        return out
    try:
        first = ifd(struct.unpack(e + "I", tiff[4:8])[0])
        sub = ifd(first[0x8769]) if 0x8769 in first else {}
        text = sub.get(0x9003) or sub.get(0x9004) or first.get(0x0132)
        return dt.datetime.strptime(text.strip(), "%Y:%m:%d %H:%M:%S") if text else None
    except Exception:  # noqa: BLE001
        return None


def sony_xml_time(path: Path) -> dt.datetime | None:
    xml = path.with_name(path.stem + "M01.XML")
    if not xml.is_file():
        xml = path.with_name(path.stem + "M01.xml")
    if xml.is_symlink() or not xml.is_file() or xml.stat().st_size > 2**20:
        return None
    try:
        m = re.search(r'CreationDate\s+value="(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)', xml.read_text(errors="ignore"))
    except OSError:
        return None
    return dt.datetime.fromisoformat(m[1]) if m else None


def register(db, root):
    root = Path(root).resolve()
    volumes = Path(os.getenv('LESSONS_VOLUMES_ROOT') or '/Volumes').resolve()
    def primitive(name, count):
        def wrap(func):
            def call(*args):
                try:
                    return func(*args)
                except (TypeError,ValueError,OSError,subprocess.SubprocessError,KeyError):
                    return None
            db.create_function('inc_' + name, count, call)
            return func
        return wrap

    def media(sha, ext):
        if not re.fullmatch('[0-9a-f]{64}',sha) or not re.fullmatch('[a-z0-9]{1,6}',ext):
            raise ValueError
        return child(Path(os.environ['CODA_MEDIA']),sha[:2],sha+'.'+ext) if 'CODA_MEDIA' in os.environ else child(root,'media',sha[:2],sha+'.'+ext)

    @primitive('preview',1)
    def preview(sha):
        if not re.fullmatch('[0-9a-f]{64}',sha):
            return 0
        path = child(Path(os.environ['CODA_PREVIEWS']),sha[:2],sha+'.mp4') if 'CODA_PREVIEWS' in os.environ else child(root,'previews',sha[:2],sha+'.mp4')
        return int(path.is_file() and path.stat().st_size > 0)

    @primitive('media',2)
    def existing(sha,ext):
        p = media(sha,ext)
        return str(p) if p.is_file() else None

    def store(path,ext,want='',advance=None):
        size = path.stat().st_size
        stamp = path.stat().st_mtime_ns
        if not 0 < size <= 2**31:
            raise ValueError
        sha = digest(path,advance)
        if want and sha != want.lower():
            raise ValueError
        p = media(sha,ext)
        if not p.exists():
            p.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
            p.parent.chmod(0o700)
            if shutil.disk_usage(root).free < size + (0 if os.getenv('LESSONS_TEST') else 2**31):
                raise OSError
            with tempfile.TemporaryDirectory(dir=p.parent) as tmp:
                copy = Path(tmp)/'part'
                shutil.copyfile(path,copy)
                copy.chmod(0o444)
                if digest(copy)!=sha or (size,stamp)!=(path.stat().st_size,path.stat().st_mtime_ns):
                    raise ValueError
                with copy.open('rb') as fd:
                    os.fsync(fd.fileno())
                os.link(copy,p)
        if not p.is_file() or digest(p)!=sha:
            raise ValueError
        return dict(sha=sha,size=size,ext=ext,path=str(p))

    @primitive('upload',3)
    def upload(filename,ext,want):
        p=child(root,'.uploads',part(filename))
        info=store(p,ext,want)
        if ext=='txt':
            with p.open(encoding='utf8',errors='ignore') as f:
                info['text']=f.read(4000)
        return encode(info)

    @primitive('jpeg',1)
    def jpeg(data):
        raw=base64.b64decode(data,validate=True)
        if not raw.startswith(b'\xff\xd8') or not 4<=len(raw)<=15*1024*1024:
            raise ValueError
        with tempfile.NamedTemporaryFile(dir=root) as f:
            f.write(raw)
            f.flush()
            return encode(store(Path(f.name),'jpg'))

    @primitive('tool',0)
    def tool():
        return shutil.which('ffmpeg')

    @primitive('edit',6)
    def edit(sha,ext,kind,rotation,start,end):
        source=media(sha,ext)
        video=kind=='video'
        dest_ext='mov' if video else 'jpg'
        cmd=[tool(),'-nostdin','-v','error','-protocol_whitelist','file','-i',str(source)]
        if video:
            if shutil.which('ffprobe'):
                probe=subprocess.run(['ffprobe','-v','error','-protocol_whitelist','file','-show_entries','format=duration',
                                     '-of','default=nw=1:nk=1',str(source)],capture_output=True,check=True,timeout=60)
                length=float(probe.stdout)
            else:
                probe=subprocess.run([tool(),'-nostdin','-hide_banner','-protocol_whitelist','file','-i',str(source)],
                                     capture_output=True,timeout=60)
                m=re.search(rb'Duration: (\d+):(\d+):([\d.]+)',probe.stderr)
                if not m: raise ValueError
                length=int(m[1])*3600+int(m[2])*60+float(m[3])
            if start >= length or (end is not None and end>length+0.5):
                raise ValueError
        if rotation:
            cmd += ['-vf',{90:'transpose=1',180:'hflip,vflip',270:'transpose=2'}[rotation]]
        if video:
            cmd += ['-ss',str(float(start))]
            if end is not None:
                cmd += ['-to',str(float(end))]
        else:
            cmd += ['-frames:v','1']
        with tempfile.TemporaryDirectory(dir=root) as tmp:
            dest=Path(tmp)/('edit.'+dest_ext)
            subprocess.run(cmd+[str(dest)],capture_output=True,check=True,timeout=600)
            return encode(store(dest,dest_ext))

    folders=('DCIM','PRIVATE/M4ROOT/CLIP','PRIVATE/AVCHD')
    @primitive('volumes',0)
    def volume_list():
        if not volumes.is_dir():
            return '[]'
        return encode(sorted(p.name for p in volumes.iterdir() if p.is_dir() and not p.is_symlink()
            and any((p/f).is_dir() for f in folders)))

    def camera(vol,rel):
        base=child(volumes,part(vol))
        file=child(base,rel)
        if not file.is_file() or not any(file.is_relative_to(base/f) for f in (*folders,'PRIVATE/M4ROOT/THMBNL')):
            raise ValueError
        if file.suffix.lower()[1:] not in ('jpg','jpeg','heic','heif','arw','hif','mp4','mov','mts','m4v','thm'):
            raise ValueError
        return file

    @primitive('camera',2)
    def inspect(vol,rel):
        p=camera(vol,rel)
        st=p.stat()
        key=hashlib.sha1(f'{p.name}|{st.st_size}|{int(st.st_mtime)}'.encode()).hexdigest()[:16]
        video=p.suffix.lower() in ('.mov','.mp4','.m4v','.mts')
        origin=sony_xml_time(p) if video else exif_time(p)
        thumb=rel if p.suffix.lower() in ('.jpg','.jpeg') else None
        if video:
            small='PRIVATE/M4ROOT/THMBNL/'+p.stem+'T01.JPG'
            if child(volumes,vol,small).is_file():
                thumb=small
        return encode(dict(path=rel,name=p.name,size=st.st_size,key=key,mtime=int(st.st_mtime),
                           capture=origin.isoformat() if origin else None,thumb=thumb,ext=p.suffix[1:].lower()))

    @primitive('files',1)
    def files(vol):
        base=child(volumes,part(vol))
        if vol not in json.loads(volume_list()):
            raise ValueError
        result=[]
        for folder in folders:
            sub=child(base,folder)
            if sub.is_dir():
                for file in sorted(sub.rglob('*')):
                    if file.name.startswith('.') or file.is_symlink() or not file.is_file():
                        continue
                    try:
                        result.append(json.loads(inspect(vol,str(file.relative_to(base)))))
                    except ValueError:
                        continue
        return encode(result)

    @primitive('copy',2)
    def copy(vol,rel):
        p=camera(vol,rel)
        return encode(store(p,p.suffix[1:].lower()))

    def archive_path(raw):
        parts=Path(raw).parts
        if len(parts)<4 or parts[-4]!='archive' or parts[-2]!='课堂记录':
            raise ValueError
        return child(root,*parts[-4:])

    @primitive('archive',1)
    def archive(raw):
        p=archive_path(raw)
        return str(p) if p.is_dir() else None

    moves=[]
    def aside(p,label):
        if p.exists():
            if not p.is_dir():
                raise ValueError
            old=p.with_name(p.name+'（'+label+' '+uuid4().hex+'）')
            p.rename(old)
            moves.append((p,old))

    @primitive('move',5)
    def move(previous,person,label,text,files):
        target=child(root,'archive',part(person),'课堂记录',part(label))
        if previous and archive(previous):
            aside(archive_path(previous),'已撤销' if files is None else '旧版')
        if files is not None:
            target.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
            aside(target,'旧版')
            staging=target.with_name(target.name+'.building-'+uuid4().hex)
            staging.mkdir(mode=0o700)
            if text.strip():
                (staging/'上课内容.txt').write_text(text.strip()+'\n')
            for item in json.loads(files):
                p=media(item['sha256'],item['ext'])
                dst=child(staging,part(item['name']))
                shutil.copyfile(p,dst)
                if digest(dst)!=item['sha256']:
                    raise ValueError
            staging.rename(target)
            moves.append((None,target))
        return str(target)

    @primitive('moved',0)
    def moved():
        return next((str(new) for old,new in moves if old is not None),None)

    @primitive('finish',1)
    def finish(commit):
        if int(commit) == 0:
            for original,path in reversed(moves):
                path.rename(original or path.with_name(path.name+'（未提交 '+uuid4().hex+'）'))
        moves.clear()
        if pending:
            task,status=pending.pop()
            if int(commit):
                with lock:
                    progress.update(status)
                task.start()
        return 1
    # The foreground connection never waits for a file copy. A job starts
    # after COMMIT, and its own connection holds a transaction only to apply
    # the bound per-file result. All domain statements are supplied by Rattle.
    database=Path(db.execute('PRAGMA database_list').fetchone()[2]).resolve()
    lock=threading.Lock()
    pending=[]
    progress={}

    @primitive('progress',0)
    def progress_read():
        with lock:
            return encode(progress) if progress else None

    def worker(plan,initial,sql,finalize):
        with lock:
            progress.update(initial)
        writer=None
        try:
            writer=sqlite3.connect(database.as_uri()+'?mode=rw',uri=True,timeout=5,isolation_level=None)
            writer.execute('PRAGMA trusted_schema=OFF')
            writer.execute('PRAGMA foreign_keys=ON')
            writer.execute('CREATE TEMP TABLE inc_copy(id,people,shot,meta,info,kind,src,at)')
            statements=sql.split(';')
            for entry in plan:
                meta=entry['meta']
                with lock:
                    progress['current']=meta['name']
                def advance(n):
                    with lock:
                        progress['done']=min(progress['total'],progress['done']+n)
                try:
                    p=camera(entry['vol'],meta['path'])
                    if json.loads(inspect(entry['vol'],meta['path']))!=meta:
                        raise ValueError
                    info=store(p,meta['ext'],advance=advance)
                    if json.loads(inspect(entry['vol'],meta['path']))!=meta:
                        raise ValueError
                    writer.execute('BEGIN IMMEDIATE')
                    writer.execute(statements[0],(encode(entry),encode(info)))
                    for step in statements[1:]:
                        result=writer.execute(step).fetchone()
                        if result and result[0]:
                            raise RuntimeError(result[0])
                    writer.commit()
                    with lock:
                        progress['copied']+=1
                except (ValueError,TypeError,OSError,sqlite3.Error,RuntimeError) as exc:
                    writer.rollback()
                    reason=str(exc) if isinstance(exc,RuntimeError) else '复制或登记失败，请检查原件并重试'
                    with lock:
                        progress['errors'].append(meta['name']+'：'+reason)
        except (sqlite3.Error,ValueError,OSError,TypeError,KeyError):
            with lock:
                progress['errors'].append('导入中断，请重新扫描')
        finally:
            # Keep running true until the receipt has been persisted so the
            # next batch cannot overtake the previous batch's final INSERT.
            with lock:
                final=dict(progress,running=False,current='')
            if writer is not None:
                try:
                    writer.rollback()
                    writer.execute(finalize,(encode(final),))
                except sqlite3.Error:
                    final['errors'].append('导入回执未保存，请核对收件箱')
                finally:
                    writer.close()
            with lock:
                progress.update(final)

    @primitive('enqueue',4)
    def enqueue(plan,initial,sql,finalize):
        items=json.loads(plan)
        status=json.loads(initial)
        if shutil.disk_usage(root).free < status['total'] + (0 if os.getenv('LESSONS_TEST') else 2**31):
            return 0
        with lock:
            if pending or progress.get('running'):
                return 0
            pending.append((threading.Thread(target=worker,args=(items,status,sql,finalize),
                                            name='media-copy',daemon=True),status))
            return 1
