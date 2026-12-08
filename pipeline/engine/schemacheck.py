"""A small JSON Schema checker for the subset that factory.v2.schema.json uses (standard library only).

Supported: boolean schemas, $ref to #/$defs/..., type, const, enum, properties, required,
additionalProperties, propertyNames, items, minItems, uniqueItems, minLength, pattern, minimum,
exclusiveMinimum, maximum, allOf, anyOf, oneOf. Annotation keys ($schema, $id, title, description, x-owner) are ignored.
Any other keyword is an error in the schema, so the schema cannot use a keyword that this file skips.
"""
import json
import math
import re

ANNOTATIONS = {'$schema', '$id', 'title', 'description', 'x-owner', '$defs'}
KEYWORDS = {'$ref', 'type', 'const', 'enum', 'properties', 'required', 'additionalProperties', 'propertyNames',
            'items', 'minItems', 'uniqueItems', 'minLength', 'pattern', 'minimum', 'exclusiveMinimum', 'maximum',
            'allOf', 'anyOf', 'oneOf'}
ECMA_TOKEN = re.compile(r'\\.|\[(?:\\.|[^\]\\])*\]|\$', re.S)
TYPES = {
    'object': lambda v: isinstance(v, dict),
    'array': lambda v: isinstance(v, list),
    'string': lambda v: isinstance(v, str),
    'integer': lambda v: isinstance(v, int) and not isinstance(v, bool),
    'number': lambda v: isinstance(v, int) and not isinstance(v, bool) or isinstance(v, float) and math.isfinite(v),
    'boolean': lambda v: isinstance(v, bool),
    'null': lambda v: v is None,
}


class SchemaError(Exception):
    """The schema itself uses a keyword or a reference that this checker does not support."""


def ecma(pattern):
    """The pattern for Python's re with its ECMA-262 (JSON Schema) meaning: `$` is the end of the string only, where
    Python's `$` also matches before a final newline. Escapes and character classes are kept as written."""
    return ECMA_TOKEN.sub(lambda m: r'\Z' if m.group() == '$' else m.group(), pattern)


def where(path):
    return '/' + '/'.join(str(part) for part in path) if path else '/'


def same(a, b):
    """JSON equality: 1 and True differ."""
    return type(a) is type(b) and a == b or (isinstance(a, (int, float)) and not isinstance(a, bool)
                                             and isinstance(b, (int, float)) and not isinstance(b, bool) and a == b)


class Checker:
    def __init__(self, schema):
        self.root = schema
        self.patterns = {}

    def resolve(self, ref):
        if not ref.startswith('#/'):
            raise SchemaError('only local references are supported: ' + ref)
        node = self.root
        for part in ref[2:].split('/'):
            if not isinstance(node, dict) or part not in node:
                raise SchemaError('unresolved reference: ' + ref)
            node = node[part]
        return node

    def regex(self, pattern):
        if pattern not in self.patterns:
            self.patterns[pattern] = re.compile(ecma(pattern))
        return self.patterns[pattern]

    def errors(self, value, schema=None, path=()):
        """A list of (path, message), empty when the value is valid."""
        schema = self.root if schema is None else schema
        if schema is True:
            return []
        if schema is False:
            return [(where(path), 'is not allowed here')]
        unknown = set(schema) - KEYWORDS - ANNOTATIONS
        if unknown:
            raise SchemaError('unsupported keywords at ' + where(path) + ': ' + ', '.join(sorted(unknown)))
        out = []
        if '$ref' in schema:
            out += self.errors(value, self.resolve(schema['$ref']), path)
        if 'type' in schema:
            kinds = schema['type'] if isinstance(schema['type'], list) else [schema['type']]
            if not any(TYPES[kind](value) for kind in kinds):
                return out + [(where(path), 'must be ' + ' or '.join(kinds) + ', not ' + json.dumps(value)[:60])]
        if 'const' in schema and not same(value, schema['const']):
            out.append((where(path), 'must be ' + json.dumps(schema['const'])))
        if 'enum' in schema and not any(same(value, option) for option in schema['enum']):
            out.append((where(path), 'must be one of ' + ', '.join(json.dumps(o) for o in schema['enum'])
                        + ', not ' + json.dumps(value)[:60]))
        if isinstance(value, str):
            if len(value) < schema.get('minLength', 0):
                out.append((where(path), 'must not be empty' if schema['minLength'] == 1 else 'is too short'))
            if 'pattern' in schema and not self.regex(schema['pattern']).search(value):
                out.append((where(path), json.dumps(value)[:80] + ' does not match ' + schema['pattern']))
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if 'minimum' in schema and value < schema['minimum']:
                out.append((where(path), 'must be at least ' + str(schema['minimum'])))
            if 'exclusiveMinimum' in schema and not value > schema['exclusiveMinimum']:
                out.append((where(path), 'must be greater than ' + str(schema['exclusiveMinimum'])))
            if 'maximum' in schema and value > schema['maximum']:
                out.append((where(path), 'must be at most ' + str(schema['maximum'])))
        if isinstance(value, list):
            if len(value) < schema.get('minItems', 0):
                out.append((where(path), 'needs at least ' + str(schema['minItems']) + ' item(s)'))
            if schema.get('uniqueItems'):
                seen = []
                for item in value:
                    if any(same(item, other) for other in seen):
                        out.append((where(path), 'has a repeated item ' + json.dumps(item)[:60]))
                    seen.append(item)
            if 'items' in schema:
                for index, item in enumerate(value):
                    out += self.errors(item, schema['items'], path + (index,))
        if isinstance(value, dict):
            for name in schema.get('required', ()):
                if name not in value:
                    out.append((where(path), 'needs key "' + name + '"'))
            properties = schema.get('properties', {})
            for name, item in value.items():
                if 'propertyNames' in schema:
                    out += [(where(path + (name,)), 'key name ' + message)
                            for _, message in self.errors(name, schema['propertyNames'], path)]
                if name in properties:
                    out += self.errors(item, properties[name], path + (name,))
                elif 'additionalProperties' in schema:
                    extra = schema['additionalProperties']
                    if extra is False:
                        out.append((where(path), 'unknown key "' + name + '"'))
                    else:
                        out += self.errors(item, extra, path + (name,))
        for sub in schema.get('allOf', ()):
            out += self.errors(value, sub, path)
        if 'anyOf' in schema:
            branches = [self.errors(value, sub, path) for sub in schema['anyOf']]
            if all(branches):
                out += min(branches, key=len)
        if 'oneOf' in schema:
            branches = [self.errors(value, sub, path) for sub in schema['oneOf']]
            matched = [b for b in branches if not b]
            if len(matched) > 1:
                out.append((where(path), 'matches more than one form'))
            elif not matched:
                best = min(branches, key=len)
                out += best if len(best) <= 2 else [(where(path), 'matches none of the allowed forms; nearest: '
                                                     + best[0][1])]
        return out
