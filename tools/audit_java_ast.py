#!/usr/bin/env python3
"""Audit AST Java Life Changer (duplikat lokal, import/method/field mati).

Portabel (BUG-05): tidak ada path absolut yang di-hardcode (dulu
/tmp/pylibs dan /tmp/lcjava/...). Pemakaian:
    python3 tools/audit_java_ast.py [DIR_JAVA | FILE.java ...]

Argumen direktori: diaudit `*.java` langsung di direktori itu (tidak
rekursif), sama seperti perilaku lama. Di CI arahkan ke folder hasil
apply patch, mis.
  ~/chromium-build/src/chrome/android/java/src/org/chromium/chrome/browser/lifechanger
Tanpa argumen, dicoba folder yang sama relatif terhadap file ini
(<repo>/chrome/android/java/src/.../lifechanger); kalau tidak ada,
script gagal dan minta argumen eksplisit.

Butuh paket javalang (pip install javalang==0.13.0). Di CI di-install
ke folder temp runner dan diteruskan lewat PYTHONPATH, bukan /tmp.

Exit code: 0 = semua bersih, 1 = ada temuan (termasuk file yang gagal
di-parse), 2 = tidak ada file yang diperiksa / argumen salah /
javalang belum terpasang. Nol file TIDAK PERNAH dianggap lolos, dan
temuan tidak lagi exit 0 seperti versi lama.
"""
import pathlib, re, sys

try:
    import javalang
    from javalang import tree as T
except ImportError:
    print('ERROR: paket javalang belum terpasang. '
          'Pasang: python3 -m pip install javalang==0.13.0',
          file=sys.stderr)
    sys.exit(2)


def _check_and_add(name, line, scopes, issues, fname, kind='DUP_LOCAL'):
    for sc in scopes:
        if name in sc:
            issues.append(f"{fname} {kind} {name} line {line} first {sc[name]}")
    if scopes:
        scopes[-1][name] = line


def _walk_children(items, scopes, issues, fname):
    if isinstance(items, list):
        for c in items:
            if isinstance(c, T.Node):
                walk(c, scopes, issues, fname)
    elif isinstance(items, T.Node):
        walk(items, scopes, issues, fname)


def walk(node, scopes, issues, fname):
    # scopes: list of dict name->line, Java: no redeclare in nested scope
    if isinstance(node, (T.MethodDeclaration, T.ConstructorDeclaration)):
        line = node.position.line if node.position else 0
        scopes = scopes + [{p.name: line for p in node.parameters}]
    elif isinstance(node, T.LambdaExpression):
        line = node.position.line if node.position else 0
        scopes = scopes + [{p.name: line for p in node.parameters if hasattr(p, 'name')}]
    elif isinstance(node, T.BlockStatement):
        scopes = scopes + [dict()]
    elif isinstance(node, T.ForStatement):
        for_scopes = scopes + [dict()]
        for child in node.children if hasattr(node, 'children') else []:
            _walk_children(child, for_scopes, issues, fname)
        return
    elif isinstance(node, T.TryStatement):
        # javalang stores try.block, catch.block, and finally_block as
        # Python lists (not BlockStatement), so push dedicated child
        # scopes here to avoid leaking locals across sibling blocks.
        try_scopes = scopes + [dict()]
        line = node.position.line if node.position else 0
        for r in (node.resources or []):
            for d in ([r] if hasattr(r, 'name') else r.declarators):
                _check_and_add(d.name, line, try_scopes, issues, fname)
        _walk_children(node.block, try_scopes, issues, fname)
        for catch in (node.catches or []):
            catch_scopes = scopes + [dict()]
            if catch.parameter is not None:
                cline = catch.parameter.position.line if catch.parameter.position else line
                _check_and_add(catch.parameter.name, cline, catch_scopes, issues, fname, 'DUP_CATCH')
            _walk_children(catch.block, catch_scopes, issues, fname)
        if node.finally_block:
            _walk_children(node.finally_block, scopes + [dict()], issues, fname)
        return
    elif isinstance(node, T.LocalVariableDeclaration):
        line = node.position.line if node.position else 0
        for d in node.declarators:
            _check_and_add(d.name, line, scopes, issues, fname)
    elif isinstance(node, T.CatchClauseParameter):
        line = node.position.line if node.position else 0
        for name in (node.types and [node.name] or []):
            _check_and_add(name, line, scopes, issues, fname, 'DUP_CATCH')
    for child in node.children if hasattr(node, 'children') else []:
        _walk_children(child, scopes, issues, fname)


