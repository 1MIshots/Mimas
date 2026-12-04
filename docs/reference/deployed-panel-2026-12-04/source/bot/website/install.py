#!/usr/bin/env python3
"""Install the supplied cabinet files with backups; stdlib only."""
import argparse,ast,datetime,os,re,shutil,subprocess,tempfile
from pathlib import Path

def website_units(site):
    units=set()
    for p in Path('/proc').iterdir():
        if not p.name.isdigit():continue
        try:
            command=(p/'cmdline').read_bytes().replace(b'\0',b' ').decode(errors='replace')
            if (p/'cwd').resolve()!=site.resolve():continue
            if not ('gunicorn' in command or 'run.py' in command or 'uvicorn run:app' in command):continue
            for unit in re.findall(r'/([^/\n]+\.service)(?:/|$)',(p/'cgroup').read_text(),re.M):
                if re.fullmatch(r'[A-Za-z0-9_.@:-]+\.service',unit) and not unit.startswith(('user@','session-')):units.add(unit)
        except (OSError,RuntimeError):pass
    return units

def install(site,source):
    files=['run.py','templates/cabinet.html','static/clickhide.png']
    ast.parse((source/'run.py').read_text(encoding='utf-8'))
    if not (site/'run.py').is_file() or not (site/'templates/cabinet.html').is_file():raise RuntimeError('Не найден сайт: '+str(site))
    backup=site/'.clickhide-backups'/datetime.datetime.now().strftime('%Y%m%d-%H%M%S-%f')
    backup.mkdir(parents=True,mode=0o700);os.chmod(backup.parent,0o700)
    changed=[]
    try:
        for name in files:
            dst=site/name;src=source/name
            if not src.is_file():raise RuntimeError('Нет файла в архиве: '+name)
            dst.parent.mkdir(parents=True,exist_ok=True)
            if dst.exists():
                (backup/name).parent.mkdir(parents=True,exist_ok=True);shutil.copy2(dst,backup/name)
            fd,tmp=tempfile.mkstemp(prefix='.clickhide-',dir=dst.parent)
            try:
                with os.fdopen(fd,'wb') as f:f.write(src.read_bytes())
                if dst.exists():
                    st=dst.stat();shutil.copystat(dst,tmp)
                    if hasattr(os,'chown'):os.chown(tmp,st.st_uid,st.st_gid)
                else:os.chmod(tmp,0o644)
                os.replace(tmp,dst);changed.append(name)
            finally:
                if os.path.exists(tmp):os.unlink(tmp)
    except Exception:
        for name in reversed(changed):
            if (backup/name).exists():shutil.copy2(backup/name,site/name)
            else:(site/name).unlink()
        raise
    return backup

def main():
    p=argparse.ArgumentParser();p.add_argument('--site',default='/root/bot/website');p.add_argument('--restart',action='store_true');a=p.parse_args()
    site=Path(a.site);source=Path(__file__).resolve().parent
    units=website_units(site) if Path('/proc').is_dir() else set()
    backup=install(site,source);print('Файлы сайта установлены. Резервная копия:',backup)
    if a.restart and len(units)==1:
        unit=next(iter(units));subprocess.run(['systemctl','restart',unit],check=True);subprocess.run(['systemctl','is-active',unit],check=True);print('Сайт перезапущен:',unit)
    elif a.restart:print('Сервис не определён однозначно. Перезапустите только действующий сервис сайта. Кандидаты:',', '.join(sorted(units)) or 'нет')
    else:print('Перезапустите действующий сервис сайта, чтобы загрузить новый маршрут Windows.')
    print('Windows: /apps/clickhide/windows → https://click.cs2-stats.ru/updates/windows/ClickHide-setup.exe')
if __name__=='__main__':main()
