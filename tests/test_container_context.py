"""Guard the source COPY boundary: explicit public files, never entire working directories."""
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[1]


class ContainerContextTests(unittest.TestCase):
    def allowed_files(self):
        rules = [line.strip() for line in (ROOT / '.containerignore').read_text().splitlines()
                 if line.strip() and not line.startswith('#')]
        self.assertEqual(rules[0], '*', 'the build context must deny files by default')
        allowed = []
        for rule in rules[1:]:
            self.assertTrue(rule.startswith('!'), rule)
            path = rule[1:]
            self.assertFalse(any(char in path for char in '*?[]\\'), f'only exact public files may be allowed: {rule}')
            self.assertFalse(PurePosixPath(path).is_absolute())
            self.assertNotIn('..', PurePosixPath(path).parts)
            self.assertTrue((ROOT / path).is_file(), f'allowlisted source file is missing: {path}')
            self.assertFalse((ROOT / path).is_symlink(), f'public source input must not redirect: {path}')
            allowed.append(path)
        self.assertEqual(len(allowed), len(set(allowed)), 'duplicate exceptions obscure the source boundary')
        return set(allowed)

    def test_context_is_an_exact_public_file_allowlist(self):
        self.assertEqual((ROOT / '.containerignore').read_bytes(), (ROOT / '.dockerignore').read_bytes(),
                         'Podman and Docker builds must use the same source boundary')
        allowed = self.allowed_files()
        self.assertEqual({path for path in allowed if path.startswith('distro/signing/')},
                         {'distro/signing/trust.json'})
        for path in allowed:
            self.assertTrue(path in {'LICENSE', 'NOTICE'} or path.startswith(
                ('omnilaunch/', 'bin/', 'distro/build/', 'distro/live/', 'distro/signing/')), path)
            self.assertNotIn(Path(path).suffix, {'.key', '.priv', '.pem', '.der', '.base64'})
        for sensitive in ('.git/config', '.env', '.venv/bin/python', '.github/workflows/distro.yml',
                          'cosign.key', 'MOK_KEY.base64', 'MOK_CERT.base64', 'omnilaunch-secure-boot/omnilaunch-mok.priv',
                          'omnilaunch/credentials.py', 'omnilaunch/__pycache__/cli.cpython-313.pyc',
                          'bin/.env', 'distro/build/private.key', 'distro/live/private.key',
                          'distro/signing/cosign.key', 'distro/signing/mok.priv', 'distro/signing/extra.json'):
            self.assertNotIn(sensitive, allowed)

    @unittest.skipUnless(shutil.which('git') and (ROOT / '.git').exists(), 'tracked source inventory requires Git checkout')
    def test_all_tracked_build_inputs_are_included(self):
        allowed = self.allowed_files()
        files = subprocess.check_output(['git', 'ls-files', '-z', '--', 'omnilaunch', 'bin',
                                         'distro/build', 'distro/live', 'distro/signing/trust.json',
                                         'LICENSE', 'NOTICE'], cwd=ROOT).decode().split('\0')
        required = {name for name in files if name}
        self.assertEqual(required - allowed, set(), 'add new public build inputs to .containerignore explicitly')

    def test_source_snapshot_is_shared_without_changing_build_gates(self):
        source = (ROOT / 'distro/Containerfile').read_text()
        copies = [line for line in source.splitlines() if line.startswith('COPY ')]
        self.assertEqual(copies, ['COPY distro/build/kernel.sh /tmp/kernel.sh', 'COPY . /src',
                                 'COPY distro/build /src/distro/build',
                                 'COPY --from=nvidia /out /tmp/nvidia', 'COPY --from=box64 /out /tmp/box64'])
        self.assertLess(source.index('RUN bash /tmp/kernel.sh'), source.index('FROM base AS source'))
        for stage in ('FROM source AS nvidia', 'FROM source AS box64', 'FROM source\n'):
            self.assertIn(stage, source)
        for command in ('bash /src/distro/build/nvidia-kmod.sh', 'bash /src/distro/build/box64.sh /src',
                        'bash /src/distro/build/drivers.sh', 'bash /src/distro/build/install-layer.sh --image /src',
                        'rm -rf /src /tmp/nvidia /tmp/box64', 'RUN bootc container lint'):
            self.assertIn(command, source)
        self.assertIn('--mount=type=secret,id=mok_key', source)
        self.assertIn('--mount=type=secret,id=mok_cert', source)
        self.assertIn('--mount=type=secret,id=github_token', source)
        self.assertIn('--mount=type=bind,from=rpm-source,source=/src,target=/src,ro', source)
        self.assertIn('--mount=type=bind,from=go-security,source=/out,target=/run/omnilaunch-rpms,ro', source)
        self.assertIn('bash /src/distro/build/rebuild-go-packages.sh /src /out', source)
        self.assertIn('python3 /src/distro/build/rebuild-go-packages.py install --output /run/omnilaunch-rpms', source)

    def test_rpm_inputs_remain_filtered_without_an_os_stage_dependency(self):
        source = (ROOT / 'distro/Containerfile').read_text()
        rpm_source = source.split('FROM scratch AS rpm-source\n', 1)[1].split('\nFROM ', 1)[0]
        self.assertIn('COPY distro/build /src/distro/build', rpm_source)
        security = source.split(' AS go-security\n', 1)[1].split('\nFROM ', 1)[0]
        self.assertIn('--mount=type=bind,from=rpm-source,source=/src,target=/src,ro', security)
        self.assertNotIn('from=source,', security)
        self.assertNotIn('from=base,', security)
        self.assertNotIn('type=bind,source=distro/build,', security)
        self.assertNotIn('type=secret', security)


if __name__ == '__main__':
    unittest.main()
