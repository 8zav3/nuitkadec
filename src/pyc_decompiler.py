import dis
import marshal
import os
import struct
import sys
import types
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


def _load_code_object(pyc_path: Path):
    raw = pyc_path.read_bytes()
    if len(raw) < 17:
        return None
    magic_int = struct.unpack("<H", raw[:2])[0]
    body = raw[16:]
    cur_magic = int.from_bytes(
        __import__("importlib").util.MAGIC_NUMBER[:2], "little"
    )
    if magic_int == cur_magic:
        try:
            return marshal.loads(body)
        except Exception:
            pass
    try:
        import io
        from xdis.load import load_module_from_file_object
        _, _, _, code, _, _, _ = load_module_from_file_object(io.BytesIO(raw))
        return code
    except Exception:
        return None


def _get_instructions(code):
    try:
        return list(dis.get_instructions(code))
    except Exception:
        return []


def _fmt_const(val) -> str:
    if isinstance(val, (str, bytes, int, float, bool, type(None))):
        return repr(val)
    if isinstance(val, tuple):
        return "(" + ", ".join(_fmt_const(x) for x in val) + ("," if len(val) == 1 else "") + ")"
    if isinstance(val, frozenset):
        return "frozenset({" + ", ".join(_fmt_const(x) for x in val) + "})"
    return repr(val)


def _negate_cond(cond: str) -> str:
    c = cond.strip()
    if c.startswith("not "):
        return c[4:].strip()
    return f"not ({c})"


def _jump_target_offset(ins) -> int | None:
    if isinstance(ins.argval, int):
        return ins.argval
    return None


