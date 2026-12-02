import base64
import json
import os
import posixpath
import re
import signal
import stat
import subprocess
import sys
from contextlib import contextmanager
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from xml.etree.ElementTree import Element
from zipfile import ZipFile

from defusedxml.ElementTree import iterparse


SKILLS = Path('/opt/cloudpivot/skills')
MAX_TRANSFER = 32 * 1024 * 1024
MAX_FILE = 25 * 1024 * 1024
NAME = re.compile(r'[1-9][0-9]*(?:\.[a-z0-9]+)?')
MAIN_NS = '{http://schemas.openxmlformats.org/spreadsheetml/2006/main}'
REL_NS = '{http://schemas.openxmlformats.org/officeDocument/2006/relationships}'


@contextmanager
def measured(timings: dict, phase: str):
    started = monotonic()
    try:
        yield
    finally:
        timings[phase] = timings.get(phase, 0) + monotonic() - started


def _job_environment(work: str) -> None:
    # Each runner process serves one request. Office converters and scripts can use a private home.
    os.environ.update(HOME=work, TMPDIR=work, XDG_CACHE_HOME=work, XDG_CONFIG_HOME=work)


def _formula_cells(path: Path):
    from defusedxml.ElementTree import fromstring

    with ZipFile(path) as archive:
        if sum(entry.file_size for entry in archive.infolist()) > 64 * 1024 * 1024:
            raise ValueError('Workbook exceeds uncompressed size limit')
        book = fromstring(archive.read('xl/workbook.xml'))
        relationships = fromstring(archive.read('xl/_rels/workbook.xml.rels'))
        targets = {item.attrib['Id']: item.attrib['Target'] for item in relationships
                   if item.attrib['Type'].endswith('/worksheet') and item.get('TargetMode') != 'External'}
        for sheet in book.iter(f'{MAIN_NS}sheet'):
            part = targets.get(sheet.attrib[f'{REL_NS}id'])
            if part is None:
                continue
            member = part.lstrip('/') if part.startswith('/') else posixpath.normpath(f'xl/{part}')
            with archive.open(member) as source:
                cell: Element
                for _, cell in iterparse(source, events=('end',)):
                    if cell.tag == f'{MAIN_NS}c':
                        if cell.find(f'{MAIN_NS}f') is not None:
                            value = cell.find(f'{MAIN_NS}v')
                            cached = value is not None and (value.text is not None or cell.get('t') == 'str')
                            yield f"{sheet.attrib['name']}!{cell.attrib['r']}", cached and cell.get('t') != 'e'
                        cell.clear()
                    elif cell.tag == f'{MAIN_NS}row':
                        cell.clear()


def _recalculate(path: Path, seconds: int) -> dict:
    report = {}
    if seconds > 1:
        try:
            process = subprocess.run(
                [sys.executable, '-I', __file__, 'recalculate', str(path), str(seconds)],
                capture_output=True, timeout=seconds, check=True,
            )
            report = json.loads(process.stdout)
        except (subprocess.SubprocessError, ValueError):
            pass
    succeeded = report.get('status') in ('success', 'errors_found')
    issues = [*report.get('error_summary', {}).values()]
    if report.get('not_computed'):
        issues.append(report['not_computed'])
    flagged = {location for issue in issues for location in issue['locations']}
    locations = [cell for cell, cached in _formula_cells(path) if not succeeded or not cached or cell in flagged]
    return {
        'status': 'unverified' if locations else 'verified', 'unverified_cells': locations,
    }


def _read_regular(path: Path, limit: int) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= limit:
            raise ValueError('Invalid output size or type')
        return stream.read(limit + 1)


