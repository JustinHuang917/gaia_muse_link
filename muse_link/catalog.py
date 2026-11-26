from pathlib import Path
from .contracts import ToolError, digest, validate, validator
from .contracts import loads

NAMES = ('assistant_run', 'document_analyze', 'image_analyze', 'document_create')


class Catalog:
    def __init__(self, enabled):
        if len(set(enabled)) != len(enabled) or any(name not in NAMES for name in enabled):
            raise ToolError('TOOL_NOT_FOUND', 'Unknown or duplicated configured tool')
        self.tools = {}
        for name in sorted(enabled):
            entry = loads((Path(__file__).parent / 'schemas' / (name + '.json')).read_text())
            for side in ('input_schema', 'output_schema'):
                validator(entry[side])
            self.tools[name] = entry
        self.directory = {'tools': list(self.tools.values())}
        self.digest = digest(self.directory)

    def check(self, task):
        name = task.get('tool_name')
        if not isinstance(name, str) or name not in self.tools:
            raise ToolError('TOOL_NOT_FOUND', 'Tool is not enabled on this node')
        if task.get('capability_digest') != self.digest or not isinstance(task.get('contract_revision'), int) or isinstance(task['contract_revision'], bool) or task['contract_revision'] < 1:
            raise ToolError('CONTRACT_CHANGED', 'Task must pin this exact directory and revision')
        validate(self.tools[name]['input_schema'], task.get('arguments'))
        # File references are explicitly modeled by our four schemas, never guessed from strings.
        args = task['arguments']
        if name == 'document_create':
            filename = args['filename']
            expected = {'text': '.txt', 'markdown': '.md', 'json': '.json', 'csv': '.csv'}[args['format']]
            if Path(filename).suffix.lower() != expected:
                raise ToolError('INVALID_ARGUMENTS', 'Filename extension must match the requested format')
        refs = args.get('files', args.get('images', args.get('sources', [])))
        supplied = task.get('input_files', [])
        if not isinstance(supplied, list) or any(not isinstance(f, dict) or not isinstance(f.get('file_id'), str) for f in supplied):
            raise ToolError('INVALID_ARGUMENTS', 'Malformed input file references')
        ids = [f['file_id'] for f in supplied]
        wanted = [f['file_ref'] for f in refs]
        if len(ids) > 20 or len(set(ids)) != len(ids) or set(wanted) != set(ids):
            raise ToolError('FORBIDDEN', 'Task files must exactly match authorized tool references')
        return self.tools[name]
