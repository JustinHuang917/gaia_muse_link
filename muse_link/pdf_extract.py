"""Bounded subprocess entry point; no OCR or executable PDF content."""
import json
import resource
import sys
from pypdf import PdfReader


def extract(path):
    resource.setrlimit(resource.RLIMIT_CPU, (20, 20))
    # macOS does not reliably support RLIMIT_AS; CPU and parent wall timeout still apply.
    if sys.platform != 'darwin':
        resource.setrlimit(resource.RLIMIT_AS, (512 << 20, 512 << 20))
    reader = PdfReader(path)
    if reader.is_encrypted:
        raise ValueError('encrypted')
    pages, remaining, partial = [], 64000, False
    for index, page in enumerate(reader.pages):
        if index >= 50 or remaining <= 0:
            partial = True
            break
        content = page.get_contents()
        if content is not None and len(content.get_data()) > 8 << 20:
            raise ValueError('page budget')
        raw = page.extract_text() or ''
        excerpt = raw[:remaining]
        pages.append({'page': index + 1, 'text': excerpt})
        partial |= len(raw) > remaining
        remaining -= len(excerpt)
    if not any(p['text'].strip() for p in pages):
        raise ValueError('no text layer')
    return {'pages': pages, 'partial': partial}


if __name__ == '__main__':
    try:
        print(json.dumps(extract(sys.argv[1]), ensure_ascii=False))
    except Exception:
        sys.exit(1)