# Hierarki exception yang dikenal harness. Catch checked exception yang
# tidak pernah terlempar dari try adalah error compile Java (run #11:
# catch (HttpError) di blok dispatch LcLocalApi, padahal tidak ada
# throw HttpError dan tidak ada method throws HttpError/Exception di
# try itu). Catch Exception/Throwable/RuntimeException selalu legal,
# jadi rule never-thrown hanya untuk exception checked yang didefinisikan
# lokal di file yang sama, yang throws-nya bisa dibuktikan dari file ini.
_KNOWN_PARENTS = {
    'Exception': 'Throwable', 'RuntimeException': 'Exception',
    'IOException': 'Exception', 'InterruptedException': 'Exception',
    'SocketTimeoutException': 'IOException',
    'NumberFormatException': 'RuntimeException',
    'RejectedExecutionException': 'RuntimeException',
    'IllegalArgumentException': 'RuntimeException',
    'IllegalStateException': 'RuntimeException',
    'NullPointerException': 'RuntimeException',
    'ClassCastException': 'RuntimeException',
    'UnsupportedOperationException': 'RuntimeException',
}


def _ancestors(name, parents):
    seen, cur = set(), parents.get(name)
    while cur and cur not in seen:
        seen.add(cur)
        cur = parents.get(cur)
    return seen


def _iter_nodes(items, skip_lambda=False):
    if isinstance(items, list):
        for c in items:
            yield from _iter_nodes(c, skip_lambda)
    elif isinstance(items, T.Node):
        if skip_lambda and isinstance(items, T.LambdaExpression):
            return
        yield items
        for child in items.children if hasattr(items, 'children') else []:
            yield from _iter_nodes(child, skip_lambda)


def audit_catches(cu, fname):
    """Catch checked lokal never-thrown, unreachable, multi-catch subclass."""
    issues = []
    parents = dict(_KNOWN_PARENTS)
    local = set()
    for _, node in cu.filter(T.ClassDeclaration):
        if node.extends is not None:
            parents[node.name] = node.extends.name
            local.add(node.name)
    checked_local = {
        n for n in local
        if 'Exception' in _ancestors(n, parents)
        and 'RuntimeException' not in _ancestors(n, parents)
    }
    method_throws = {}
    for _, node in cu.filter(T.MethodDeclaration):
        method_throws.setdefault(node.name, set()).update(node.throws or [])
    for _, node in cu.filter(T.TryStatement):
        line = node.position.line if node.position else 0
        catch_types = [list(c.parameter.types or [])
                       for c in (node.catches or []) if c.parameter]
        for types in catch_types:
            for a in types:
                for b in types:
                    if a != b and a in _ancestors(b, parents):
                        issues.append(
                            f"{fname} MULTICATCH_SUBCLASS {b} subclass "
                            f"{a} line {line}")
        flat = [(ci, t) for ci, types in enumerate(catch_types)
                for t in types]
        for i, (ci, earlier) in enumerate(flat):
            for cj, later in flat[i + 1:]:
                if ci != cj and (earlier == later
                                 or earlier in _ancestors(later, parents)):
                    issues.append(
                        f"{fname} UNREACHABLE_CATCH {later} sesudah "
                        f"{earlier} line {line}")
        wanted = [t for _, t in flat if t in checked_local]
        if not wanted:
            continue
        thrown, invoked = set(), set()
        for sub in _iter_nodes(node.block, skip_lambda=True):
            if isinstance(sub, T.ThrowStatement):
                for created in _iter_nodes(sub.expression):
                    if isinstance(created, T.ClassCreator):
                        thrown.add(created.type.name)
            elif isinstance(sub, T.MethodInvocation):
                invoked.add(sub.member)
        declared = set()
        for name in invoked:
            declared.update(method_throws.get(name, ()))
        for t in wanted:
            can_throw = (
                any(x == t or t in _ancestors(x, parents) for x in thrown)
                or any(x == t or x in _ancestors(t, parents)
                       for x in declared))
            if not can_throw:
                issues.append(
                    f"{fname} CATCH_NEVER_THROWN {t} line {line} "
                    f"(tidak ada throw {t} / method throws {t} atau "
                    f"superclass-nya di try)")
    return issues


