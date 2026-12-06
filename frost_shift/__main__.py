import argparse
import sqlite3
import sys

from .demo import run_demo
from .service import Ledger
from .storage import StorageError
from .validation import Rejected, dump, load


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise Rejected(message)


def selection(parser, tick=True):
    parser.add_argument('--scenario', required=True)
    parser.add_argument('--version', type=int)
    if tick:
        parser.add_argument('--tick', type=int)


def main(argv=None):
    ledger = None
    args = None
    request = None
    try:
        parser = Parser(description='冻隙交班簿')
        parser.add_argument('--db', required=True)
        commands = parser.add_subparsers(dest='command', required=True)
        commands.add_parser('init')
        for operation in ('seed', 'step'):
            commands.add_parser(operation).add_argument('--file', required=True)
        for group, operations in {'station': ('step', 'temperature', 'block', 'repair'), 'curtain': ('step',),
                                  'excavation': ('step', 'cut', 'backfill', 'thaw', 'close', 'resume')}.items():
            sub = commands.add_parser(group).add_subparsers(dest='action', required=True)
            for action in operations:
                sub.add_parser(action).add_argument('--file', required=True)
            selection(sub.add_parser('show'))
        selection(commands.add_parser('show'))
        selection(commands.add_parser('audit'), tick=False)
        certify_parser = commands.add_parser('certify', help='签发节流核定单（离线评分）')
        certify_parser.add_argument('--file', required=True)
        certificate_parser = commands.add_parser('certificate', help='查询节流核定单与当前资格')
        certificate_parser.add_argument('--scenario', required=True)
        certificate_parser.add_argument('--key')
        certificate_parser.add_argument('--id')
        commands.add_parser('demo').add_argument('--case', default='all', choices=(
            'all', 'station', 'curtain', 'excavation', 'temperature', 'blockage', 'thaw'))
        args = parser.parse_args(argv)
        ledger = Ledger(args.db)
        code = 0
        if args.command == 'init':
            result = ledger.init()
        elif args.command == 'demo':
            result = run_demo(ledger, args.case)
        elif args.command == 'audit':
            result = ledger.audit(args.scenario, args.version)
            code = 0 if result['ok'] else 5
        elif args.command == 'certify':
            request = load(args.file)
            result = ledger.certify(request)
        elif args.command == 'certificate':
            result = ledger.certificate(args.scenario, args.key, args.id)
        elif hasattr(args, 'file'):
            request = load(args.file)
            action = getattr(args, 'action', None)
            result = ledger.write(f'{args.command} {action}' if action else args.command, request)
        else:
            result = ledger.query(args.scenario, args.version, args.tick,
                                  None if args.command == 'show' else args.command)
    except (ValueError, FileNotFoundError) as error:
        code, result = getattr(error, 'code', 2), {'reason': str(error)}
    except (sqlite3.Error, StorageError, OSError, ArithmeticError, RuntimeError) as error:
        code, result = 4, {'reason': str(error)}
    finally:
        if ledger:
            ledger.close()
    if code:
        result['code'] = code
        if isinstance(request, dict):
            for key in ('scenario', 'key', 'expected_version'):
                if key in request:
                    result[key] = request[key]
    print(dump(result))
    return code


if __name__ == '__main__':
    sys.exit(main())
