"""Read app source and inventory evidence for the course REST paths and UI hooks."""

import argparse
import ast
from collections import defaultdict
import os
from pathlib import Path
import re
import signal

CATALOGUE = Path(__file__).with_name("contracts.txt")
HTTP = {"GET", "POST", "PATCH", "DELETE", "PUT"}
EXTENSIONS = {".py", ".html", ".htm", ".js", ".jsx", ".ts", ".tsx", ".jinja", ".jinja2", ".j2", ".vue"}
SKIP = {".git", "__pycache__", "node_modules", ".venv", "venv", "tests", "site-packages", "data"}
HOOK = re.compile(
    r"""(?:(?<!\[)\bdata-testid\s*=\s*\{?\s*["']([\w-]+)["']|"""
    r"""\bdata-testid\s*=\s*([\w-]+)(?=[\s/>])|"""
    r"""["']data-testid["']\s*[:,]\s*["']([\w-]+)["']|"""
    r"""\bdataset\.testid\s*=\s*["']([\w-]+)["']|"""
    r"""\bsetAttribute\(\s*["']data-testid["']\s*,\s*["']([\w-]+)["']\s*\))""", re.I
)
PARAM = re.compile(r"\{[^/{}]+\}|<[^/<>]+>|(?<=/):\w+")


def canonical(path):
    return PARAM.sub("{}", path.split("?", 1)[0]).rstrip("/") or "/"


def read_contracts():
    groups = {}
    for line in CATALOGUE.read_text().splitlines():
        if line.startswith("["):
            group = line[1:-1]
            groups[group] = []
        elif " " in line:
            methods, path = line.split(" ")
            groups[group].extend((method, path) for method in methods.split(","))
        elif line:
            groups[group].append(("hook", line))
    return groups


