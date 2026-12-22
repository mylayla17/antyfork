#!/usr/bin/env python3
"""Audit pola API berisiko di patch Life Changer tanpa compile Chromium.

Latihan lokal dari error run #6/#7. Aturan dari pola nyata Chromium 159:
blink::String tidak assign dari std::string, tidak punya Left/Right/Mid,
JSONReader::Read butuh options, include harus langsung.

Portabel (BUG-05): tidak ada path absolut/home yang di-hardcode.
Pemakaian:
    python3 tools/audit_patch.py [DIR_PATCH | FILE.patch ...]

Tanpa argumen, folder patch dicari relatif terhadap file ini:
<repo>/tools/audit_patch.py -> <repo>/patches/. Jadi script jalan sama
di laptop maupun di CI (checkout patchset), dari cwd mana pun.

Argumen berupa direktori: kalau ada file `series` di dalamnya, yang
diaudit persis patch yang terdaftar di series (urutan sama dengan yang
di-apply workflow); patch terdaftar tapi file-nya hilang = gagal.
Tanpa `series`, diaudit `000*.patch` di direktori itu.
Argumen berupa file: file itu yang diaudit, nama bebas.

Exit code: 0 = bersih, 1 = ada masalah pasti, 2 = tidak ada file yang
diperiksa / argumen salah. Nol file TIDAK PERNAH dianggap lolos:
dulu glob ke path home yang tidak ada di CI menghasilkan daftar kosong
dan exit 0, jadi audit "lolos" tanpa memeriksa apa pun.
"""
import re, sys, pathlib

RULES = [
    (r'\.(Left|Right|Mid)\s*\(', 'blink String tidak punya Left/Right/Mid, pakai substr(pos,len)'),
    (r'->(device_id|group_id|label|name)\s*=\s*[a-z_]+\s*;',
     'assignment std::string ke blink::String, bungkus String::FromUtf8(...)'),
    (r'\bString\s*\(\s*[a-z_][a-z0-9_.]*\s*\)',
     'konstruktor String dari variabel, cek tipe; std::string harus FromUtf8'),
    (r'AtomicString\s*\(\s*[a-z_]',
     'AtomicString dari variabel, cek konversi'),
    (r'JSONReader::Read\([^,)]*\)',
     'JSONReader::Read butuh argumen options di 159'),
    (r'\.Utf8\(\)\s*==|==\s*\w+\.Utf8\(\)',
     'perbandingan Utf8 cek tipe'),
    (r'std::string\s*\([^)]*AsStringView\s*\(\s*\)',
     'blink StringView tidak bisa jadi std::string (run #10), pakai AsString().Utf8()'),
]
INCLUDE_NEEDS = [
    (r'std::vector', '<vector>'), (r'std::map', '<map>'),
    (r'std::set<', '<set>'), (r'std::optional', '<optional>'),
    (r'std::move', '<utility>'), (r'std::min|std::max', '<algorithm>'),
    (r'SIZE_MAX|uint64_t|int64_t', '<cstdint>'),
    (r'std::isfinite|std::sqrt|std::floor', '<cmath>'),
    (r'std::strtol|std::atoi', '<cstdlib>'),
    (r'std::memcpy|std::memset', '<cstring>'),
]


def collect_patches(argv):
    """Kembalikan (daftar Path patch, daftar pesan error argumen)."""
    if not argv:
        default_dir = pathlib.Path(__file__).resolve().parent.parent / 'patches'
        argv = [str(default_dir)]
    patches, errors = [], []
    for arg in argv:
        p = pathlib.Path(arg)
        if p.is_dir():
            series = p / 'series'
            if series.is_file():
                for line in series.read_text(errors='ignore').splitlines():
                    name = line.strip()
                    if not name or name.startswith('#'):
                        continue
                    f = p / name
                    if f.is_file():
                        patches.append(f)
                    else:
                        errors.append(f'{f}: terdaftar di series tapi file tidak ada')
            else:
                patches.extend(sorted(p.glob('000*.patch')))
        elif p.is_file():
            patches.append(p)
        else:
            errors.append(f'{arg}: bukan file/direktori yang ada')
    return patches, errors


def main(argv):
    if argv and argv[0] in ('-h', '--help'):
        print(__doc__)
        return 0
    patches, errors = collect_patches(argv)
    for e in errors:
        print(f'ERROR: {e}', file=sys.stderr)
    if errors:
        return 2
    if not patches:
        print('ERROR: tidak ada file patch yang diperiksa '
              f'(argumen: {argv or "default <repo>/patches"}). '
              'Audit kosong tidak dianggap lolos.', file=sys.stderr)
        return 2
    print(f'Memeriksa {len(patches)} file patch:')
    for patch in patches:
        print(f'  {patch}')
    problems = 0
    for patch in patches:
        cur, added = '', {}
        for i, line in enumerate(patch.read_text(errors='ignore').splitlines(), 1):
            if line.startswith('diff --git'):
                cur = line.split()[-1][2:]
            if not line.startswith('+') or line.startswith('+++'):
                continue
            s = line[1:]
            added.setdefault(cur, []).append((i, s))
            if cur.endswith(('.cc', '.h', '.mm')):
                for pat, msg in RULES:
                    if re.search(pat, s):
                        print(f'{patch.name}:{i} {cur}: {msg}\n  {s.strip()}')
                        problems += 1
        # include check per file touched (hanya baris tambahan yang terlihat;
        # include lama di file asli tidak terlihat, jadi ini peringatan)
        for cur, lines in added.items():
            if not cur.endswith(('.cc', '.h')):
                continue
            text = '\n'.join(s for _, s in lines)
            incs = set(re.findall(r'#include\s*(<[^>]+>)', text))
            for pat, inc in INCLUDE_NEEDS:
                if re.search(pat, text) and inc not in incs:
                    print(f'{patch.name} {cur}: PERINGATAN pakai {pat} tanpa include {inc} di patch (cek file asli)')
        # brace balance file baru
        for cur, lines in added.items():
            if cur.endswith(('.cc', '.h', '.java')):
                text = '\n'.join(s for _, s in lines)
                if text.count('{') != text.count('}'):
                    print(f'{patch.name} {cur}: kurung kurawal tambahan tidak seimbang '
                          f"({text.count('{')} vs {text.count('}')}, wajar bila patch parsial)")
    print(f'\nSelesai. {len(patches)} patch diperiksa, masalah pasti: {problems}')
    return 1 if problems else 0

if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