def audit_lambda_captures(cu, fname):
    """Lambda/anonymous class menangkap lokal yang bukan effectively final.

    Java melarang capture variabel lokal/parameter yang di-assign lebih
    dari sekali (mis. `ServerSocket server = null; ... server = new
    ServerSocket(); () -> acceptLoop(server)` — error compile run
    Antigravity 2026-12-22, LcProxyForwarder.java:134). Effectively
    final = modifier final, atau tepat satu assignment (initializer
    deklarasi atau satu assignment sesudahnya) di seluruh method.
    """
    issues, captures = [], []

    class Frame:
        def __init__(self, kind):
            self.kind = kind  # method | lambda | anon
            self.locals = {}  # name -> [assigns, final, line]

    def declare(frame, name, assigns, final, line):
        frame.locals.setdefault(name, [assigns, final, line])

    def resolve(frames, name):
        for fr in reversed(frames):
            if name in fr.locals:
                return fr
        return None

    def visit(node, frames):
        if isinstance(node, list):
            for c in node:
                visit(c, frames)
            return
        if not isinstance(node, T.Node):
            return
        line = node.position.line if getattr(node, 'position', None) else 0
        if isinstance(node, (T.MethodDeclaration, T.ConstructorDeclaration)):
            fr = Frame('method')
            for p in node.parameters:
                declare(fr, p.name, 1, 'final' in (p.modifiers or []), line)
            visit(node.body, frames + [fr])
        elif isinstance(node, T.LambdaExpression):
            fr = Frame('lambda')
            for p in node.parameters:
                if hasattr(p, 'name'):
                    declare(fr, p.name, 1, False, line)
            visit(node.body, frames + [fr])
        elif isinstance(node, T.ClassCreator) and node.body:
            visit(node.arguments, frames)
            visit(node.body, frames + [Frame('anon')])
        elif isinstance(node, T.LocalVariableDeclaration):
            if frames:
                for d in node.declarators:
                    declare(frames[-1], d.name,
                            1 if d.initializer is not None else 0,
                            'final' in (node.modifiers or []), line)
                    visit(d.initializer, frames)
        elif isinstance(node, T.TryStatement):
            for r in (node.resources or []):
                for d in ([r] if hasattr(r, 'name') else r.declarators):
                    if frames:
                        declare(frames[-1], d.name, 1, True, line)
                    visit(getattr(d, 'initializer', None), frames)
            visit(node.block, frames)
            for catch in (node.catches or []):
                if catch.parameter is not None and frames:
                    names = catch.parameter.name
                    for nm in names if isinstance(names, list) else [names]:
                        declare(frames[-1], nm, 1, False, line)
                visit(catch.block, frames)
            visit(node.finally_block, frames)
        elif isinstance(node, T.Assignment):
            lhs = node.expressionl
            if isinstance(lhs, T.MemberReference) and not lhs.qualifier:
                fr = resolve(frames, lhs.member)
                if fr is not None:
                    fr.locals[lhs.member][0] += 1
            visit(node.value, frames)
            visit(getattr(lhs, 'selectors', None), frames)
        elif isinstance(node, T.MemberReference) and not node.qualifier:
            if frames and frames[-1].kind in ('lambda', 'anon'):
                shadowed = any(
                    fr.kind in ('lambda', 'anon') and node.member in fr.locals
                    for fr in frames)
                if not shadowed:
                    for fr in reversed(frames):
                        if fr.kind == 'method':
                            if node.member in fr.locals:
                                captures.append((fr, node.member, line))
                            break
            visit(node.selectors, frames)
        else:
            for child in node.children:
                visit(child, frames)

    visit(cu, [])
    seen = set()
    for fr, name, line in captures:
        assigns, final, decl_line = fr.locals[name]
        if not final and assigns != 1 and (name, decl_line) not in seen:
            seen.add((name, decl_line))
            issues.append(
                f"{fname} LAMBDA_CAPTURE_NOT_EFFECTIVELY_FINAL {name} "
                f"decl_line {decl_line} assigns {assigns} "
                f"capture_line {line}")
    return issues