def value(node, names):
    """Resolve only literal string expressions, simple constants and literal tables."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return names.get(node.id)
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return [value(item, names) for item in node.elts]
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        parts = [value(item, names) for item in (node.left, node.right)]
        if all(isinstance(p, str) for p in parts):
            return "".join(parts)
    if isinstance(node, ast.JoinedStr):
        parts = [value(part.value if isinstance(part, ast.FormattedValue) else part, names)
                 for part in node.values]
        if all(isinstance(p, str) for p in parts):
            return "".join(parts)
    return None


def argument(call, *keywords, index=None):
    for item in call.keywords:
        if item.arg in keywords:
            return item.value
    if index is not None and len(call.args) > index:
        return call.args[index]
    return None


def name(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


class RouteReader(ast.NodeVisitor):
    def __init__(self):
        self.routes = set()
        self.names = {}
        self.prefixes = {}
        self.mounts = {}
        self.decorator_calls = set()

    def visit_Assign(self, node):
        for target in node.targets:
            if not isinstance(target, ast.Name):
                continue
            self.names[target.id] = value(node.value, self.names)
            if isinstance(node.value, ast.Call) and name(node.value.func) in {"APIRouter", "Blueprint"}:
                prefix = argument(node.value, "prefix", "url_prefix")
                self.prefixes[target.id] = value(prefix, self.names) if prefix else ""
        self.generic_visit(node)

    def read(self, tree):
        # Mounts are commonly placed after decorator definitions.
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and name(node.func) in {"include_router", "register_blueprint"}:
                router = argument(node, "router", "blueprint", index=0)
                prefix = argument(node, "prefix", "url_prefix")
                if router and prefix:
                    self.mounts[name(router)] = (name(node.func), prefix)
        self.visit(tree)

    def visit_FunctionDef(self, node):
        self.decorator_calls.update(id(d) for d in node.decorator_list)
        self.generic_visit(node)

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_For(self, node):
        rows = value(node.iter, self.names)
        if not isinstance(rows, list) or len(rows) > 128:
            self.generic_visit(node)
            return
        targets = node.target.elts if isinstance(node.target, (ast.List, ast.Tuple)) else [node.target]
        if not all(isinstance(t, ast.Name) for t in targets):
            self.generic_visit(node)
            return
        before = self.names.copy()
        for row in rows:
            items = row if len(targets) != 1 and isinstance(row, list) else [row]
            if len(items) == len(targets):
                self.names.update((t.id, item) for t, item in zip(targets, items))
                for statement in node.body:
                    self.visit(statement)
        self.names = before

    def add(self, methods, path, prefix=""):
        if isinstance(methods, str):
            methods = [methods]
        if not isinstance(methods, list) or not isinstance(path, str) or not isinstance(prefix, str):
            return
        if not path.startswith("/") and path != "":
            return
        for method in methods:
            if isinstance(method, str) and method.upper() in HTTP:
                full = prefix.rstrip("/") + path
                self.routes.add((method.upper(), canonical(full)))

    def visit_Call(self, call):
        op = name(call.func)
        receiver = name(call.func.value) if isinstance(call.func, ast.Attribute) else ""
        prefix = self.prefixes.get(receiver, "")
        if receiver in self.mounts:
            kind, expr = self.mounts[receiver]
            mount = value(expr, self.names)
            if kind == "register_blueprint":
                prefix = mount
            else:
                prefix = mount + prefix if isinstance(mount, str) and isinstance(prefix, str) else None
        methods = path = None
        verb = op.removeprefix("add_").upper()
        if verb in HTTP and (id(call) in self.decorator_calls or op.startswith("add_") or receiver == "web"):
            methods, path = verb, argument(call, "path", "rule", index=0)
        elif op in {"route", "api_route", "add_api_route", "add_url_rule", "Route"}:
            kw = argument(call, "methods")
            if op == "route" and receiver == "web" and len(call.args) >= 2:
                methods, path = value(call.args[0], self.names), call.args[1]
            else:
                methods = value(kw, self.names) if kw else "GET"
                path = argument(call, "path", "rule", index=0)
        elif op == "add_route":
            first = value(argument(call, "method", index=0), self.names)
            if isinstance(first, str) and first.upper() in HTTP:
                methods, path = first, argument(call, "path", index=1)
            else:
                kw = argument(call, "methods")
                methods = value(kw, self.names) if kw else "GET"
                path = argument(call, "path", index=0)
        self.add(methods, value(path, self.names), prefix)
        self.generic_visit(call)


# Match only literal, single-segment route regexes. Do not run app-supplied regexes.
CAPTURES = {r"(\d+)", "([0-9]+)", "([^/]+)", r"([\w-]+)", r"([-\w]+)", r"(\w+)"}


def regex_paths(pattern, fullmatch):
    if not isinstance(pattern, str):
        return set()
    if not fullmatch and not pattern.endswith("$"):
        return set()
    pattern = pattern.removeprefix("^").removesuffix("$").replace("([^/]+)", "({segment})")
    if not pattern.startswith("/"):
        return set()
    paths = [""]
    for segment in pattern[1:].split("/"):
        if segment in CAPTURES or segment == "({segment})":
            options = ["{}"]
        elif re.fullmatch(r"\([a-z][a-z-]*(?:\|[a-z][a-z-]*)+\)", segment):
            options = segment[1:-1].split("|")
        elif re.fullmatch(r"[A-Za-z0-9_.-]*", segment):
            options = [segment]
        else:
            return set()
        if len(paths) * len(options) > 32:
            return set()
        paths = [head + "/" + item for head in paths for item in options]
    return set(paths)


def path_source(expr, paths, parsed):
    if isinstance(expr, ast.Name):
        return expr.id in paths
    if isinstance(expr, ast.Attribute) and expr.attr == "path":
        return isinstance(expr.value, ast.Name) and expr.value.id in parsed | {"self"} or is_parser(expr.value, paths, parsed)
    if isinstance(expr, ast.Subscript) and isinstance(expr.slice, ast.Constant) and expr.slice.value == 0:
        call = expr.value
        return (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
                and call.func.attr in {"split", "partition"} and bool(call.args)
                and value(call.args[0], {}) == "?" and path_source(call.func.value, paths, parsed))
    return False


def is_parser(expr, paths, parsed):
    return (isinstance(expr, ast.Call) and name(expr.func) in {"urlparse", "urlsplit"}
            and bool(expr.args) and path_source(expr.args[0], paths, parsed))


def verb_source(expr, verbs):
    return (isinstance(expr, ast.Name) and expr.id in verbs
            or isinstance(expr, ast.Attribute) and isinstance(expr.value, ast.Name)
            and expr.value.id == "self" and expr.attr == "command")


def matched_paths(expr, paths, parsed):
    if (isinstance(expr, ast.Call) and isinstance(expr.func, ast.Attribute)
            and isinstance(expr.func.value, ast.Name) and expr.func.value.id == "re"
            and expr.func.attr in {"match", "fullmatch"} and len(expr.args) >= 2
            and path_source(expr.args[1], paths, parsed)):
        return regex_paths(value(expr.args[0], {}), expr.func.attr == "fullmatch")
    return set()


class ManualReader:
    """Follow path-bearing calls from HTTP handler entry points into the same class."""

    def __init__(self, tree):
        self.routes = set()
        self.probable = defaultdict(set)
        self.visited = set()
        for cls in (n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)):
            self.methods = {f.name: f for f in cls.body if isinstance(f, ast.FunctionDef)}
            for verb in HTTP:
                entry = self.methods.get("do_" + verb)
                if entry:
                    self.function(entry, verb, set(), set(), True)

    def function(self, fn, verb, paths, verbs, explicit):
        key = (id(fn), verb, frozenset(paths), frozenset(verbs), explicit)
        if key in self.visited:
            return
        self.visited.add(key)
        self.block(fn.body, verb, paths, verbs, set(), {}, set(), explicit)

    def block(self, statements, verb, paths, verbs, parsed, matches, inherited, explicit):
        # Copy local bindings when descending into a conditional branch.
        paths, verbs, parsed, matches = set(paths), set(verbs), set(parsed), dict(matches)
        for stmt in statements:
            if isinstance(stmt, ast.Assign):
                for target in stmt.targets:
                    if isinstance(target, ast.Name):
                        var = target.id
                        rhs = stmt.value
                        is_path, is_parsed = path_source(rhs, paths, parsed), is_parser(rhs, paths, parsed)
                        is_verb, patterns = verb_source(rhs, verbs), matched_paths(rhs, paths, parsed)
                        for names, active in [(paths, is_path), (verbs, is_verb), (parsed, is_parsed)]:
                            names.discard(var)
                            if active:
                                names.add(var)
                        matches[var] = patterns
            if isinstance(stmt, ast.If):
                candidates = set(inherited)
                allowed = set(HTTP)
                controlled = explicit
                terms = stmt.test.values if isinstance(stmt.test, ast.BoolOp) and isinstance(stmt.test.op, ast.And) else [stmt.test]
                for term in terms:
                    if isinstance(term, ast.Name):
                        candidates.update(matches.get(term.id, set()))
                    candidates.update(matched_paths(term, paths, parsed))
                    if isinstance(term, ast.Compare) and len(term.ops) == 1 and isinstance(term.ops[0], (ast.Eq, ast.In)):
                        for field, literal in [(term.left, term.comparators[0]), (term.comparators[0], term.left)]:
                            result = value(literal, {})
                            choices = result if isinstance(result, list) else [result]
                            if verb_source(field, verbs) and all(isinstance(v, str) and v in HTTP for v in choices):
                                allowed.intersection_update(choices)
                                controlled = True
                            if path_source(field, paths, parsed):
                                candidates.update(canonical(p) for p in choices if isinstance(p, str) and p.startswith("/"))
                    if (isinstance(term, ast.Call) and isinstance(term.func, ast.Attribute) and term.func.attr == "startswith"
                            and path_source(term.func.value, paths, parsed) and term.args):
                        prefix = value(term.args[0], {})
                        if isinstance(prefix, str) and prefix.startswith("/"):
                            self.probable[canonical(prefix)].add("prefix comparison")
                if verb in allowed:
                    for path in candidates:
                        if controlled:
                            self.routes.add((verb, path))
                        else:
                            self.probable[path].add("shared handler path without an explicit verb")
                    self.block(stmt.body, verb, paths, verbs, parsed, matches, candidates, controlled)
                self.block(stmt.orelse, verb, paths, verbs, parsed, matches, inherited, explicit)
                continue
            if isinstance(stmt, (ast.Return, ast.Expr, ast.Assign)):
                # A helper must actually receive an expression derived from self.path.
                for call in (n for n in ast.walk(stmt) if isinstance(n, ast.Call)):
                    func = call.func
                    if not (isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id == "self"):
                        continue
                    target = self.methods.get(func.attr)
                    if target is None:
                        continue
                    bindings = dict(zip((a.arg for a in target.args.args[1:]), call.args))
                    bindings.update((kw.arg, kw.value) for kw in call.keywords if kw.arg is not None)
                    passed_paths = {k for k, v in bindings.items() if path_source(v, paths, parsed)}
                    if passed_paths:
                        passed_verbs = {k for k, v in bindings.items() if value(v, {}) == verb or verb_source(v, verbs)}
                        self.function(target, verb, passed_paths, passed_verbs, False)


def split_request_path(expr, paths, parsed):
    """Recognize component lists derived from the HTTP request (never arbitrary lists)."""
    if not isinstance(expr, ast.Call) or not isinstance(expr.func, ast.Attribute):
        return False
    if expr.func.attr != "split" or len(expr.args) != 1 or value(expr.args[0], {}) != "/":
        return False
    stripped = expr.func.value
    return (isinstance(stripped, ast.Call) and isinstance(stripped.func, ast.Attribute)
            and stripped.func.attr in {"strip", "lstrip"} and len(stripped.args) == 1
            and value(stripped.args[0], {}) == "/" and path_source(stripped.func.value, paths, parsed))


def self_call(expr):
    if (isinstance(expr, ast.Call) and isinstance(expr.func, ast.Attribute)
            and isinstance(expr.func.value, ast.Name) and expr.func.value.id == "self"
            and not expr.args and not expr.keywords):
        return expr.func.attr
    return None


def integer(expr):
    if isinstance(expr, ast.Constant) and type(expr.value) is int and expr.value >= 0:
        return expr.value
    return None


def segment_guard(term, aliases, parts, verb):
    """Evaluate a recognized positive guard against one contract's abstract path.

    Return (matches, literal positions constrained, exact length constrained, minimum length).
    None means the predicate is opaque. Dynamic contract segments are represented by None:
    a handler limited to one literal ID cannot establish the general route.
    """
    if not isinstance(term, ast.Compare) or len(term.ops) != 1:
        return None
    lhs, rhs, op = term.left, term.comparators[0], term.ops[0]
    if verb_source(lhs, set()):
        literal = value(rhs, {})
        if isinstance(op, ast.Eq) and isinstance(literal, str):
            return verb == literal, set(), False, 0
        if isinstance(op, ast.In) and isinstance(literal, list) and all(isinstance(x, str) for x in literal):
            return verb in literal, set(), False, 0
    if (isinstance(lhs, ast.Call) and isinstance(lhs.func, ast.Name) and lhs.func.id == "len"
            and len(lhs.args) == 1 and isinstance(lhs.args[0], ast.Name) and lhs.args[0].id in aliases):
        n = integer(rhs)
        if isinstance(op, ast.In) and isinstance(rhs, (ast.Tuple, ast.List, ast.Set)):
            sizes = [integer(x) for x in rhs.elts]
            if sizes and None not in sizes:
                return len(parts) in sizes, set(), True, len(parts)
        if n is not None and isinstance(op, (ast.Eq, ast.GtE)):
            return ((len(parts) == n if isinstance(op, ast.Eq) else len(parts) >= n),
                    set(), isinstance(op, ast.Eq), n)
        return None
    literal = value(rhs, {})
    if isinstance(lhs, ast.Name) and lhs.id in aliases and isinstance(op, ast.Eq):
        if isinstance(literal, list) and all(isinstance(x, str) for x in literal):
            return list(parts) == literal, set(range(len(literal))), True, len(literal)
    if not isinstance(lhs, ast.Subscript) or not isinstance(lhs.value, ast.Name) or lhs.value.id not in aliases:
        return None
    idx = integer(lhs.slice)
    if idx is not None:
        if isinstance(op, ast.Eq) and isinstance(literal, str):
            options = [literal]
        elif isinstance(op, ast.In) and isinstance(literal, list) and all(isinstance(x, str) for x in literal):
            options = literal
        else:
            return None
        return idx < len(parts) and parts[idx] in options, {idx}, False, idx + 1
    if (isinstance(lhs.slice, ast.Slice) and lhs.slice.step is None and isinstance(op, ast.Eq)
            and isinstance(literal, list) and all(isinstance(x, str) for x in literal)):
        lo = integer(lhs.slice.lower) if lhs.slice.lower is not None else 0
        hi = integer(lhs.slice.upper)
        if lo is not None and hi is not None and hi - lo == len(literal):
            return list(parts[lo:hi]) == literal, set(range(lo, hi)), False, hi
    return None


class SegmentReader:
    """Compare each catalogue entry with segment guards in its own HTTP method."""
    def __init__(self, tree, catalogue):
        self.routes = set()
        self.probable = defaultdict(set)
        for cls in (n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)):
            self.methods = {f.name: f for f in cls.body if isinstance(f, ast.FunctionDef)}
            self.path_helpers = {f.name for f in self.methods.values() if len(f.body) == 1
                                 and isinstance(f.body[0], ast.Return)
                                 and split_request_path(f.body[0].value, set(), set())}
            for self.verb, self.path in catalogue:
                entry = self.methods.get("do_" + self.verb)
                if entry is None:
                    continue
                self.parts = tuple(None if s == "{}" else s for s in self.path.strip("/").split("/"))
                self.required = {i for i, s in enumerate(self.parts) if s is not None}
                self.seen_helpers = {entry.name}
                self.walk(entry.body, set(), set(), set(), set(), False, 0)

    def walk(self, statements, paths, parsed, aliases, literals, exact, width):
        paths, parsed, aliases = set(paths), set(parsed), set(aliases)
        for stmt in statements:
            if isinstance(stmt, ast.Assign):
                for target in stmt.targets:
                    if not isinstance(target, ast.Name):
                        continue
                    rhs = stmt.value
                    bindings = (path_source(rhs, paths, parsed), is_parser(rhs, paths, parsed),
                                split_request_path(rhs, paths, parsed) or self_call(rhs) in self.path_helpers
                                or (isinstance(rhs, ast.Name) and rhs.id in aliases))
                    for names, active in zip((paths, parsed, aliases), bindings):
                        names.discard(target.id)
                        if active:
                            names.add(target.id)
            elif isinstance(stmt, ast.If):
                terms = stmt.test.values if isinstance(stmt.test, ast.BoolOp) and isinstance(stmt.test.op, ast.And) else [stmt.test]
                guards = [segment_guard(t, aliases, self.parts, self.verb) for t in terms]
                known = [g for g in guards if g is not None]
                if all(g[0] for g in known):
                    found = literals.union(*(g[1] for g in known))
                    bounded = exact or any(g[2] for g in known)
                    reach = max([width, *(g[3] for g in known)])
                    if known and self.required <= found and reach >= len(self.parts):
                        if bounded:
                            self.routes.add((self.verb, self.path))
                        else:
                            self.probable[(self.verb, self.path)].add("segment guard without an exact length")
                    self.walk(stmt.body, paths, parsed, aliases, found, bounded, reach)
                if len(known) != len(terms) or any(not g[0] for g in known):
                    self.walk(stmt.orelse, paths, parsed, aliases, literals, exact, width)
            elif isinstance(stmt, (ast.With, ast.Try)):
                self.walk(stmt.body, paths, parsed, aliases, literals, exact, width)
            elif isinstance(stmt, (ast.Return, ast.Expr)):
                # Shreya's second app delegates its POST fallback to do_POST_OLD().
                delegate = self_call(stmt.value)
                if (delegate in self.methods and delegate.startswith("do_" + self.verb + "_")
                        and delegate not in self.seen_helpers and not literals):
                    self.seen_helpers.add(delegate)
                    self.walk(self.methods[delegate].body, set(), set(), set(), set(), False, 0)


def scan(root):
    routes, hooks, skipped = set(), set(), defaultdict(int)
    probable = defaultdict(set)
    total = 0
    catalogue = {(method, canonical(path)) for entries in read_contracts().values()
                 for method, path in entries if method != "hook" and path != "/"}
    for directory, children, files in os.walk(root):
        children[:] = sorted(d for d in children if d not in SKIP and not d.startswith("."))
        for file in sorted(files):
            path = Path(directory, file)
            if (path.suffix.lower() not in EXTENSIONS or path.is_symlink()
                    or re.search(r"(?:^|[_.-])(?:tests?|smoke|probe|spec)(?:[_.-]|$)", file, re.I)):
                continue
            try:
                size = path.stat().st_size
                if size > 2_000_000 or size + total > 12_000_000:
                    skipped["size limit"] += 1
                    continue
                source = path.read_text(encoding="utf-8")
                total += size
            except (OSError, UnicodeError):
                skipped["unreadable"] += 1
                continue
            if path.suffix.lower() == ".py":
                try:
                    tree = ast.parse(source)
                    reader = RouteReader()
                    reader.read(tree)
                    routes.update(reader.routes)
                    manual = ManualReader(tree)
                    routes.update(manual.routes)
                    segments = SegmentReader(tree, catalogue)
                    routes.update(segments.routes)
                    for findings in (manual.probable, segments.probable):
                        for path_key, reasons in findings.items():
                            probable[path_key].update(reasons)
                except (SyntaxError, RecursionError, ValueError):
                    skipped["unparsed Python"] += 1
            for match in HOOK.finditer(source.replace(r'\"', '"').replace(r"\'", "'")):
                hooks.add(next(group for group in match.groups() if group))
    return routes, hooks, probable, skipped


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", nargs="?", type=Path, default=Path("/app"))
    parser.add_argument("--all", action="store_true", help="show all names without source evidence")
    args = parser.parse_args()
    if not args.directory.is_dir():
        parser.error(f"no app directory at {args.directory}")
    signal.signal(signal.SIGALRM, lambda *_: parser.exit(2, "[contract-map] scan timed out. Try a smaller directory.\n"))
    signal.alarm(12)
    routes, hooks, probable, skipped = scan(args.directory)
    print("[contract-map] Source evidence by area. Prioritize unobserved names and verify behavior live.")
    for area, entries in read_contracts().items():
        missing, weak = [], []
        for method, path in entries:
            if method == "hook" and path not in hooks:
                missing.append(path)
            elif method != "hook" and (method, canonical(path)) not in routes:
                if reasons := probable.get(canonical(path), set()) | probable.get((method, canonical(path)), set()):
                    weak.append(f"{method} {path} ({', '.join(sorted(reasons))})")
                else:
                    missing.append(f"{method} {path}")
        shown = missing if args.all else missing[:4]
        extra = f" (+{len(missing)-len(shown)} more)" if len(shown) < len(missing) else ""
        detail = " | ".join(shown)
        print(f"{area}: {len(entries)-len(missing)-len(weak)}/{len(entries)} seen" + (f" | inspect {detail}{extra}" if missing else ""))
        if weak:
            print("  Probable, verify live: " + " | ".join(weak if args.all else weak[:3]))
    if skipped:
        print("Skipped:", dict(skipped))
    print("Next: exercise an uncertain route or UI control in the running app. Compare the actual result to its contract.")
    print("Computed routes, generated UI and cross-file mounts may be missed.")
    print("A matching declaration or selector reference does not establish a working response or rendered element.")


if __name__ == "__main__":
    main()
