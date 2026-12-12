#!/usr/bin/env python3
"""Build and stage libFuxiAppleID.dylib (and optional Absinthe relay config / fuxi-fpengine) for fuxi iOS 27."""
import argparse
import hashlib
import os
import json
import plistlib
import re
import shutil
import subprocess
from pathlib import Path

DEVICE = Path(__file__).resolve().parents[1]

MOBILE_GESTALT_TBD = """--- !tapi-tbd
tbd-version:     4
targets:         [ arm64-ios, arm64e-ios ]
install-name:    '/usr/lib/libMobileGestalt.dylib'
exports:
  - targets:         [ arm64-ios, arm64e-ios ]
    symbols:         [ _MGCopyAnswer ]
...
"""


def cdhash_of(binary: Path) -> str:
    detail = subprocess.run(
        ['codesign', '--display', '--verbose=4', str(binary)],
        check=True, capture_output=True, text=True,
    ).stderr
    match = re.search(r'^CDHash=([0-9a-f]{40})$', detail, re.M)
    if not match:
        raise SystemExit(f'signed binary has no CDHash: {binary}')
    return match.group(1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    parser.add_argument('target', choices=('ios27', 'ios', 'macos27'))
    parser.add_argument('--absinthe-relay', default='', help='Optional Mac Absinthe relay host[:port] written to etc/absinthe-relay.txt')
    parser.add_argument('--fpengine-bin', type=Path, default=None, help='Optional prebuilt arm64 fuxi-fpengine executable')
    parser.add_argument('--fp-engines-dir', type=Path, default=None, help='Optional directory containing libCoreADI.so / libstoreapi.so')
    parser.add_argument('--sapd-bin', type=Path, default=None, help='Optional prebuilt arm64 sapd executable')
    parser.add_argument('--sapd-home-dir', type=Path, default=None, help='Optional sapd-home directory for App Store SAP assets')
    args = parser.parse_args()

    out = args.output.resolve()
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True, exist_ok=True)

    if args.target == 'macos27':
        (out / 'report.json').write_text(json.dumps({'built': False, 'target': args.target, 'directories': {}}, indent=2) + '\n')
        return

    src = DEVICE / 'package/FuxiAppleID.mm'
    if not src.is_file():
        raise SystemExit(f'Missing {src}')

    sdk = subprocess.check_output(['xcrun', '--sdk', 'iphoneos', '--show-sdk-path'], text=True).strip()
    tbd = out / 'libMobileGestalt.tbd'
    tbd.write_text(MOBILE_GESTALT_TBD)

    lib_dir = out / 'lib'
    lib_dir.mkdir(parents=True, exist_ok=True)
    dylib = lib_dir / 'libFuxiAppleID.dylib'

    subprocess.run([
        'xcrun', 'clang++',
        '-target', 'arm64e-apple-ios27.0',
        '-isysroot', sdk,
        '-dynamiclib', '-O2', '-g0',
        '-Wall', '-Wextra', '-Wno-unused-function', '-Wno-unused-variable',
        '-fobjc-arc',
        '-Wl,-not_for_dyld_shared_cache',
        '-install_name', '/usr/lib/libFuxiAppleID.dylib',
        str(src), str(tbd),
        '-framework', 'Foundation',
        '-framework', 'Security',
        '-o', str(dylib),
    ], check=True)
    # 12-12 (Claude): FUXI_PREBUILT_APPLEID=<path> replaces the compiled dylib with a local prebuilt one (local test only; re-signed below)
    if os.environ.get('FUXI_PREBUILT_APPLEID'):
        shutil.copyfile(os.environ['FUXI_PREBUILT_APPLEID'], dylib)
    dylib.chmod(0o755)
    subprocess.run([
        'codesign', '--force', '--sign', '-', '--pagesize', '4096',
        '--identifier', 'org.unixnu.fuxi.appleid',
        str(dylib),
    ], check=True)
    subprocess.run(['codesign', '--verify', '--strict', str(dylib)], check=True)
    dylib_cdhash = cdhash_of(dylib)

    # 12-12 (Claude): libRedwoodStore.dylib, ported verbatim from hakios inject_store26.m.
    # Carries the ISAMSBagShim absinthe-requests fallback (fixes "bag did not contain request definitions").
    rw_src = Path(__file__).resolve().parent.parent / 'package' / 'RedwoodStore' / 'inject_store26.m'
    rw_dylib = lib_dir / 'libRedwoodStore.dylib'
    subprocess.run([
        'xcrun', 'clang',
        '-target', 'arm64e-apple-ios27.0',
        '-isysroot', sdk,
        '-dynamiclib', '-O2', '-g0', '-fobjc-arc',
        '-I', str(rw_src.parent),
        '-Wl,-not_for_dyld_shared_cache',
        '-install_name', '/usr/lib/libRedwoodStore.dylib',
        str(rw_src),
        '-framework', 'Foundation', '-framework', 'CoreFoundation', '-framework', 'Security',
        '-lpthread', '-o', str(rw_dylib),
    ], check=True)
    # 12-12 (Claude): FUXI_PREBUILT_REDWOOD=<path> replaces the compiled dylib with a local prebuilt one (local test only; re-signed below)
    if os.environ.get('FUXI_PREBUILT_REDWOOD'):
        shutil.copyfile(os.environ['FUXI_PREBUILT_REDWOOD'], rw_dylib)
    rw_dylib.chmod(0o755)
    subprocess.run([
        'codesign', '--force', '--sign', '-', '--pagesize', '4096',
        '--identifier', 'org.unixnu.fuxi.redwoodstore', str(rw_dylib),
    ], check=True)
    subprocess.run(['codesign', '--verify', '--strict', str(rw_dylib)], check=True)
    rw_cdhash = cdhash_of(rw_dylib)

    # Merged into bluetooth-lib/ -> union-mounted over /usr/lib by fuxi-bluetooth-runtime.patch.
    directories = {'bluetooth-lib': 'lib'}
    files = {
        'lib/libFuxiAppleID.dylib': hashlib.sha256(dylib.read_bytes()).hexdigest(),
        'lib/libRedwoodStore.dylib': hashlib.sha256(rw_dylib.read_bytes()).hexdigest(),
    }
    cdhashes = {'libFuxiAppleID.dylib': dylib_cdhash, 'libRedwoodStore.dylib': rw_cdhash}

    relay = args.absinthe_relay.strip()
    if relay:
        etc_dir = out / 'etc'
        etc_dir.mkdir(parents=True, exist_ok=True)
        relay_file = etc_dir / 'absinthe-relay.txt'
        relay_file.write_text(relay + '\n')
        directories['etc'] = 'etc'
        files['etc/absinthe-relay.txt'] = hashlib.sha256(relay_file.read_bytes()).hexdigest()

    if args.fpengine_bin is not None:
        fp_src = args.fpengine_bin.expanduser().resolve()
        if not fp_src.is_file():
            raise SystemExit(f'Missing fuxi-fpengine binary: {fp_src}')
        bin_dir = out / 'bin'
        bin_dir.mkdir(parents=True, exist_ok=True)
        fp_dst = bin_dir / 'fuxi-fpengine'
        shutil.copy2(fp_src, fp_dst)
        fp_dst.chmod(0o755)
        fp_ent = out / 'fpengine-entitlements.plist'
        fp_ent.write_bytes(plistlib.dumps({
            'com.apple.private.security.no-container': True,
            'dynamic-codesigning': True,
            'com.apple.security.cs.allow-jit': True,
            'com.apple.security.cs.allow-unsigned-executable-memory': True,
        }))
        subprocess.run([
            'codesign', '--force', '--sign', '-', '--pagesize', '4096',
            '--identifier', 'org.unixnu.fuxi.fpengine',
            '--entitlements', str(fp_ent),
            str(fp_dst),
        ], check=True)
        subprocess.run(['codesign', '--verify', '--strict', str(fp_dst)], check=True)
        cdhashes['fuxi-fpengine'] = cdhash_of(fp_dst)
        directories['wifi-bin'] = 'bin'
        files['bin/fuxi-fpengine'] = hashlib.sha256(fp_dst.read_bytes()).hexdigest()

        daemons_dir = out / 'daemons'
        daemons_dir.mkdir(parents=True, exist_ok=True)
        job = {
            'Label': 'org.unixnu.fuxi.fpengine',
            'ProgramArguments': [
                '/usr/libexec/fuxi-fpengine',
                '--lib-dir', '/private/var/ngpu/fp-engines',
                '--adi-dir', '/private/var/db/fuxi-adi',
            ],
            'RunAtLoad': True,
            'KeepAlive': True,
            'ThrottleInterval': 5,
            'UserName': 'root',
        }
        job_path = daemons_dir / 'org.unixnu.fuxi.fpengine.plist'
        job_path.write_bytes(plistlib.dumps(job))
        directories['daemons'] = 'daemons'
        files['daemons/org.unixnu.fuxi.fpengine.plist'] = hashlib.sha256(job_path.read_bytes()).hexdigest()

    if args.fp_engines_dir is not None:
        eng_src = args.fp_engines_dir.expanduser().resolve()
        if not eng_src.is_dir():
            raise SystemExit(f'Missing fp-engines directory: {eng_src}')
        eng_dst = out / 'fp-engines'
        shutil.copytree(eng_src, eng_dst)
        directories['fp-engines'] = 'fp-engines'
        for p in sorted(x for x in eng_dst.rglob('*') if x.is_file()):
            files[f'fp-engines/{p.relative_to(eng_dst).as_posix()}'] = hashlib.sha256(p.read_bytes()).hexdigest()
    if args.sapd_bin is not None:
        sapd_src = args.sapd_bin.expanduser().resolve()
        if not sapd_src.is_file():
            raise SystemExit(f'Missing sapd binary: {sapd_src}')
        bin_dir = out / 'bin'
        bin_dir.mkdir(parents=True, exist_ok=True)
        sapd_dst = bin_dir / 'sapd'
        shutil.copy2(sapd_src, sapd_dst)
        sapd_dst.chmod(0o755)
        sapd_ent = out / 'sapd-entitlements.plist'
        sapd_ent.write_bytes(plistlib.dumps({
            'com.apple.private.security.no-container': True,
            'dynamic-codesigning': True,
            'com.apple.security.cs.allow-jit': True,
            'com.apple.security.cs.allow-unsigned-executable-memory': True,
        }))
        subprocess.run([
            'codesign', '--force', '--sign', '-', '--pagesize', '4096',
            '--identifier', 'org.unixnu.fuxi.sapd',
            '--entitlements', str(sapd_ent),
            str(sapd_dst),
        ], check=True)
        subprocess.run(['codesign', '--verify', '--strict', str(sapd_dst)], check=True)
        cdhashes['sapd'] = cdhash_of(sapd_dst)
        directories['wifi-bin'] = 'bin'
        files['bin/sapd'] = hashlib.sha256(sapd_dst.read_bytes()).hexdigest()
    if args.sapd_home_dir is not None:
        sh_src = args.sapd_home_dir.expanduser().resolve()
        if not sh_src.is_dir():
            raise SystemExit(f'Missing sapd-home directory: {sh_src}')
        sh_dst = out / 'sapd-home'
        shutil.copytree(sh_src, sh_dst, dirs_exist_ok=True)
        directories['sapd-home'] = 'sapd-home'
        for p in sorted(x for x in sh_dst.rglob('*') if x.is_file()):
            p.chmod(0o644)
            files[f'sapd-home/{p.relative_to(sh_dst).as_posix()}'] = hashlib.sha256(p.read_bytes()).hexdigest()

    report = {
        'built': True,
        'target': args.target,
        'cdhashes': cdhashes,
        'directories': directories,
        'files': files,
        'absinthe_relay': relay,
    }
    (out / 'report.json').write_text(json.dumps(report, indent=2) + '\n')
    print(f'Staged Apple ID compatibility runtime: {out}; libFuxiAppleID CDHash {dylib_cdhash}')


if __name__ == '__main__':
    main()
