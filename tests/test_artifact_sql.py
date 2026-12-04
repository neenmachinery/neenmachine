import ast
import re
from pathlib import Path

import pytest

_SERVICES = Path(__file__).resolve().parents[1] / "services"
# Code that reads or writes a schema that grows by ADD COLUMN must name its columns.
# Task tests still write their own synthetic tables positionally, so only tasks code is audited.
_AUDITED = [_SERVICES / "artifacts", _SERVICES / "tasks/src", _SERVICES / "tasks/check"]
_IDENTIFIER = r'(?:\w+\b|"quoted"|\{[^{}]*\}|%s)'
_TARGET = rf"{_IDENTIFIER}(?:\s*\.\s*{_IDENTIFIER})?"
_POSITIONAL_INSERT = re.compile(
    rf"\b(?:INSERT(?:\s+OR\s+\w+)?|REPLACE)\s+INTO\b\s*{_TARGET}\s*"
    r"(?:VALUES|DEFAULT|SELECT|WITH)\b",
    re.IGNORECASE,
)
_STAR = re.compile(
    rf"(?:\bSELECT\b\s*(?:(?:ALL|DISTINCT)\b\s*)?|\bRETURNING\b\s*|,\s*)"
    rf"(?:{_IDENTIFIER}\s*\.\s*)?\*(?=\s*(?:[,;)]|FROM\b|$))",
    re.IGNORECASE,
)
_COMMENTS_AND_LITERALS = re.compile(
    r"""--[^\n]*|/\*.*?\*/|'(?:[^']|'')*'|"(?:[^"]|"")*"|`[^`]*`|\[[^\]]*\]""",
    re.DOTALL,
)


def _sql_violations(sql):
    sql = _COMMENTS_AND_LITERALS.sub(
        lambda match: (
            " "
            if match[0].startswith(("--", "/*"))
            else "quoted"
            if match[0].startswith("'")
            else '"quoted"'
        ),
        sql,
    )
    for pattern, message in (
        (_POSITIONAL_INSERT, "name the insert columns"),
        (_STAR, "name the projected columns"),
    ):
        for match in pattern.finditer(sql):
            yield f"{message}: {' '.join(match[0].split())}"


def _sql_text(node):
    # shortcut: inspect SQL templates, not arbitrary Python data flow; extend if query assembly changes
    match node:
        case ast.Constant(value=str() as value):
            return value
        case ast.JoinedStr(values=parts):
            return "".join(_sql_text(part) for part in parts)
        case ast.FormattedValue(value=value):
            return _sql_text(value)
        case ast.BinOp(left=left, op=ast.Add(), right=right):
            return _sql_text(left) + _sql_text(right)
        case _:
            return "{dynamic}"


def _violations(path):
    source = path.read_text(encoding="utf-8")
    if path.suffix == ".sql":
        yield from _sql_violations(source)
        return
    for node in ast.walk(ast.parse(source, filename=str(path))):
        if isinstance(node, (ast.Constant, ast.JoinedStr, ast.BinOp)):
            for message in _sql_violations(_sql_text(node)):
                yield f"line {node.lineno}: {message}"


@pytest.mark.parametrize(
    "root", _AUDITED, ids=lambda root: str(root.relative_to(_SERVICES))
)
def test_service_sql_names_columns(root):
    problems = sorted(
        {
            f"{path.relative_to(root)}: {message}"
            for path in root.rglob("*")
            if path.suffix in {".py", ".sql"}
            for message in _violations(path)
        }
    )
    assert not problems, "\n".join(problems)


@pytest.mark.parametrize(
    ("source", "message"),
    [
        (
            r'db.execute(f"iNsErT\n OR IGNORE INTO {table} /* note */ VaLuEs (?)")',
            "insert",
        ),
        ('db.execute("REPLACE INTO main.[files] DEFAULT VALUES")', "insert"),
        ('sql = "insert " + "into files " + "select id from other"', "insert"),
        (r'sql = "seLEct\n" "/* note */ * FROM files"', "projected"),
        ('sql = "SELECT*FROM files"', "projected"),
        ('sql = f"SELECT DISTINCT {alias}.* FROM files"', "projected"),
        ('sql = "SELECT id, files.* FROM files"', "projected"),
        ('''sql = f"SELECT {'*'} FROM files"''', "projected"),
        ('sql = "UPDATE files SET name = ? RETURNING *"', "projected"),
        ('sql = f"INSERT INTO {table} ({columns}) VALUES (?)"', None),
        ('sql = f"SELECT {columns}, count(*), size * 2 FROM files"', None),
        ('''sql = "SELECT 'SELECT * FROM files' AS example FROM files"''', None),
    ],
)
def test_sql_guard_reads_python_templates(tmp_path, source, message):
    path = tmp_path / "query.py"
    path.write_text(source, encoding="utf-8")
    violations = list(_violations(path))
    if message is None:
        assert not violations
    else:
        assert any(
            f"name the {message} columns" in violation for violation in violations
        )
