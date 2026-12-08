"""Native tests explicitly load the same fixture-only source extension as its image.

The production wheel and clean image never include this test adapter or sources.
"""
from pathlib import Path

import docassemble_executor

fixture = Path(__file__).parents[2] / 'fixture/executor/docassemble_executor'
docassemble_executor.__path__.append(str(fixture))
