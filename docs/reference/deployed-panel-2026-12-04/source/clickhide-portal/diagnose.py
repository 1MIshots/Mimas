"""Read-only readiness diagnostics using the running service's exact Python and environment.

Only structured diagnostics are printed. Vendor stdout/stderr, environment values,
request headers and exception payloads are deliberately not forwarded.
"""
import asyncio
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import traceback
import urllib.error
import urllib.request

MARKER = 'CLICKHIDE_DIAGNOSTIC:'
PORTAL_FILE = '/opt/clickhide-portal/clickhide_portal.py'


def identifier(value):
    return str(value) if value and re.fullmatch(r'[A-Za-z_][A-Za-z_0-9.]{0,150}', str(value)) else None


def failure_info(error):
    """Report code locations and missing identifiers, never arbitrary exception values."""
    frames = traceback.extract_tb(error.__traceback__)
    result = {'ok': False, 'error': type(error).__name__,
              'frames': [{'file': row.filename, 'line': row.lineno, 'function': row.name}
                         for row in frames[-10:]]}
    if isinstance(error, ImportError):
        result['module'] = identifier(getattr(error, 'name', None))
        missing = re.search(r"cannot import name ['\"]([A-Za-z_][A-Za-z_0-9]*)['\"]", str(error))
        if missing:
            result['missing_name'] = missing[1]
    if isinstance(error, AttributeError):
        result['missing_attribute'] = identifier(getattr(error, 'name', None))
    if isinstance(error, SyntaxError):
        result['syntax_file'] = error.filename
        result['syntax_line'] = error.lineno
    if isinstance(error, RuntimeError):
        result['event_loop_related'] = any(word in str(error).lower() for word in ('event loop', 'asyncio.run', 'coroutine'))
    return result


def probe(portal_file=PORTAL_FILE, check_runtime=False):
    path = Path(portal_file)
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(path.parent))
    try:
        if check_runtime:
            # The installer also needs the ASGI server in the selected interpreter.
            import uvicorn
        spec = importlib.util.spec_from_file_location('clickhide_diagnostic_adapter', path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        website = module.load_website()
        missing = [name for name in module.REQUIRED if not callable(getattr(website, name, None))]
        return {'ok': not missing, 'import_ok': True, 'missing_functions': missing,
                'website': str(getattr(website, '__file__', '')), 'python': sys.executable}
    except BaseException as error:
        return failure_info(error)


def worker(mode, portal_file=PORTAL_FILE, check_runtime=False):
    if mode == 'async':
        async def inside_loop():
            return probe(portal_file, check_runtime)
        result = asyncio.run(inside_loop())
    else:
        result = probe(portal_file, check_runtime)
    print(MARKER + json.dumps(result, ensure_ascii=True), flush=True)


def health():
    try:
        with urllib.request.urlopen('http://REDACTED_CONFIG_VALUE:8936/api/clickhide/v1/health', timeout=5) as response:
            data = json.loads(response.read(8192))
            return f'HTTP {response.status}, ok={data.get("ok") is True}'
    except urllib.error.HTTPError as error:
        return f'HTTP {error.code}'
    except Exception as error:
        return type(error).__name__


def run_worker(executable, environment, cwd, mode, portal_file=None, check_runtime=False):
    command = [executable, str(Path(__file__).resolve()), '--worker', mode]
    if portal_file is not None:
        command += ['--portal-file', str(portal_file)]
    if check_runtime:
        command.append('--check-runtime')
    try:
        result = subprocess.run(command,
                                cwd=cwd, env=environment, capture_output=True, text=True,
                                encoding='utf-8', errors='replace', timeout=35)
    except subprocess.TimeoutExpired:
        return {'ok': False, 'error': 'ImportTimeout'}
    except OSError as error:
        return failure_info(error)
    for line in reversed(result.stdout.splitlines()):
        if line.startswith(MARKER):
            try:
                return json.loads(line[len(MARKER):])
            except ValueError:
                break
    return {'ok': False, 'error': 'WorkerExited', 'exit_code': result.returncode}


def report(label, result):
    print(label + ':')
    print(json.dumps(result, ensure_ascii=False, indent=2))


def main():
    if sys.platform != 'linux':
        raise RuntimeError('Запустите на Linux-сервере панели')
    pid = subprocess.check_output(['systemctl', 'show', 'clickhide-portal.service',
                                   '--property=MainPID', '--value'], text=True).strip()
    if not pid.isdigit() or int(pid) <= 0:
        raise RuntimeError('У сервиса нет запущенного процесса. Пришлите systemctl status clickhide-portal --no-pager')
    process = Path('/proc') / pid
    command = (process / 'cmdline').read_bytes().split(b'\0')
    executable = os.fsdecode(command[0])
    if not Path(executable).is_file():
        executable = os.readlink(process / 'exe')
    environment = {}
    for item in (process / 'environ').read_bytes().split(b'\0'):
        if b'=' in item:
            key, value = item.split(b'=', 1)
            environment[os.fsdecode(key)] = os.fsdecode(value)
    environment['PYTHONDONTWRITEBYTECODE'] = '1'
    environment['PYTHONUNBUFFERED'] = '1'
    cwd = os.readlink(process / 'cwd')
    website = environment.get('CLICKHIDE_WEBSITE_PATH', 'REDACTED_CONFIG_VALUE')
    print('Сервис: clickhide-portal.service, PID:', pid)
    print('Python:', executable)
    print('Рабочая папка:', cwd)
    print('Файл сайта:', website, '| существует:', Path(website).is_file())
    print('Готовность:', health())
    asynchronous = run_worker(executable, environment, cwd, 'async')
    report('Загрузка сайта в контексте API', asynchronous)
    if asynchronous.get('event_loop_related'):
        report('Сравнение вне event loop', run_worker(executable, environment, cwd, 'sync'))
    print('Готовность после проверки:', health())


if __name__ == '__main__':
    if len(sys.argv) > 1 and sys.argv[1] == '--worker':
        import argparse
        parser = argparse.ArgumentParser()
        parser.add_argument('--worker', choices=('async', 'sync'), required=True)
        parser.add_argument('--portal-file', default=PORTAL_FILE)
        parser.add_argument('--check-runtime', action='store_true')
        arguments = parser.parse_args()
        worker(arguments.worker, arguments.portal_file, arguments.check_runtime)
    else:
        try:
            main()
        except Exception as error:
            print('Ошибка диагностики:', type(error).__name__)
            if isinstance(error, RuntimeError):
                print(str(error))
            raise SystemExit(1)
