#!/usr/bin/env python3
"""Offline payload tests. ARM headers are fixtures, not runnable device proof."""
import argparse
import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import textwrap
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location('package', Path(__file__).with_name('package-acurast.py'))
package = importlib.util.module_from_spec(spec)
spec.loader.exec_module(package)
spec = importlib.util.spec_from_file_location('release', Path(__file__).with_name('fill-release.py'))
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)


class PackageTests(unittest.TestCase):
    def fixture(self, root):
        header = b'\x7fELF\x02\x01' + bytes(12) + b'\xb7\x00'
        (root / 'plumage').write_bytes(header)
        (root / 'server').mkdir()
        (root / 'server' / 'llama-server').write_bytes(header)
        (root / 'server' / 'libllama.so').write_bytes(b'library')
        (root / 'model').write_bytes(b'GGUF-substitute')
        return argparse.Namespace(
            plumage=root / 'plumage', server_dir=root / 'server', server_revision='a' * 40,
            model=root / 'model', model_profile=None, model_sha256=package.digest(root / 'model'),
            model_repository='fixture/model', model_revision='b' * 40, model_license='fixture',
            model_label='offline', threads=1, min_available_memory_mib=512, out=root / 'one.tar.gz',
            cloudflared=None,
        )

    def test_fixture_pack_is_deterministic_and_carries_the_fixed_peer(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            args = self.fixture(root)
            package.build(args)
            first = package.digest(args.out)
            args.out = root / 'two.tar.gz'
            package.build(args)
            self.assertEqual(first, package.digest(args.out))
            with tarfile.open(args.out) as archive:
                names = set(archive.getnames())
                self.assertTrue({'bin/plumage', 'server/llama-server', 'deployment.json', 'peer.json'} <= names)
                self.assertEqual(archive.getmember('bin/plumage').mode, 0o755)
                peer = json.load(archive.extractfile('peer.json'))
                deployment = json.load(archive.extractfile('deployment.json'))
                for item in deployment['server_files']:
                    data = archive.extractfile(item['path']).read()
                    self.assertEqual(item['sha256'], hashlib.sha256(data).hexdigest())
                    self.assertEqual(item['bytes'], len(data))
            self.assertEqual(peer['listen'], '[::]:8841')
            self.assertEqual(peer['inference_timeout_seconds'], 1200)
            self.assertEqual(peer['activation_interval_ms'], 600000)
            self.assertEqual(peer['model_url'], 'http://127.0.0.1:8081/')
            self.assertEqual(peer['data_dir'], 'state/data')
            self.assertEqual(peer['site_dir'], 'state/site')
            self.assertEqual(peer['clock'], {'real_start_ms': 0, 'sim_start_ms': 0, 'speed': 1})
            self.assertIsNone(peer['last_day'])
            self.assertEqual(peer['liskov'], {'site_listen': '127.0.0.1:8840'})
            for key in package.FORBIDDEN_PEER_KEYS:
                self.assertNotIn(key, peer)
            self.assertEqual(deployment['peer_config'], 'peer.json')
            self.assertEqual(deployment['peer']['path'], 'bin/plumage')
            self.assertEqual(deployment['model_port'], 8081)
            self.assertEqual(deployment['context_tokens'], 4096)
            self.assertEqual(deployment['cache_ram_mib'], 1024)
            self.assertEqual(deployment['reserved_ports'], [8840, 8841])
            self.assertNotIn('embedding', deployment)
            self.assertNotIn('cloudflared', deployment)
            self.assertNotIn('token', json.dumps(peer))
            with self.assertRaises(FileExistsError):
                package.build(args)
            self.assertEqual(first, package.digest(args.out))

    def test_unknown_launcher_key_is_refused(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            args = self.fixture(root)
            original = package.fixed_peer

            def bad(cloud):
                peer = original(cloud)
                peer['render_tokens'] = 4096
                return peer

            package.fixed_peer = bad
            try:
                with self.assertRaises(SystemExit) as refused:
                    package.build(args)
                self.assertIn('render_tokens', str(refused.exception))
                self.assertFalse(args.out.exists())
            finally:
                package.fixed_peer = original

    def test_cloudflared_blocks_must_match_and_carry_no_secret(self):
        with self.assertRaisesRegex(ValueError, 'differs'):
            package.require_same_cloudflared(
                {'liskov': {'cloudflared': {'protocol': 'auto'}}},
                {'cloudflared': {'protocol': 'quic'}},
            )
        peer = package.fixed_peer(None)
        peer['token'] = 'must-never-ship'
        with self.assertRaisesRegex(ValueError, 'token'):
            package.require_public_peer(peer)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            args = self.fixture(root)
            args.cloudflared = root / 'plumage'
            args.cloudflared_sha256 = package.digest(args.cloudflared)
            args.cloudflared_metrics = '127.0.0.1:20241'
            args.cloudflared_protocol = 'quic'
            args.cloudflared_ca_bundle = root / 'ca.pem'
            args.cloudflared_ca_bundle.write_text('-----BEGIN CERTIFICATE-----\nfixture\n-----END CERTIFICATE-----\n')
            package.build(args)
            with tarfile.open(args.out) as archive:
                packed_peer = json.load(archive.extractfile('peer.json'))
                deployment = json.load(archive.extractfile('deployment.json'))
                self.assertEqual(packed_peer['liskov']['cloudflared'], deployment['cloudflared'])
                self.assertNotIn('token', json.dumps(packed_peer))
                self.assertEqual(deployment['cloudflared']['binary']['sha256'], args.cloudflared_sha256)
                self.assertEqual(deployment['cloudflared']['protocol'], 'quic')
                self.assertEqual(archive.getmember('bin/cloudflared').mode, 0o755)
                self.assertEqual(len(deployment['extra_files']), 2)
            args.out = root / 'bad.tar.gz'
            args.cloudflared_metrics = '0.0.0.0:20241'
            with self.assertRaisesRegex(ValueError, 'loopback'):
                package.build(args)
            self.assertFalse(args.out.exists())

    def test_pinned_profile_references_weights_and_packs_no_gguf(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            args = self.fixture(root)
            args.model_profile = 'offline-profile'
            package.MODEL_PROFILES['offline-profile'] = {
                'repository': args.model_repository, 'revision': args.model_revision,
                'filename': 'fixture.gguf', 'sha256': args.model_sha256,
                'bytes': args.model.stat().st_size,
            }
            try:
                package.build(args)
                with tarfile.open(args.out) as archive:
                    self.assertFalse(any(name.endswith('.gguf') for name in archive.getnames()))
                    deployment = json.load(archive.extractfile('deployment.json'))
                    self.assertIn(args.model_revision, deployment['model']['url'])
                    self.assertEqual(deployment['model']['sha256'], args.model_sha256)
                    self.assertNotIn('embedding', deployment)
            finally:
                del package.MODEL_PROFILES['offline-profile']

    def test_wrong_target_and_corrupt_model_are_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            args = self.fixture(root)
            args.model_sha256 = '0' * 64
            with self.assertRaisesRegex(ValueError, 'checksum'):
                package.build(args)
            self.assertFalse(args.out.exists())
            (root / 'plumage').write_bytes(b'host executable')
            with self.assertRaisesRegex(ValueError, 'AArch64'):
                package.build(args)

    def test_workflow_pins_the_4b_profile_without_embeddings_or_secrets(self):
        workflow = (Path(__file__).resolve().parents[1] / '.github' / 'workflows' / 'plumage-payload.yml').read_text()
        profile = package.MODEL_PROFILES['qwen35-4b']
        self.assertEqual(profile['bytes'], 2740937888)
        self.assertIn(profile['sha256'], workflow)
        self.assertIn(profile['revision'], workflow)
        self.assertIn(profile['repository'], workflow)
        self.assertIn('--model-profile qwen35-4b', workflow)
        self.assertIn('LISKOV_PLUMAGE_BUILD_COMMIT', workflow)
        self.assertIn('plumage.payload-identity.v1', workflow)
        self.assertIn('default: "4096"', workflow)
        self.assertIn('default: true', workflow)
        self.assertNotIn('--with-embeddings', workflow)
        self.assertNotIn('secrets.', workflow)
        self.assertNotIn('peer-id:', workflow)
        self.assertIn('LISKOV_PLUMAGE_CLOUDFLARED_VERSION:', workflow)
        self.assertNotIn('\n  CLOUDFLARED_VERSION:', workflow)
        image = (Path(__file__).resolve().parents[1] / '.github/workflows/plumage-runtime-image.yml').read_text()
        self.assertIn('LISKOV_PLUMAGE_ARTIFACT_DIGEST:', image)
        self.assertNotIn('\n      ARTIFACT_DIGEST:', image)
        setup = workflow.split('          connector=()\n', 1)[1].split('          python3 scripts/package-acurast.py', 1)[0]
        for enabled in (False, True):
            env = dict(
                os.environ,
                LISKOV_PLUMAGE_CLOUDFLARED=str(enabled).lower(),
                LISKOV_PLUMAGE_CLOUDFLARED_SHA256='abc',
                LISKOV_PLUMAGE_CLOUDFLARED_PROTOCOL='http2',
            )
            flag = subprocess.check_output(
                ['bash', '-eu', '-c', 'connector=()\n' + setup + '\nprintf "%s\\n" "${connector[*]}"'],
                env=env, text=True)
            if enabled:
                self.assertIn('--cloudflared-protocol', flag)
                self.assertIn('http2', flag)
            else:
                self.assertEqual(flag.strip(), '')


class ReleaseBindingTests(unittest.TestCase):
    policy_path = Path(__file__).resolve().parents[1] / '.liskov' / 'plumage.v6.json'
    script = Path(__file__).resolve().with_name('fill-release.py')

    def identity(self, root, connector):
        path = root / 'payload-identity.json'
        path.write_text(json.dumps({
            'format': 'plumage.payload-identity.v1', 'sha256': 'a' * 64, 'bytes': 7, 'cloudflared': connector,
            'parts': [
                {'url': 'https://gateway.example/ipfs/one', 'sha256': 'b' * 64, 'bytes': 3},
                {'url': 'https://gateway.example/ipfs/two', 'sha256': 'c' * 64, 'bytes': 4},
            ],
        }))
        return release.identity_from_file(path)

    def policy(self):
        return json.loads(self.policy_path.read_text())

    def test_fill_writes_only_the_five_payload_variables_of_the_source_release(self):
        policy = self.policy()
        release.require_source_release(policy)
        release.assert_filled(policy)
        with tempfile.TemporaryDirectory() as temp:
            identity = self.identity(Path(temp), {'token_env': 'LISKOV_PLUMAGE_CLOUDFLARED_TOKEN'})
            filled = release.fill(self.policy(), identity)
        self.assertEqual(filled['release'], {'mode': 'source'})
        values = {item['name']: item['value'] for item in filled['configuration']['variables']}
        self.assertEqual(values['LISKOV_PLUMAGE_HOME'], '/app')
        self.assertEqual(values['LISKOV_PLUMAGE_PAYLOAD_URL'], 'https://gateway.example/ipfs/one https://gateway.example/ipfs/two')
        self.assertEqual(values['LISKOV_PLUMAGE_PAYLOAD_SHA256'], 'a' * 64)
        self.assertEqual(values['LISKOV_PLUMAGE_PAYLOAD_BYTES'], '7')
        self.assertEqual(values['LISKOV_PLUMAGE_PAYLOAD_PART_SHA256'], f"{'b' * 64} {'c' * 64}")
        self.assertEqual(values['LISKOV_PLUMAGE_PAYLOAD_PART_BYTES'], '3 4')
        self.assertEqual(filled['configuration']['secrets'], policy['configuration']['secrets'])
        for key in policy:
            if key != 'configuration':
                self.assertEqual(filled[key], policy[key], key)
        self.assertEqual(len(release.VARIABLES), 5)

    def test_fill_refuses_a_pinned_or_v5_document_an_undelivered_connector_and_an_empty_variable(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            identity = self.identity(root, {'token_env': 'LISKOV_PLUMAGE_CLOUDFLARED_TOKEN'})
            for bad in ({'mode': 'pinned', 'artifact': {'digest': 'sha256:' + 'f' * 64}},
                        {'mode': 'source', 'artifact': {'digest': 'sha256:' + 'f' * 64}}):
                document = self.policy()
                document['release'] = bad
                with self.assertRaisesRegex(ValueError, 'source release'):
                    release.fill(document, identity)
            document = self.policy()
            document['schemaVersion'] = 5
            with self.assertRaisesRegex(ValueError, 'V6'):
                release.fill(document, identity)
            bare = {'schema': 'proof.liskov.application-manifest', 'schemaVersion': 6, 'release': {'mode': 'source'},
                    'configuration': {'variables': [], 'secrets': []}}
            with self.assertRaisesRegex(ValueError, 'declare a secret'):
                release.fill(bare, identity)
            with self.assertRaisesRegex(ValueError, 'unknown connector'):
                self.identity(root, {'token_env': 'TUNNEL_TOKEN'})
        document = self.policy()
        for item in document['configuration']['variables']:
            if item['name'] == 'LISKOV_PLUMAGE_PAYLOAD_SHA256':
                item['value'] = ' '
        with self.assertRaisesRegex(ValueError, 'empty payload variable'):
            release.assert_filled(document)

    def test_cli_binds_a_payload_without_a_digest_and_leaves_a_refused_file_unchanged(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            self.identity(root, {'token_env': 'LISKOV_PLUMAGE_CLOUDFLARED_TOKEN'})
            identity_path = str(root / 'payload-identity.json')
            copy = root / 'plumage.v6.json'
            copy.write_text(self.policy_path.read_text())
            before = copy.read_text()
            digest_flag = subprocess.run(
                [sys.executable, str(self.script), '--file', str(copy), '--artifact-digest', 'sha256:' + 'ab' * 32,
                 '--payload-identity', identity_path],
                capture_output=True, text=True)
            self.assertNotEqual(digest_flag.returncode, 0)
            self.assertEqual(copy.read_text(), before)
            pinned = root / 'pinned.json'
            document = self.policy()
            document['release'] = {'mode': 'pinned', 'artifact': {'digest': 'sha256:' + 'ab' * 32}}
            pinned.write_text(json.dumps(document, indent=2) + '\n')
            pinned_before = pinned.read_text()
            refused = subprocess.run(
                [sys.executable, str(self.script), '--file', str(pinned), '--payload-identity', identity_path],
                capture_output=True, text=True)
            self.assertNotEqual(refused.returncode, 0)
            self.assertIn('source release', refused.stderr)
            self.assertEqual(pinned.read_text(), pinned_before)
            out = root / 'filled.json'
            bound = subprocess.run(
                [sys.executable, str(self.script), '--file', str(copy), '--out', str(out), '--payload-identity', identity_path],
                capture_output=True, text=True)
            self.assertEqual(bound.returncode, 0, bound.stderr)
            self.assertEqual(copy.read_text(), before)
            written = json.loads(out.read_text())
            self.assertEqual(written['release'], {'mode': 'source'})
            self.assertEqual(out.read_text(), json.dumps(written, indent=2) + '\n')
            written_values = {item['name']: item['value'] for item in written['configuration']['variables']}
            self.assertEqual(written_values['LISKOV_PLUMAGE_PAYLOAD_BYTES'], '7')
            single = subprocess.run(
                [sys.executable, str(self.script), '--file', str(copy), '--out', str(root / 'single.json'),
                 '--payload-url', 'https://gateway.example/ipfs/whole', '--payload-sha256', 'd' * 64, '--payload-bytes', '9'],
                capture_output=True, text=True)
            self.assertEqual(single.returncode, 0, single.stderr)
            single_values = {item['name']: item['value'] for item in json.loads((root / 'single.json').read_text())['configuration']['variables']}
            self.assertEqual(single_values['LISKOV_PLUMAGE_PAYLOAD_PART_SHA256'], 'd' * 64)
            self.assertEqual(single_values['LISKOV_PLUMAGE_PAYLOAD_PART_BYTES'], '9')


class BuildDocumentTests(unittest.TestCase):
    """One committed V6 document is both the image build input and the published policy."""
    root = Path(__file__).resolve().parent.parent
    workflow_path = root / '.github' / 'workflows' / 'plumage-runtime-image.yml'

    def document(self, name):
        return json.loads((self.root / '.liskov' / name).read_text())

    def test_policy_is_the_v6_source_release_and_no_v5_build_document_remains(self):
        self.assertEqual(sorted(path.name for path in (self.root / '.liskov').glob('*.json')),
                         ['image-launcher-fields.json', 'plumage.v6.json'])
        policy = self.document('plumage.v6.json')
        self.assertEqual(policy['schema'], 'proof.liskov.application-manifest')
        self.assertEqual(policy['schemaVersion'], 6)
        self.assertEqual(policy['release'], {'mode': 'source'})
        self.assertEqual(policy['applicationId'], 'plumage')
        self.assertEqual(policy['runtime']['entrypoint'], {'executable': '/usr/local/bin/plumage', 'args': ['launch']})
        self.assertEqual(policy['deployment']['jobs'], 6)
        self.assertEqual(policy['deployment']['schedule']['duration'], '2h')
        self.assertEqual(policy['deployment']['spend'], {
            'unit': 'service_credit_micros', 'perJob': '200000',
            'rate': {'amount': '15000000', 'window': '1d'},
        })
        self.assertEqual(policy['deployment']['placement']['minimums'], {'memory': '8GiB', 'storage': '8GiB'})
        selection = policy['deployment']['placement']['processorSelection']
        self.assertEqual(selection['mode'], 'exact')
        # 40 phones with a reachable inbound IPv6 verdict, none shared with
        # Planetarium's list; 5D58Rc8t… left out after 14 fatals in 158 runs.
        self.assertEqual(len(selection['processorIds']), 40)
        self.assertEqual(len(set(selection['processorIds'])), 40)
        self.assertNotIn('5D58Rc8tXKWyZRGU3CTSW9iuckfVMT8d5qMPcDuEoatnxcaT', selection['processorIds'])
        self.assertTrue(policy['observability']['logs']['enabled'])
        self.assertEqual(policy['access']['ssh']['provider']['kind'], 'liskov_managed')
        names = [item['name'] for item in policy['configuration']['variables']]
        self.assertEqual(names, ['LISKOV_PLUMAGE_HOME', *release.VARIABLES])
        for item in policy['configuration']['variables'][1:]:
            self.assertTrue(item['value'], item['name'])

    def test_image_workflow_builds_the_policy_on_every_push_to_main(self):
        workflow = self.workflow_path.read_text()
        self.assertIn('cargo-runtime-image.yml@v2', workflow)
        self.assertIn('application-id: plumage', workflow)
        self.assertIn('manifest-path: .liskov/plumage.v6.json', workflow)
        self.assertNotIn('source.v5', workflow)
        self.assertIn('binary-name: plumage', workflow)
        self.assertIn('install-path: /usr/local/bin/plumage', workflow)
        self.assertIn('base-image-sha256: 0639e88db6b46cef6091acafe35dfb1b59c5e354463d969f1a9509451d118377', workflow)
        self.assertNotIn('secrets.', workflow)
        self.assertIn('\non:\n  push:\n    branches: [main]\n    paths:\n', workflow)
        self.assertIn('\n  workflow_dispatch:\n', workflow)
        for path in ('src/**', 'assets/**', 'Cargo.toml', 'Cargo.lock', 'rust-toolchain.toml',
                     '.liskov/plumage.v6.json', '.github/workflows/plumage-runtime-image.yml'):
            self.assertIn(f'\n      - {path}\n', workflow)
        self.assertIn('\nconcurrency:\n  group: liskov-publish-plumage\n  cancel-in-progress: false\n', workflow)

    def job_blocks(self, workflow):
        lines = workflow.splitlines()
        start = lines.index('jobs:')
        jobs = {}
        name = None
        for line in lines[start + 1:]:
            if line and not line.startswith(' '):
                break
            if line.startswith('  ') and not line.startswith('    ') and line.endswith(':'):
                name = line.strip()[:-1]
                jobs[name] = []
                continue
            if name is not None:
                jobs[name].append(line)
        return jobs

    def job_field(self, block, field):
        prefix = f'    {field}:'
        for line in block:
            if line.startswith(prefix):
                return line.split(':', 1)[1].strip()
        self.fail(f'job has no {field}')

    def nested_fields(self, block, field):
        values = {}
        capturing = False
        for line in block:
            if line.startswith(f'    {field}:'):
                capturing = True
                continue
            if not capturing:
                continue
            if line.startswith('      ') and ':' in line:
                key, _, value = line.strip().partition(':')
                values[key] = value.strip()
                continue
            if line.startswith('    '):
                break
        return values

    def test_publish_job_runs_only_when_workflow_publishing_is_on(self):
        workflow = self.workflow_path.read_text()
        self.assertIn('\non:\n  push:\n    branches: [main]\n    paths:\n', workflow)
        self.assertIn('\n  workflow_dispatch:\n', workflow)
        self.assertIn('\nconcurrency:\n  group: liskov-publish-plumage\n  cancel-in-progress: false\n', workflow)
        self.assertIn('BKLG-20261217-n1fg', workflow)
        blocks = self.job_blocks(workflow)
        self.assertEqual(set(blocks), {'image', 'evidence', 'publish'})
        for name, block in blocks.items():
            self.assertEqual(self.job_field(block, 'if'), "vars.LISKOV_WORKFLOW_PUBLISH == 'on'", name)
        image = '\n'.join(blocks['image'])
        self.assertIn('manifest-path: .liskov/plumage.v6.json', image)
        publish = blocks['publish']
        self.assertEqual(self.job_field(publish, 'needs'), 'image')
        self.assertEqual(self.nested_fields(publish, 'permissions').get('id-token'), 'write')
        publish_text = '\n'.join(publish)
        self.assertIn('ref: ${{ github.sha }}', publish_text)
        self.assertIn('proof-computer/liskov-github-actions/actions/policy-publish@v2', publish_text)
        self.assertIn('application-id: plumage', publish_text)
        self.assertIn('manifest-path: .liskov/plumage.v6.json', publish_text)
        self.assertIn('artifact-digest: ${{ needs.image.outputs.artifact-digest }}', publish_text)
        policy = self.document('plumage.v6.json')
        self.assertEqual(policy['release'].get('mode'), 'source')
        self.assertNotIn('artifact', policy['release'])

    def evidence_script(self):
        workflow = self.workflow_path.read_text()
        body = workflow.split("Print the build's publication evidence\n        run: |\n", 1)[1]
        lines = []
        for line in body.splitlines():
            if line.strip() and not line.startswith(' ' * 10):
                break
            lines.append(line)
        return textwrap.dedent('\n'.join(lines))

    def test_evidence_job_records_the_build_the_publish_job_releases(self):
        script = self.evidence_script()
        self.assertNotIn('${{', script)
        self.assertNotIn('policy publish', script)
        digest = 'sha256:' + 'ab' * 32
        outputs = {
            'LISKOV_PLUMAGE_MANIFEST_PATH': '.liskov/plumage.v6.json',
            'LISKOV_PLUMAGE_ARTIFACT_DIGEST': digest,
            'LISKOV_PLUMAGE_SOURCE_REPOSITORY': 'proof-computer/plumage',
            'LISKOV_PLUMAGE_SOURCE_REF': 'refs/heads/main',
            'LISKOV_PLUMAGE_SOURCE_COMMIT': 'c' * 40,
            'LISKOV_PLUMAGE_SOURCE_WORKFLOW_IDENTITY': 'proof-computer/plumage/.github/workflows/plumage-runtime-image.yml@refs/heads/main',
            'LISKOV_PLUMAGE_BINDING_REVISION': '4',
            'LISKOV_PLUMAGE_REVOCATION_EPOCH': '1',
        }
        with tempfile.TemporaryDirectory() as temp:
            summary = Path(temp) / 'summary.md'
            env = dict(os.environ, GITHUB_STEP_SUMMARY=str(summary), **outputs)
            printed = subprocess.run(['bash', '-e', '-c', script], env=env, capture_output=True, text=True)
            self.assertEqual(printed.returncode, 0, printed.stderr)
            self.assertEqual(printed.stdout.strip(), digest)
            text = summary.read_text()
            self.assertIn(digest, text)
            self.assertIn('Job `publish`', text)
            self.assertNotIn('Nothing was published', text)
            self.assertNotIn('policy publish', text)
            summary.write_text('')
            env['LISKOV_PLUMAGE_BINDING_REVISION'] = ''
            missing = subprocess.run(['bash', '-e', '-c', script], env=env, capture_output=True, text=True)
            self.assertNotEqual(missing.returncode, 0)
            self.assertEqual(summary.read_text(), '')


if __name__ == '__main__':
    unittest.main()