def collect_java(argv):
    """Kembalikan (daftar Path .java, daftar pesan error argumen)."""
    if not argv:
        default_dir = (pathlib.Path(__file__).resolve().parent.parent
                       / 'chrome/android/java/src/org/chromium/chrome'
                         '/browser/lifechanger')
        if not default_dir.is_dir():
            return [], [f'tidak ada argumen dan folder default relatif '
                        f'script tidak ada: {default_dir}. '
                        f'Berikan folder/file .java sebagai argumen.']
        argv = [str(default_dir)]
    files, errors = [], []
    for arg in argv:
        p = pathlib.Path(arg)
        if p.is_dir():
            files.extend(sorted(p.glob('*.java')))
        elif p.is_file():
            files.append(p)
        else:
            errors.append(f'{arg}: bukan file/direktori yang ada')
    return files, errors


def audit_file(f):
    src = f.read_text(errors='ignore')
    issues = []
    try:
        cu = javalang.parse.parse(src)
    except Exception as e:  # parse gagal = temuan, bukan crash diam-diam
        return [f"{f.name} PARSE_ERROR {type(e).__name__}: {e}"]
    walk(cu, [], issues, f.name)
    issues.extend(audit_catches(cu, f.name))
    issues.extend(audit_lambda_captures(cu, f.name))
    # unused imports: name appears in code outside import lines, comments, and string literals
    raw_body = '\n'.join(l for l in src.split('\n') if not l.startswith('import '))
    _strip_re = re.compile(
        r'//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'',
        re.S,
    )
    body = _strip_re.sub(
        lambda m: '""' if m.group(0)[0] in ('"', "'") else ' ',
        raw_body,
    )
    for imp in cu.imports:
        name = imp.path.split('.')[-1]
        if not imp.wildcard and not re.search(r'\b' + name + r'\b', body):
            issues.append(f"{f.name} UNUSED_IMPORT {imp.path}")
    # unused private
    for _, node in cu.filter(T.MethodDeclaration):
        if 'private' in node.modifiers and len(re.findall(r'\b' + node.name + r'\s*\(', src)) < 2:
            issues.append(f"{f.name} UNUSED_PRIVATE_METHOD {node.name} line {node.position.line}")
    for _, node in cu.filter(T.FieldDeclaration):
        if 'private' in node.modifiers:
            for d in node.declarators:
                if len(re.findall(r'\b' + d.name + r'\b', src)) < 2:
                    issues.append(f"{f.name} UNUSED_PRIVATE_FIELD {d.name} line {node.position.line}")
    return issues


def main(argv):
    if argv and argv[0] in ('-h', '--help'):
        print(__doc__)
        return 0
    files, errors = collect_java(argv)
    for e in errors:
        print(f'ERROR: {e}', file=sys.stderr)
    if errors:
        return 2
    if not files:
        print('ERROR: tidak ada file .java yang diperiksa '
              f'(argumen: {argv}). Audit kosong tidak dianggap lolos.',
              file=sys.stderr)
        return 2
    print(f'Memeriksa {len(files)} file Java:')
    total = 0
    for f in files:
        issues = audit_file(f)
        total += len(issues)
        print('\n'.join(issues) if issues else f.name + ' clean')
    print(f'\nSelesai. {len(files)} file diperiksa, temuan: {total}')
    return 1 if total else 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
