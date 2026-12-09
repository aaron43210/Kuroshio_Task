# Calculator tool (the LLM never does arithmetic in its head: "cost per running hour" = cost / hours, done here)
#
# Algorithm:
#   Step 1: parse the expression as Python syntax and refuse anything but numbers, + - * /, brackets and
#           round / min / max / abs. Nothing is executed: the tree is walked by evaluate_node.
#   Step 2: return the result and every number literal written in it. The chat (run_calculate) then checks
#           the literals against this question's tool results, with the same rounding rule as the number check,
#           so the LLM can combine real values but cannot invent one.
#   Step 3: the result then counts as a tool number for the number check.

import ast
import math
import operator
import re

from services.tools_api.query import QueryError

MAX_CHARS = 300
OPERATORS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv}
FUNCTIONS = {'round': round, 'min': min, 'max': max, 'abs': abs}


def evaluate_node(node, literals):
    """Purpose: value of one checked syntax node; collects every number literal into literals."""
    if isinstance(node, ast.Expression):
        return evaluate_node(node.body, literals)
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        literals.append(float(node.value))
        return float(node.value)
    if isinstance(node, ast.BinOp) and type(node.op) in OPERATORS:
        left = evaluate_node(node.left, literals)
        right = evaluate_node(node.right, literals)
        if isinstance(node.op, ast.Div) and right == 0:
            raise QueryError('division by zero')
        return OPERATORS[type(node.op)](left, right)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        value = evaluate_node(node.operand, literals)
        return -value if isinstance(node.op, ast.USub) else value
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in FUNCTIONS \
            and not node.keywords and node.args:
        name = node.func.id
        if name == 'round' and len(node.args) <= 2:
            # round(x, n): n is a digit count (0-10), not a value, so it is not checked against the tool results
            digits = node.args[1].value if len(node.args) == 2 and isinstance(node.args[1], ast.Constant) else 0
            if type(digits) is not int or not 0 <= digits <= 10:
                raise QueryError('round takes a whole number of digits from 0 to 10')
            return round(evaluate_node(node.args[0], literals), digits)
        if name == 'abs' and len(node.args) == 1:
            return abs(evaluate_node(node.args[0], literals))
        if name in ('min', 'max'):
            return FUNCTIONS[name]([evaluate_node(arg, literals) for arg in node.args])
    raise QueryError('only numbers, + - * /, brackets and round / min / max / abs are allowed',
                     ['example: 5964.47 / 168.5'])


def calculate(expression):
    """Purpose: Steps 1-2.
    Arguments: expression - text such as '5964.47 / 168.5'.
    Returns: dict expression, result (rounded to 4 decimals), literals (the numbers written in it).
    Raises: QueryError for other syntax, division by zero, or a result that is not a finite number."""
    text = str(expression).strip()
    if not text or len(text) > MAX_CHARS:
        raise QueryError('expression must be 1-' + str(MAX_CHARS) + ' characters')
    if re.search(r'\d[eE]|0[xXoObB]|_', text):
        # 1e3, 0x10 and 1_000 hide a number's real digits from the literal check: plain decimals only
        raise QueryError('write numbers as plain decimals (no e-notation)', ['example: 0.00001 not 1e-05'])
    try:
        tree = ast.parse(text, mode='eval')
    except SyntaxError as error:
        raise QueryError('cannot read the expression: ' + str(error.msg)) from error
    literals = []
    try:
        result = evaluate_node(tree, literals)
    except (ArithmeticError, ValueError, RecursionError) as error:   # e.g. 10.0 ** huge overflow, deep nesting
        raise QueryError('cannot calculate this: ' + str(error)) from error
    if not math.isfinite(result):
        raise QueryError('the result is not a finite number')
    return {'expression': text, 'result': round(result, 4), 'literals': literals}