def render(request: dict, timeout: int, timings: dict) -> dict:
    extension = request['extension']
    view = request['view']
    allowed = {'.docx': ('page',), '.pptx': ('page',), '.xlsx': ('chart', 'print')}
    if view not in allowed.get(extension, ()):
        raise ValueError('Invalid render format')
    with TemporaryDirectory(prefix='document-render-', dir='/tmp') as work:
        _job_environment(work)
        source = Path(work) / f'document{extension}'
        target = Path(work) / ('preview.png' if view == 'chart' else 'preview.pdf')
        with measured(timings, 'input_files'):
            data = base64.b64decode(request['data'], validate=True)
            if not 0 < len(data) <= MAX_FILE:
                raise ValueError('Invalid render input size')
            source.write_bytes(data)
        with measured(timings, 'container_validation'), ZipFile(source) as archive:
            if sum(entry.file_size for entry in archive.infolist()) > 64 * 1024 * 1024:
                raise ValueError('Office document exceeds uncompressed size limit')
        with measured(timings, 'render'):
            process = subprocess.run([
                '/usr/bin/python3', str(Path(__file__).with_name('render.py')), str(source), str(target),
                view, str(int(request['sheet'])), str(int(request['page'])),
            ], capture_output=True, check=True, timeout=timeout - 2)
        reply = json.loads(process.stdout)
        if not reply.get('missing'):
            with measured(timings, 'output_files'):
                reply['data'] = base64.b64encode(_read_regular(target, MAX_FILE)).decode('ascii')
        return reply


def execute(request: dict, timings: dict) -> dict:
    # Leave time to emit the result and let the host clean up the container.
    deadline = monotonic() + request['timeout'] - 2
    with TemporaryDirectory(prefix='document-', dir='/tmp') as work:
        _job_environment(work)
        root = Path(work)
        inputs = root / 'inputs'
        outputs = root / 'outputs'
        inputs.mkdir()
        outputs.mkdir()
        with measured(timings, 'input_files'):
            for entry in request['inputs']:
                if not NAME.fullmatch(entry['name']):
                    raise ValueError('Invalid input name')
                path = inputs / entry['name']
                path.write_bytes(base64.b64decode(entry['data'], validate=True))
                path.chmod(0o400)
        executable, suffix = {'python': (sys.executable, 'py'), 'javascript': ('node', 'js')}[request['language']]
        script = root / f'task.{suffix}'
        script.write_text(request['script'], encoding='utf-8')
        with measured(timings, 'script'):
            process = subprocess.Popen([executable, script], cwd=root, stdin=subprocess.DEVNULL,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            try:
                if process.wait(timeout=max(1, deadline - monotonic())):
                    raise ValueError('Script failed')
            finally:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait()

        result = {}
        remaining = MAX_TRANSFER
        for name in request['outputs']:
            if not NAME.fullmatch(name) or outputs.is_symlink():
                raise ValueError('Invalid output path')
            path = outputs / name
            with measured(timings, 'output_files'):
                data = _read_regular(path, min(remaining, MAX_FILE))
            item = {}
            if path.suffix == '.xlsx':
                candidate = root / f'checked-{name}'
                with candidate.open('xb') as copy:
                    copy.write(data)
                with measured(timings, 'container_validation'):
                    item['formulas'] = _recalculate(candidate, int(deadline - monotonic()))
                with measured(timings, 'output_files'):
                    data = _read_regular(candidate, min(remaining, MAX_FILE))
            if not 0 < len(data) <= min(remaining, MAX_FILE):
                raise ValueError('Invalid output size')
            remaining -= len(data)
            with measured(timings, 'output_files'):
                item['data'] = base64.b64encode(data).decode('ascii')
            result[name] = item
        return {'outputs': result}


if __name__ == '__main__':
    try:
        if len(sys.argv) == 4 and sys.argv[1] == 'recalculate':
            sys.path.insert(0, str(SKILLS / 'xlsx/scripts'))
            recalc = import_module('recalc')
            # The upstream CLI shows only a sample. Delivery needs every affected cell.
            setattr(recalc, 'MAX_LOCATIONS', sys.maxsize)
            reply = recalc.recalc(sys.argv[2], timeout=int(sys.argv[3]))
        else:
            timings: dict[str, float] = {}
            framed = sys.argv[1:] == ['framed']
            if framed:
                print('CLOUDPIVOT_DOCUMENT_READY', flush=True)
            with measured(timings, 'input_receive'):
                request = json.load(sys.stdin)
            if 'render' in request:
                reply = render(request['render'], request['timeout'], timings)
            else:
                reply = execute(request, timings)
            if framed:
                reply['timings'] = timings
                print('CLOUDPIVOT_DOCUMENT_OUTPUT', flush=True)
        json.dump(reply, sys.stdout)
    except subprocess.TimeoutExpired:
        sys.exit(124)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        sys.exit(1)
