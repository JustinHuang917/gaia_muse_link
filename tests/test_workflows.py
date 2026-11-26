import tempfile
import unittest
from pathlib import Path
from PIL import Image
from pypdf import PdfWriter
from muse_link.catalog import Catalog, NAMES
from muse_link.contracts import ToolError, loads, canonical, validate, validator
from muse_link import workflows
from muse_link.store import atomic


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / 'output').mkdir()
        self.catalog = Catalog(NAMES)

    def job(self, name, arguments, attachments=()):
        job = {'id': 'test', 'task': {'tool_name': name, 'arguments': arguments,
               'capability_digest': self.catalog.digest, 'contract_revision': 1,
               'input_files': list(attachments)}}
        definition = self.catalog.check(job['task'])
        atomic(self.root / 'task.json', workflows.prepare(job, attachments, definition, self.root))
        return job, definition

    def complete(self, pair, data, paths=()):
        return workflows.complete(pair[0], {'structured_content': data, 'attachments': list(paths)}, pair[1], self.root)

    def test_exact_contract(self):
        self.assertEqual(set(self.catalog.tools), set(NAMES))
        self.assertEqual(self.catalog.digest, Catalog(tuple(reversed(NAMES))).digest)
        pair = self.job('assistant_run', {'prompt': 'hello'})
        for changed in ({'capability_digest': 'wrong'}, {'contract_revision': True}, {'arguments': {'prompt': 'x', 'secret': 1}}):
            with self.subTest(changed=changed), self.assertRaises(ToolError):
                self.catalog.check({**pair[0]['task'], **changed})

    def test_authorized_files(self):
        for files in ([], [{'file_id': 'other'}], [{'file_id': 'f'}, {'file_id': 'f'}], [None]):
            with self.subTest(files=files), self.assertRaises(ToolError):
                self.catalog.check({'tool_name': 'document_analyze', 'arguments': {'files': [{'file_ref': 'f'}], 'question': 'q'},
                                    'capability_digest': self.catalog.digest, 'contract_revision': 1, 'input_files': files})

    def test_assistant_artifacts(self):
        pair = self.job('assistant_run', {'prompt': 'hello'})
        path = self.root / 'output' / 'answer.txt'
        path.write_text('answer')
        data = {'answer': 'done', 'artifacts': [{'file_ref': 'output:answer.txt'}], 'limitations': []}
        result = self.complete(pair, data, [str(path)])
        public = workflows.materialize(result, [{'file_id': 'server-file', 'filename': 'answer.txt'}], pair[1])
        self.assertEqual(public['structured_content']['artifacts'], [{'file_ref': 'server-file'}])
        for paths in ([], [str(self.root / 'private.txt')]):
            with self.assertRaises(ToolError):
                self.complete(pair, data, paths)

    def test_evidence_and_partial_read(self):
        path = self.root / 'source.txt'
        path.write_text('The actual finding. ' + 'x' * 65000)
        pair = self.job('document_analyze', {'files': [{'file_ref': 'f'}], 'question': 'what?'}, [{'file_id': 'f', 'path': str(path)}])
        data = {'summary': 'summary', 'findings': [{'file': {'file_ref': 'f'}, 'statement': 'finding', 'evidence': 'The actual finding.'}], 'limitations': ['Source truncated']}
        self.complete(pair, data)
        for changes in ({'limitations': []}, {'findings': [{**data['findings'][0], 'evidence': 'invented'}]},
                        {'findings': [{**data['findings'][0], 'file': {'file_ref': 'other'}}]},
                        {'findings': [{**data['findings'][0], 'locator': {'page': 1}}]}):
            with self.subTest(changes=changes), self.assertRaises(ToolError):
                self.complete(pair, {**data, **changes})

    def test_image_validation_and_coverage(self):
        path = self.root / 'image.png'
        Image.new('RGB', (20, 10), 'red').save(path)
        pair = self.job('image_analyze', {'images': [{'file_ref': 'image'}], 'question': 'what?'}, [{'file_id': 'image', 'path': str(path)}])
        data = {'answer': 'red', 'observations': [{'image': {'file_ref': 'image'}, 'description': 'red'}], 'limitations': []}
        self.complete(pair, data)
        with self.assertRaises(ToolError):
            self.complete(pair, {**data, 'observations': [{**data['observations'][0], 'image': {'file_ref': 'other'}}]})
        path.write_text('not an image')
        with self.assertRaises(ToolError):
            workflows.verify_image(path)

    def test_render_all_formats(self):
        for fmt, ext, content in [('text', 'txt', 'hello'), ('markdown', 'md', '# Hello'), ('json', 'json', '{"number":1.5}'), ('csv', 'csv', 'a,b\n1,2\n')]:
            with self.subTest(fmt=fmt):
                pair = self.job('document_create', {'instruction': 'create', 'format': fmt, 'filename': 'report.' + ext})
                data = {'summary': 'done', 'format': fmt, 'content': content}
                result = self.complete(pair, data)
                self.assertEqual(Path(result['attachments'][0]).read_text(), content)
                self.assertEqual(self.complete(pair, data), result)
                with self.assertRaises(ToolError):
                    self.complete(pair, {**data, 'content': 'different'})

    def test_invalid_render_and_symlinks(self):
        pair = self.job('document_create', {'instruction': 'create', 'format': 'json', 'filename': 'report.json'})
        with self.assertRaises(ToolError):
            self.complete(pair, {'summary': '', 'format': 'json', 'content': '{broken'})
        outside = self.root / 'private'
        outside.write_text('private')
        link = self.root / 'output' / 'report.json'
        link.symlink_to(outside)
        with self.assertRaises((ToolError, OSError)):
            self.complete(pair, {'summary': '', 'format': 'json', 'content': '{}'})
        self.assertEqual(outside.read_text(), 'private')
        link.unlink()
        (self.root / 'output').rmdir()
        (self.root / 'output').symlink_to(self.root)
        with self.assertRaises((ToolError, OSError)):
            self.complete(pair, {'summary': '', 'format': 'json', 'content': '{}'})
        self.assertFalse((self.root / 'report.json').exists())

    def test_empty_pdf_is_not_ocr(self):
        path = self.root / 'scan.pdf'
        writer = PdfWriter()
        writer.add_blank_page(width=100, height=100)
        writer.write(path)
        with self.assertRaises(ToolError):
            workflows.text_document(path)

    def test_json_and_schema_boundaries(self):
        for raw in ('{"a":1,"a":2}', '{"v":NaN}', '{"v":1e999}'):
            with self.subTest(raw=raw), self.assertRaises(ToolError):
                loads(raw)
        with self.assertRaises(ToolError):
            canonical({'v': 2 ** 60})
        with self.assertRaises(ToolError):
            validator({'$ref': 'https://example.invalid/schema'})
        validate({'$defs': {'s': {'type': 'string'}}, '$ref': '#/$defs/s'}, 'valid')
        with self.assertRaises(ToolError):
            validate({'$defs': {'s': {'type': 'string'}}, '$ref': '#/$defs/s'}, 1)

    def test_pdf_text_and_page_evidence(self):
        from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
        path = self.root / 'text.pdf'
        writer = PdfWriter()
        page = writer.add_blank_page(width=200, height=200)
        font = DictionaryObject({NameObject('/Type'): NameObject('/Font'), NameObject('/Subtype'): NameObject('/Type1'), NameObject('/BaseFont'): NameObject('/Helvetica')})
        page[NameObject('/Resources')] = DictionaryObject({NameObject('/Font'): DictionaryObject({NameObject('/F1'): font})})
        stream = DecodedStreamObject()
        stream.set_data(b'BT /F1 12 Tf 10 100 Td (Actual fact 42) Tj ET')
        page[NameObject('/Contents')] = stream
        writer.write(path)
        pair = self.job('document_analyze', {'files': [{'file_ref': 'pdf'}], 'question': 'fact?'}, [{'file_id': 'pdf', 'path': str(path)}])
        data = {'summary': 'fact', 'findings': [{'file': {'file_ref': 'pdf'}, 'statement': '42', 'evidence': 'Actual fact 42', 'locator': {'page': 1}}], 'limitations': []}
        self.complete(pair, data)
        data['findings'][0]['locator']['page'] = 2
        with self.assertRaises(ToolError):
            self.complete(pair, data)
