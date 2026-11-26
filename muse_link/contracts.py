"""Bounded JSON/JCS and local-only JSON Schema validation."""
import hashlib
import json
import math
import rfc8785
from jsonschema import Draft202012Validator
from referencing import Registry
from referencing.exceptions import NoSuchResource


class ToolError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def _pairs(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ToolError('INVALID_JSON', 'Duplicate JSON object key')
        out[key] = value
    return out


def loads(raw, max_bytes=1 << 20):
    if len(raw.encode('utf-8') if isinstance(raw, str) else raw) > max_bytes:
        raise ToolError('INVALID_JSON', 'JSON exceeds the transport budget')
    try:
        value = json.loads(raw, object_pairs_hook=_pairs,
                           parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
        bounded(value)
        return value
    except (ValueError, RecursionError, UnicodeError) as exc:
        if isinstance(exc, ToolError):
            raise
        raise ToolError('INVALID_JSON', 'Invalid or unsupported JSON') from None


def bounded(value, depth=0):
    if depth > 64:
        raise ToolError('INVALID_JSON', 'JSON nesting exceeds 64 levels')
    if isinstance(value, int) and not isinstance(value, bool) and abs(value) > (1 << 53) - 1:
        raise ToolError('INVALID_JSON', 'Integer exceeds the JCS safe range')
    if isinstance(value, float) and not math.isfinite(value):
        raise ToolError('INVALID_JSON', 'Non-finite JSON numbers are unsupported')
    if isinstance(value, dict):
        for key, child in value.items():
            if not isinstance(key, str):
                raise ToolError('INVALID_JSON', 'Object keys must be strings')
            bounded(child, depth + 1)
    elif isinstance(value, list):
        for child in value:
            bounded(child, depth + 1)


def canonical(value):
    bounded(value)
    try:
        return rfc8785.dumps(value)
    except (ValueError, TypeError) as exc:
        raise ToolError('INVALID_JSON', 'JSON cannot be represented safely by JCS') from None


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def _deny(uri):
    raise NoSuchResource(ref=uri)


def validator(schema):
    def check(value):
        if isinstance(value, dict):
            for key, child in value.items():
                if key in ('$ref', '$dynamicRef') and not child.startswith('#'):
                    raise ToolError('INVALID_SCHEMA', 'External schema references are forbidden')
                if key == '$id':
                    raise ToolError('INVALID_SCHEMA', 'Schema resource IDs are unsupported')
                check(child)
        elif isinstance(value, list):
            for child in value:
                check(child)
    bounded(schema)
    check(schema)
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema, registry=Registry(retrieve=_deny))


def validate(schema, value, code='INVALID_ARGUMENTS'):
    canonical(value)
    if next(validator(schema).iter_errors(value), None) is not None:
        raise ToolError(code, 'Value does not satisfy the pinned tool schema')
