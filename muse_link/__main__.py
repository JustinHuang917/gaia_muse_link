import argparse
import asyncio
import json
import logging
import os
import sys
import time
from pathlib import Path
from .config import Config
from .store import Store
from .contracts import loads, digest, ToolError
from .catalog import Catalog, NAMES
from . import workflows


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description='Muse tool executor and worker queue')
    parser.add_argument('--env-file', default='.env', help='default: current working directory/.env')
    sub = parser.add_subparsers(dest='command', required=True)
    for name in ('run', 'pending', 'claim', 'health', 'doctor', 'service-file'):
        sub.add_parser(name)
    for name in ('heartbeat', 'complete', 'fail'):
        p = sub.add_parser(name)
        p.add_argument('--claim-file', required=True)
        if name in ('complete', 'fail'):
            p.add_argument('--result-file', required=True,
                           help='Tool-specific structured result, or {code,message} for fail')
    p = sub.add_parser('resolve')
    p.add_argument('job')
    p.add_argument('--acknowledge-side-effects', action='store_true', required=True)
    p = sub.add_parser('tools')
    tools_options = p.add_mutually_exclusive_group()
    tools_options.add_argument('--all', action='store_true', help='Inspect bundled definitions without enabling or connecting')
    tools_options.add_argument('--enable', nargs='*', help='Explicitly enable verified tools; stop Connector first')
    p = sub.add_parser('pair', help='Exchange a one-time Admin code; reads code only from stdin')
    p.add_argument('--server', required=True)
    p.add_argument('--tenant', required=True)
    p.add_argument('--executor', required=True)
    p.add_argument('--replace', action='store_true')
    p = sub.add_parser('network-check', help='Check TLS and enrollment routing without credentials or pairing')
    p.add_argument('--server', required=True)
    args = parser.parse_args()
    try:
        if args.command == 'network-check':
            from .setup import check_network
            print(json.dumps(check_network(args.server)))
            return
        if args.command == 'tools' and args.all:
            print(json.dumps(Catalog(NAMES).directory, ensure_ascii=False))
            return
        if args.command == 'service-file':
            from .service import unit
            print(unit(args.env_file), end='')
            return
        if args.command == 'pair':
            from .setup import pair
            if sys.stdin.isatty():
                import getpass
                code = getpass.getpass('一次性配对码（不回显）：')
            else:
                code = sys.stdin.read(129)
            if len(code) > 128:
                raise ToolError('INVALID_CODE', 'Pairing code is oversized')
            print(json.dumps(pair(args.env_file, args.server, args.tenant, args.executor, code, args.replace), ensure_ascii=False))
            return
        if args.command == 'tools' and args.enable is not None:
            from .setup import enable_tools
            print(json.dumps(enable_tools(args.env_file, args.enable)))
            return
        cfg = Config.load(args.env_file)
        if args.command == 'doctor':
            from .setup import doctor
            if os.stat(args.env_file).st_mode & 0o077:
                raise ToolError('CONFIG_PERMISSIONS', 'Run chmod 600 on the configuration file')
            print(json.dumps(doctor(cfg), ensure_ascii=False))
            return
        store = Store(cfg.state, cfg.lease)
        store.bind(cfg.tenant, cfg.executor, cfg.kind)
        if args.command == 'run':
            from .connector import Connector
            logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
            with store.driver():
                asyncio.run(Connector(cfg, store).run())
            return
        if args.command == 'claim':
            print(json.dumps(store.claim(), ensure_ascii=False))
        elif args.command in ('complete', 'fail', 'heartbeat'):
            claim = loads(Path(args.claim_file).read_text())
            result = None
            if args.command != 'heartbeat':
                payload = loads(Path(args.result_file).read_text())
                job = store.owned(claim['job'], claim['claim'])
                worker_digest = digest({'command': args.command, 'payload': payload})
                if job['status'] != 'running':
                    if job.get('result', {}).get('worker_digest') != worker_digest:
                        raise ToolError('OUTPUT_INVALID', 'Cannot change an already submitted result')
                    print('{"ok": true}')
                    return
                definition = Catalog((job['task']['tool_name'],)).tools[job['task']['tool_name']]
                if definition != job['definition']:
                    raise ToolError('CONTRACT_UNAVAILABLE', 'Pinned handler contract is no longer installed')
                if args.command == 'complete':
                    result = workflows.complete(job, payload, definition, cfg.state / 'jobs' / job['id'])
                else:
                    codes = ('WORKER_FAILED', 'CAPABILITY_UNAVAILABLE', 'INPUT_UNREADABLE', 'UNSUPPORTED_FORMAT')
                    if not isinstance(payload, dict) or set(payload) != {'code', 'message'} or payload['code'] not in codes or not isinstance(payload['message'], str) or not 1 <= len(payload['message']) <= 4096:
                        raise ToolError('OUTPUT_INVALID', 'Failure requires an allowed code and bounded message')
                    result = {'status': 'failed', 'text': '', 'attachments': [], 'error': payload}
                result['worker_digest'] = worker_digest
            store.submit(claim['job'], claim['claim'], result)
            print('{"ok": true}')
        elif args.command == 'resolve':
            store.resolve(args.job)
            print('{"ok": true}')
        elif args.command == 'tools':
            catalog = Catalog(cfg.tools)
            print(json.dumps({'capability_digest': catalog.digest, **catalog.directory}, ensure_ascii=False))
        else:
            state = store.snapshot()
            state['online'] = state['online'] and time.time() - state.get('updated', 0) < 90
            counts = {}
            for j in state['jobs'].values():
                counts[j['status']] = counts.get(j['status'], 0) + 1
            eligible = state['online'] and not (counts.get('running') or counts.get('uncertain'))
            print(json.dumps({'online': state['online'], 'counts': counts,
                              'pending': counts.get('queued', 0) if eligible else 0}))
    except ToolError as exc:
        print(json.dumps({'error': exc.code, 'message': str(exc)}), file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        # Exception strings may include URLs or credentials; never render them.
        print(json.dumps({'error': type(exc).__name__, 'message': 'operation failed; check configuration, claim and local state'}), file=sys.stderr)
        sys.exit(1)


if __name__ == '__main__':
    main()
