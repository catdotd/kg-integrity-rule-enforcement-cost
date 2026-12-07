"""Capture machine and database settings outside the measured query interval."""
import argparse
import getpass
import os
import platform
import plistlib
import subprocess
from pathlib import Path
from urllib.parse import urlsplit

from ..integrity import save_checkpoint
from ..runner import utc
from ..workflow import stamp

SETTINGS = ['server.memory.heap.initial_size', 'server.memory.heap.max_size',
            'server.memory.pagecache.size', 'dbms.memory.transaction.total.max']
SETTINGS_QUERY = 'SHOW SETTINGS YIELD name, value WHERE name IN $names RETURN name, value'


def command(args):
    """Return command output when supported; missing tools do not invent hardware values."""
    try:
        return subprocess.check_output(args, stderr=subprocess.DEVNULL, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None


def text_command(args):
    output = command(args)
    return output.decode(errors='replace').strip() if output is not None else None


def machine_snapshot():
    """Collect selected hardware fields without serial numbers or account details."""
    out = {'platform': platform.platform(), 'architecture': platform.machine(),
           'logical_cpu_count': os.cpu_count(), 'processor': platform.processor() or None,
           'physical_ram_bytes': None, 'storage': None, 'power': None,
           'load_average_1_5_15_min': list(os.getloadavg()) if hasattr(os, 'getloadavg') else None}
    if platform.system() == 'Darwin':
        out['processor'] = text_command(['sysctl', '-n', 'machdep.cpu.brand_string']) or out['processor']
        ram = text_command(['sysctl', '-n', 'hw.memsize'])
        out['physical_ram_bytes'] = int(ram) if ram and ram.isdigit() else None
        # Capture storage characteristics for the local system volume, not a remote server.
        disk = command(['diskutil', 'info', '-plist', '/'])
        if disk:
            try:
                info = plistlib.loads(disk)
                out['storage'] = {k: info[k] for k in ('SolidState', 'BusProtocol', 'FilesystemType', 'TotalSize', 'Internal') if k in info}
            except (ValueError, plistlib.InvalidFileException):
                pass
        power = text_command(['pmset', '-g', 'batt'])
        out['power'] = power.splitlines()[0] if power else None
    elif platform.system() == 'Linux':
        try:
            out['physical_ram_bytes'] = os.sysconf('SC_PHYS_PAGES') * os.sysconf('SC_PAGE_SIZE')
            cpu = Path('/proc/cpuinfo').read_text()
            out['processor'] = next((line.split(':', 1)[1].strip() for line in cpu.splitlines()
                                     if line.startswith('model name')), out['processor'])
        except (OSError, ValueError):
            pass
    return out


def capture(session, conditions=None):
    """Record current settings and conditions, not historical conditions of saved runs."""
    from neo4j.exceptions import Neo4jError
    settings = {name: None for name in SETTINGS}
    error = None
    try:
        result = session.run(SETTINGS_QUERY, names=SETTINGS)
        for record in result.data():
            settings[record['name']] = record['value']
        result.consume()
    except Neo4jError as exc:
        error = f'Settings unavailable: {exc.code}'
    return {'captured_utc': utc(), 'machine': machine_snapshot(), 'neo4j_settings': settings,
            'settings_error': error, 'operator_conditions': conditions or None,
            'scope': 'Snapshot at capture time; local client hardware. Power/load snapshots are not continuous thermal or workload monitoring.'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--workspace', default='experiment_workspace')
    parser.add_argument('--uri', default='neo4j://127.0.0.1:7687')
    parser.add_argument('--user', default='neo4j')
    parser.add_argument('--conditions', default=None, help='Record current power, other workloads and storage details if known.')
    args = parser.parse_args()
    if urlsplit(args.uri).username or urlsplit(args.uri).password:
        parser.error('Do not put credentials in a URI.')
    workspace = Path(args.workspace)
    if (workspace / '.running').exists():
        raise RuntimeError('Do not collect environment information during a benchmark.')
    from neo4j import GraphDatabase
    password = os.environ.get('NEO4J_PASSWORD') or getpass.getpass('Neo4j password: ')
    with GraphDatabase.driver(args.uri, auth=(args.user, password)) as driver:
        driver.verify_connectivity()
        with driver.session(database='system') as session:
            evidence = capture(session, args.conditions)
    output = workspace / 'analysis' / f'{stamp()}_environment.json'
    save_checkpoint(output, {'status': 'complete', **evidence})
    print(f'Environment snapshot saved to {output}')
    if evidence['settings_error']:
        print(evidence['settings_error'])


if __name__ == '__main__':
    main()
