"""Marks this suite as a package.

Not for imports -- the tests import nothing from each other -- but because mypy derives a
module name from the file path, and two files both named `conftest.py` collide as one
module otherwise. The repository-root `conftest.py` holds the shared Postgres fixtures
(see its docstring); this one holds the HTTP fixtures, and both are type-checked.
"""