def _decompile_code(code, indent: int = 0) -> list[str]:
    insns = _get_instructions(code)
    if not insns:
        return ["    " * indent + "pass"]

    off_to_idx = {ins.offset: idx for idx, ins in enumerate(insns)}
    n_insns = len(insns)

    def _decompile_range_ex(start_idx: int, end_idx: int, cur_indent: int, init_stack: list[str] | None = None) -> tuple[list[str], list[str]]:
        pad = "    " * cur_indent
        lines: list[str] = []
        stack: list[str] = list(init_stack) if init_stack else []
        kw_names: tuple[str, ...] = ()
        pending_null = False

        def pop1(default: str = "_unknown") -> str:
            return stack.pop() if stack else default

        def popn(n: int) -> list[str]:
            if n <= 0:
                return []
            if len(stack) >= n:
                items = stack[-n:]
                del stack[-n:]
                return items
            res = ["_unknown"] * (n - len(stack)) + list(stack)
            stack.clear()
            return res

        i = start_idx
        while i < end_idx:
            ins = insns[i]
            op = ins.opname
            argval = ins.argval
            arg = ins.arg

            if op in ("RESUME", "NOP", "CACHE", "EXTENDED_ARG", "PRECALL", "PUSH_NULL", "NOT_TAKEN"):
                if op == "PUSH_NULL":
                    pending_null = True
                i += 1
                continue

            if op in ("LOAD_CONST", "RETURN_CONST"):
                val_str = _fmt_const(argval)
                if op == "RETURN_CONST":
                    lines.append(f"{pad}return {val_str}")
                else:
                    stack.append(val_str)

            elif op in ("LOAD_NAME", "LOAD_GLOBAL", "LOAD_FAST", "LOAD_FAST_CHECK", "LOAD_FAST_AND_CLEAR", "LOAD_DEREF", "LOAD_CLOSURE"):
                stack.append(str(argval))

            elif op in ("STORE_NAME", "STORE_GLOBAL", "STORE_FAST", "STORE_DEREF"):
                val = pop1("None")
                if val.startswith("<code object ") and i > 0:
                    lines.append(f"{pad}# {argval} = {val}")
                else:
                    lines.append(f"{pad}{argval} = {val}")

            elif op in ("DELETE_NAME", "DELETE_GLOBAL", "DELETE_FAST", "DELETE_DEREF"):
                lines.append(f"{pad}del {argval}")

            elif op in ("LOAD_ATTR", "LOAD_METHOD", "LOAD_SUPER_ATTR"):
                obj = pop1("obj")
                stack.append(f"{obj}.{argval}")

            elif op == "STORE_ATTR":
                obj = pop1("obj")
                val = pop1("None")
                lines.append(f"{pad}{obj}.{argval} = {val}")

            elif op == "DELETE_ATTR":
                obj = pop1("obj")
                lines.append(f"{pad}del {obj}.{argval}")

            elif op == "BINARY_SUBSCR":
                idx = pop1("0")
                obj = pop1("obj")
                stack.append(f"{obj}[{idx}]")

            elif op == "STORE_SUBSCR":
                idx = pop1("0")
                obj = pop1("obj")
                val = pop1("None")
                lines.append(f"{pad}{obj}[{idx}] = {val}")

            elif op == "KW_NAMES":
                if isinstance(argval, tuple):
                    kw_names = argval
                elif hasattr(code, "co_consts") and isinstance(arg, int) and arg < len(code.co_consts):
                    c = code.co_consts[arg]
                    if isinstance(c, tuple):
                        kw_names = c

            elif op in ("CALL", "CALL_FUNCTION", "CALL_METHOD"):
                argc = int(arg or 0)
                args = popn(argc)
                fn = pop1("fn")
                if pending_null and stack and stack[-1] == "NULL":
                    stack.pop()
                pending_null = False
                if kw_names and len(kw_names) <= len(args):
                    pos_count = len(args) - len(kw_names)
                    pos_parts = args[:pos_count]
                    kw_parts = [f"{k}={v}" for k, v in zip(kw_names, args[pos_count:])]
                    call_str = f"{fn}({', '.join(pos_parts + kw_parts)})"
                    kw_names = ()
                else:
                    call_str = f"{fn}({', '.join(args)})"
                stack.append(call_str)

            elif op == "CALL_FUNCTION_KW":
                argc = int(arg or 0)
                _kw_tuple_str = pop1("()")
                args = popn(argc)
                fn = pop1("fn")
                stack.append(f"{fn}({', '.join(args)})")

            elif op == "CALL_FUNCTION_EX":
                has_kw = bool(arg and (arg & 1))
                kwargs = pop1("{}") if has_kw else None
                pargs = pop1("()")
                fn = pop1("fn")
                parts = [f"*{pargs}"]
                if kwargs:
                    parts.append(f"**{kwargs}")
                stack.append(f"{fn}({', '.join(parts)})")

            elif op == "POP_TOP":
                expr = pop1("")
                if expr and expr not in ("None", "_unknown"):
                    lines.append(f"{pad}{expr}")

            elif op == "DUP_TOP":
                if stack:
                    stack.append(stack[-1])

            elif op == "COPY":
                n = int(arg or 1)
                if len(stack) >= n:
                    stack.append(stack[-n])

            elif op == "SWAP":
                n = int(arg or 2)
                if len(stack) >= n:
                    stack[-1], stack[-n] = stack[-n], stack[-1]

            elif op == "BUILD_TUPLE":
                items = popn(int(arg or 0))
                stack.append("(" + ", ".join(items) + ("," if len(items) == 1 else "") + ")")

            elif op == "BUILD_LIST":
                items = popn(int(arg or 0))
                stack.append("[" + ", ".join(items) + "]")

            elif op == "BUILD_SET":
                items = popn(int(arg or 0))
                stack.append("{" + ", ".join(items) + "}" if items else "set()")

            elif op == "BUILD_MAP":
                n = int(arg or 0)
                pairs = popn(2 * n)
                kv = [f"{pairs[j]}: {pairs[j+1]}" for j in range(0, len(pairs), 2)]
                stack.append("{" + ", ".join(kv) + "}")

            elif op == "BUILD_CONST_KEY_MAP":
                n = int(arg or 0)
                keys_str = pop1("()")
                vals = popn(n)
                stack.append(f"dict(zip({keys_str}, [{', '.join(vals)}]))")

            elif op == "BUILD_SLICE":
                items = popn(int(arg or 2))
                stack.append(":".join(items))

            elif op == "FORMAT_VALUE":
                _fmt_spec = pop1("") if (arg and (arg & 4)) else ""
                val = pop1("''")
                stack.append(f"f'{{{val}}}'")

            elif op == "BUILD_STRING":
                parts = popn(int(arg or 0))
                stack.append(" + ".join(parts) if parts else "''")

            elif op == "BINARY_OP":
                rhs = pop1("0")
                lhs = pop1("0")
                sym = getattr(ins, "argrepr", "+") or "+"
                if sym.endswith("="):
                    sym = sym[:-1]
                stack.append(f"({lhs} {sym} {rhs})")

            elif op.startswith("BINARY_"):
                rhs = pop1("0")
                lhs = pop1("0")
                op_map = {
                    "BINARY_ADD": "+", "BINARY_SUBTRACT": "-", "BINARY_MULTIPLY": "*",
                    "BINARY_TRUE_DIVIDE": "/", "BINARY_FLOOR_DIVIDE": "//", "BINARY_MODULO": "%",
                    "BINARY_POWER": "**", "BINARY_LSHIFT": "<<", "BINARY_RSHIFT": ">>",
                    "BINARY_AND": "&", "BINARY_OR": "|", "BINARY_XOR": "^",
                    "BINARY_MATRIX_MULTIPLY": "@",
                }
                sym = op_map.get(op, "+")
                stack.append(f"({lhs} {sym} {rhs})")

            elif op.startswith("UNARY_"):
                val = pop1("0")
                u_map = {"UNARY_POSITIVE": "+", "UNARY_NEGATIVE": "-", "UNARY_NOT": "not ", "UNARY_INVERT": "~"}
                stack.append(f"({u_map.get(op, '')}{val})")

            elif op in ("COMPARE_OP", "IS_OP", "CONTAINS_OP"):
                rhs = pop1("None")
                lhs = pop1("None")
                cmp_str = str(argval)
                if op == "IS_OP":
                    cmp_str = "is not" if arg else "is"
                elif op == "CONTAINS_OP":
                    cmp_str = "not in" if arg else "in"
                stack.append(f"({lhs} {cmp_str} {rhs})")

            elif op == "TO_BOOL":
                val = pop1("False")
                stack.append(f"bool({val})" if not val.startswith("(") else val)

            elif op == "IMPORT_NAME":
                fromlist = pop1("None")
                _level = pop1("0")
                mod_name = str(argval)
                if fromlist == "None" or fromlist == "()":
                    lines.append(f"{pad}import {mod_name}")
                    stack.append(mod_name.split(".")[0])
                else:
                    stack.append(f"__import__({mod_name!r})")

            elif op == "IMPORT_FROM":
                mod = stack[-1] if stack else "module"
                stack.append(f"{mod}.{argval}")

            elif op == "IMPORT_STAR":
                mod = pop1("module")
                lines.append(f"{pad}from {mod} import *")

            elif op == "MAKE_FUNCTION":
                if not (sys.version_info >= (3, 11)):
                    _qname = pop1("'fn'")
                fn_code = None
                for prev_idx in range(i - 1, max(-1, i - 6), -1):
                    if insns[prev_idx].opname == "LOAD_CONST" and isinstance(insns[prev_idx].argval, types.CodeType):
                        fn_code = insns[prev_idx].argval
                        break
                pop1("")
                if fn_code is not None:
                    fn_name = fn_code.co_name
                    if fn_name == "<lambda>":
                        stack.append("lambda *args, **kwargs: None")
                    else:
                        args_list = list(fn_code.co_varnames[:fn_code.co_argcount])
                        lines.append(f"{pad}def {fn_name}({', '.join(args_list)}):")
                        lines.extend(_decompile_code(fn_code, cur_indent + 1))
                        stack.append(fn_name)
                else:
                    stack.append("lambda *args, **kwargs: None")

            elif op == "RETURN_VALUE":
                val = pop1("None")
                if not (cur_indent == 0 and val == "None"):
                    lines.append(f"{pad}return {val}")

            elif op == "RAISE_VARARGS":
                if arg == 0:
                    lines.append(f"{pad}raise")
                elif arg == 1:
                    lines.append(f"{pad}raise {pop1('Exception()')}")
                else:
                    cause = pop1("None")
                    exc = pop1("Exception()")
                    lines.append(f"{pad}raise {exc} from {cause}")

            elif op == "YIELD_VALUE":
                val = pop1("None")
                stack.append(f"(yield {val})")

            elif op in ("JUMP_IF_FALSE_OR_POP", "JUMP_IF_TRUE_OR_POP"):
                lhs = pop1("True")
                bool_op = "and" if op == "JUMP_IF_FALSE_OR_POP" else "or"
                tgt_off = _jump_target_offset(ins)
                tgt_idx = off_to_idx.get(tgt_off) if tgt_off is not None else None
                if tgt_idx is not None and i < tgt_idx <= end_idx:
                    rhs_lines, rhs_stack = _decompile_range_ex(i + 1, tgt_idx, cur_indent, [])
                    if not rhs_lines and rhs_stack:
                        stack.append(f"({lhs} {bool_op} {rhs_stack[-1]})")
                        i = tgt_idx
                        continue
                stack.append(lhs)

            elif op in (
                "POP_JUMP_IF_FALSE", "POP_JUMP_FORWARD_IF_FALSE", "POP_JUMP_BACKWARD_IF_FALSE",
                "POP_JUMP_IF_TRUE", "POP_JUMP_FORWARD_IF_TRUE", "POP_JUMP_BACKWARD_IF_TRUE",
                "POP_JUMP_IF_NONE", "POP_JUMP_FORWARD_IF_NONE", "POP_JUMP_BACKWARD_IF_NONE",
                "POP_JUMP_IF_NOT_NONE", "POP_JUMP_FORWARD_IF_NOT_NONE", "POP_JUMP_BACKWARD_IF_NOT_NONE",
            ):
                tgt_off = _jump_target_offset(ins)
                tgt_idx = off_to_idx.get(tgt_off) if tgt_off is not None else None

                # CPython 3.12+ short-circuit `and` / `or`: COPY 1 -> POP_JUMP_IF_FALSE/TRUE -> POP_TOP
                if (
                    tgt_idx is not None
                    and i < tgt_idx <= end_idx
                    and ("IF_FALSE" in op or "IF_TRUE" in op)
                    and len(stack) >= 2
                    and stack[-1] == stack[-2]
                    and i + 1 < tgt_idx
                    and insns[i + 1].opname == "POP_TOP"
                ):
                    _dup = pop1("True")
                    lhs = pop1("True")
                    bool_op = "and" if "IF_FALSE" in op else "or"
                    rhs_lines, rhs_stack = _decompile_range_ex(i + 2, tgt_idx, cur_indent, [])
                    if not rhs_lines and rhs_stack:
                        stack.append(f"({lhs} {bool_op} {rhs_stack[-1]})")
                        i = tgt_idx
                        continue
                    stack.append(lhs)

                cond = pop1("True")
                if "IF_TRUE" in op:
                    cond_expr = _negate_cond(cond)
                elif "IF_NOT_NONE" in op:
                    cond_expr = f"({cond} is None)"
                elif "IF_NONE" in op:
                    cond_expr = f"({cond} is not None)"
                else:
                    cond_expr = cond

                if tgt_idx is not None and i < tgt_idx <= end_idx:
                    else_idx = tgt_idx
                    prev_j = else_idx - 1
                    while prev_j > i and insns[prev_j].opname in ("CACHE", "NOP"):
                        prev_j -= 1

                    # Check for while loop: backward jump right before tgt_idx jumping to <= i (or i+1 for rotated 3.11+ loops)
                    if prev_j > i and insns[prev_j].opname in ("JUMP_BACKWARD", "JUMP_BACKWARD_NO_INTERRUPT", "JUMP_ABSOLUTE"):
                        back_off = _jump_target_offset(insns[prev_j])
                        back_idx = off_to_idx.get(back_off) if back_off is not None else None
                        if back_idx is not None and back_idx <= i:
                            body_lines, _ = _decompile_range_ex(i + 1, prev_j, cur_indent + 1, stack)
                            lines.append(f"{pad}while {cond_expr}:")
                            lines.extend(body_lines if body_lines else [f"{pad}    pass"])
                            i = else_idx
                            continue
                    elif prev_j > i and insns[prev_j].opname in ("POP_JUMP_BACKWARD_IF_TRUE", "POP_JUMP_BACKWARD_IF_FALSE"):
                        back_off = _jump_target_offset(insns[prev_j])
                        back_idx = off_to_idx.get(back_off) if back_off is not None else None
                        if back_idx is not None and back_idx <= i + 2:
                            # Trim only trailing condition evaluation (never past the last statement/store)
                            body_end = prev_j
                            stmt_ops = {"STORE_FAST", "STORE_NAME", "STORE_GLOBAL", "STORE_DEREF", "STORE_ATTR", "STORE_SUBSCR", "POP_TOP", "RETURN_VALUE", "RETURN_CONST", "RAISE_VARARGS"}
                            last_stmt = i
                            for idx_b in range(i + 1, prev_j):
                                if insns[idx_b].opname in stmt_ops:
                                    last_stmt = idx_b
                            if last_stmt > i:
                                body_end = last_stmt + 1
                            body_lines, _ = _decompile_range_ex(i + 1, body_end, cur_indent + 1, stack)
                            lines.append(f"{pad}while {cond_expr}:")
                            lines.extend(body_lines if body_lines else [f"{pad}    pass"])
                            i = else_idx
                            continue

                    has_else = False
                    or_and_op = None
                    join_idx = else_idx
                    if prev_j > i and insns[prev_j].opname in ("JUMP_FORWARD", "JUMP_ABSOLUTE"):
                        j_off = _jump_target_offset(insns[prev_j])
                        j_idx = off_to_idx.get(j_off) if j_off is not None else None
                        if j_idx is not None and else_idx < j_idx <= end_idx:
                            has_else = True
                            join_idx = j_idx
                    elif prev_j > i and insns[prev_j].opname in ("JUMP_IF_TRUE_OR_POP", "JUMP_IF_FALSE_OR_POP"):
                        j_off = _jump_target_offset(insns[prev_j])
                        j_idx = off_to_idx.get(j_off) if j_off is not None else None
                        if j_idx is not None and else_idx < j_idx <= end_idx:
                            or_and_op = "or" if insns[prev_j].opname == "JUMP_IF_TRUE_OR_POP" else "and"
                            join_idx = j_idx
                    then_end = prev_j if (has_else or or_and_op) else else_idx

                    then_lines, then_stack = _decompile_range_ex(i + 1, then_end, cur_indent + 1, stack)
                    if or_and_op:
                        rhs_lines, rhs_stack = _decompile_range_ex(else_idx, join_idx, cur_indent + 1, stack)
                        if not then_lines and not rhs_lines and len(then_stack) == len(stack) + 1 and len(rhs_stack) == len(stack) + 1:
                            inner_op = "and" if or_and_op == "or" else "or"
                            stack.append(f"(({cond_expr} {inner_op} {then_stack[-1]}) {or_and_op} {rhs_stack[-1]})")
                            i = join_idx
                            continue
                    if has_else:
                        else_lines, else_stack = _decompile_range_ex(else_idx, join_idx, cur_indent + 1, stack)
                        # Expression-level ternary: `then_expr if cond else else_expr`
                        if not then_lines and not else_lines and len(then_stack) == len(stack) + 1 and len(else_stack) == len(stack) + 1:
                            stack.append(f"({then_stack[-1]} if {cond_expr} else {else_stack[-1]})")
                            i = join_idx
                            continue
                        lines.append(f"{pad}if {cond_expr}:")
                        lines.extend(then_lines if then_lines else [f"{pad}    pass"])
                        lines.append(f"{pad}else:")
                        lines.extend(else_lines if else_lines else [f"{pad}    pass"])
                    else:
                        lines.append(f"{pad}if {cond_expr}:")
                        lines.extend(then_lines if then_lines else [f"{pad}    pass"])
                    i = join_idx
                    continue
                else:
                    lines.append(f"{pad}if {cond_expr}:")
                    lines.append(f"{pad}    pass")

            elif op == "FOR_ITER":
                it = stack[-1] if stack else "iter_obj"
                tgt_off = _jump_target_offset(ins)
                tgt_idx = off_to_idx.get(tgt_off) if tgt_off is not None else None
                var_name = "_item"
                body_start = i + 1
                if body_start < end_idx and insns[body_start].opname in ("STORE_FAST", "STORE_NAME", "STORE_GLOBAL"):
                    var_name = str(insns[body_start].argval)
                    body_start += 1
                if tgt_idx is not None and body_start <= tgt_idx <= end_idx:
                    body_end = tgt_idx - 1
                    while body_end > body_start and insns[body_end].opname in ("CACHE", "NOP", "END_FOR"):
                        body_end -= 1
                    if not (body_end > body_start and insns[body_end].opname in ("JUMP_BACKWARD", "JUMP_BACKWARD_NO_INTERRUPT", "JUMP_ABSOLUTE")):
                        body_end = tgt_idx
                    body_lines, _ = _decompile_range_ex(body_start, body_end, cur_indent + 1, [])
                    lines.append(f"{pad}for {var_name} in {it}:")
                    lines.extend(body_lines if body_lines else [f"{pad}    pass"])
                    if stack:
                        stack.pop()
                    i = tgt_idx
                    continue
                lines.append(f"{pad}for {var_name} in {it}:")
                lines.append(f"{pad}    pass")

            elif op in ("JUMP_FORWARD", "JUMP_ABSOLUTE"):
                tgt_off = _jump_target_offset(ins)
                tgt_idx = off_to_idx.get(tgt_off) if tgt_off is not None else None
                if tgt_idx is not None and i < tgt_idx <= end_idx:
                    i = tgt_idx
                    continue

            elif op == "LOAD_BUILD_CLASS":
                stack.append("__build_class__")

            i += 1

        return lines, stack

    top_lines, _ = _decompile_range_ex(0, n_insns, indent)
    if not top_lines:
        return ["    " * indent + "pass"]
    return top_lines


def decompile_pyc_file(pyc_path: Path, out_py_path: Path) -> bool:
    code = _load_code_object(pyc_path)
    if code is None:
        return False
    src_lines = _decompile_code(code, indent=0)
    out_py_path.parent.mkdir(parents=True, exist_ok=True)
    out_py_path.write_text("\n".join(src_lines) + "\n", encoding="utf-8")
    return True


def decompile_pyc_tree(pyc_dir: Path, out_source_dir: Path, max_workers: int = 8) -> tuple[int, int]:
    if not pyc_dir.exists():
        return 0, 0
    pyc_files = [
        p for p in pyc_dir.rglob("*.pyc")
        if "native_recovered" not in p.parts
    ]
    if not pyc_files:
        return 0, 0

    def _task(p: Path) -> bool:
        rel = p.relative_to(pyc_dir).with_suffix(".py")
        return decompile_pyc_file(p, out_source_dir / rel)

    ok = 0
    fail = 0
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        for res in pool.map(_task, pyc_files):
            if res:
                ok += 1
            else:
                fail += 1
    return ok, fail
