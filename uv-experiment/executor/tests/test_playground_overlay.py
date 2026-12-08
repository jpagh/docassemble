"""Playground isolation boundary: real catalog/validation with confined install IO."""
import builtins
import os
import shutil
import zipfile
from pathlib import Path

import pytest
from playground_overlay_fixture import ROOT, adapter, load, wheel


@pytest.fixture(autouse=True)
def application_roots(monkeypatch):
    import sys
    from types import SimpleNamespace
    monkeypatch.setitem(sys.modules, 'docassemble.webapp.config', SimpleNamespace(
        UPLOAD_DIRECTORY='/usr/share/docassemble/files', PACKAGE_DIRECTORY='/usr/share/docassemble/local3.14',
        FULL_PACKAGE_DIRECTORY='/usr/share/docassemble/local3.14/lib/python3.14/site-packages'))


@pytest.fixture
def overlay(tmp_path, monkeypatch):
    module = adapter()
    root = tmp_path / 'scratch'
    root.mkdir(mode=0o700)
    monkeypatch.setenv('DA_PLAYGROUND_OVERLAY_ENABLED', 'true')
    monkeypatch.setenv('DA_PLAYGROUND_SITE', str(root))
    instance = module.Overlay(owner_uid=os.getuid(), sites=[])
    return module, instance


@pytest.mark.parametrize('flag', [None, '', 'false', 'TRUE', '1'])
def test_playground_overlay_disabled_default_no_write(tmp_path, monkeypatch, flag):
    module = adapter()
    if flag is None:
        monkeypatch.delenv('DA_PLAYGROUND_OVERLAY_ENABLED', raising=False)
    else:
        monkeypatch.setenv('DA_PLAYGROUND_OVERLAY_ENABLED', flag)
    monkeypatch.setenv('DA_PLAYGROUND_SITE', str(tmp_path / 'missing'))
    with pytest.raises(module.OverlayRefusal, match='disabled'):
        module.Overlay()
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize('location', ['', 'relative', 'missing', 'runtime', 'symlink', 'permissions'])
def test_playground_overlay_unconfigured_no_fallback_or_writes(tmp_path, monkeypatch, location):
    module = adapter()
    monkeypatch.setenv('DA_PLAYGROUND_OVERLAY_ENABLED', 'true')
    root = tmp_path / 'scratch'
    root.mkdir(mode=0o700)
    runtime = tmp_path / 'runtime'
    runtime.mkdir()
    monkeypatch.setenv('DA_PLAYGROUND_RUNTIME_VENV', str(runtime))
    values = {'': '', 'relative': 'relative', 'missing': str(tmp_path / 'missing'),
              'runtime': str(runtime), 'symlink': str(tmp_path / 'alias'), 'permissions': str(root)}
    (tmp_path / 'alias').symlink_to(root)
    if location == 'permissions':
        root.chmod(0o777)
    monkeypatch.setenv('DA_PLAYGROUND_SITE', values[location])
    with pytest.raises(module.OverlayRefusal, match='unconfigured'):
        module.Overlay(owner_uid=os.getuid())
    assert list(root.iterdir()) == list(runtime.iterdir()) == []


def fake_install(module, instance, monkeypatch, calls, failure=False):
    monkeypatch.setattr(module, 'UV', Path('/usr/bin/true'))
    def command(argv, workspace, deadline):
        calls.append(argv)
        assert instance.root in workspace.parents
        if '--version' in argv:
            return 'uv 0.12.21\n'
        assert argv[1:4] == ['--no-config', 'pip', 'install']
        assert all(flag in argv for flag in ('--offline', '--no-deps', '--no-build', '--no-build-isolation', '--target'))
        target = Path(argv[argv.index('--target') + 1])
        assert instance.root in target.parents
        if failure:
            raise module.OverlayRefusal('playground_install_failed', 'injected failure', 422)
        with zipfile.ZipFile(argv[-1]) as archive:
            archive.extractall(target)
        # Real pinned uv --target creates this control file outside dist-info.
        (target / '.lock').touch()
        return ''
    monkeypatch.setattr(instance, 'command', command)


def test_playground_overlay_discards_only_completed_uv_target_control_lock(overlay, tmp_path, monkeypatch):
    module, instance = overlay
    calls = []
    fake_install(module, instance, monkeypatch, calls)
    assert instance.install(wheel(tmp_path), '2')['status'] == 'installed'
    entry = instance.catalog()['docassemble-example']
    site = instance.root / 'packages' / entry['slot'] / 'site'
    assert not (site / '.lock').exists()
    assert instance.validate_site(site).name == 'docassemble-example'
    # Nothing else at the target root is exempted from strict payload validation.
    (site / '.other-control').touch()
    with pytest.raises(module.OverlayRefusal, match='Only one docassemble import subtree'):
        instance.validate_site(site)


def test_playground_overlay_uploaded_root_lock_is_still_refused(overlay, tmp_path, monkeypatch):
    module, instance = overlay
    calls = []
    fake_install(module, instance, monkeypatch, calls)
    with pytest.raises(module.OverlayRefusal, match='Only one docassemble import subtree'):
        instance.install(wheel(tmp_path, extra={'.lock': b'uploaded control file'}), '2')
    assert calls == [] and instance.catalog() == {}


def test_playground_overlay_atomic_upgrade_no_import_and_all_writes_confined(overlay, tmp_path, monkeypatch):
    module, instance = overlay
    source = wheel(tmp_path)
    calls = []
    fake_install(module, instance, monkeypatch, calls)
    actual_open = builtins.open
    actual_path_open = Path.open
    actual_mkdir = Path.mkdir
    def check(path, mode):
        if any(flag in mode for flag in ('w', 'a', 'x', '+')):
            assert instance.root in Path(path).resolve().parents, f'write outside overlay: {path}'
    def guarded_open(path, mode='r', *args, **kwargs):
        check(path, mode)
        return actual_open(path, mode, *args, **kwargs)
    def guarded_path_open(path, mode='r', *args, **kwargs):
        check(path, mode)
        return actual_path_open(path, mode, *args, **kwargs)
    def mkdir(path, *args, **kwargs):
        assert instance.root in path.resolve().parents
        return actual_mkdir(path, *args, **kwargs)
    monkeypatch.setattr(builtins, 'open', guarded_open)
    monkeypatch.setattr(Path, 'open', guarded_path_open)
    monkeypatch.setattr(Path, 'mkdir', mkdir)
    assert instance.install(source, '2')['status'] == 'installed'
    prior = instance.catalog()['docassemble-example']['slot']
    assert instance.install(source, '2')['status'] == 'installed'
    assert instance.catalog()['docassemble-example']['slot'] != prior
    assert not (instance.root / 'packages' / prior).exists()
    assert len(list((instance.root / 'packages').iterdir())) == 1
    assert list((instance.root / '.staging').iterdir()) == []
    assert instance.remove('docassemble.Example', '2')['status'] == 'removed'
    assert instance.remove('docassemble.Example', '2')['status'] == 'removed'
    assert instance.catalog() == {}
    assert 'docassemble.Example' not in __import__('sys').modules


def test_playground_overlay_failed_install_preserves_catalog_and_previous_slot(overlay, tmp_path, monkeypatch):
    module, instance = overlay
    source = wheel(tmp_path)
    calls = []
    fake_install(module, instance, monkeypatch, calls)
    instance.install(source, '2')
    before = (instance.root / 'active.json').read_bytes()
    fake_install(module, instance, monkeypatch, calls, failure=True)
    with pytest.raises(module.OverlayRefusal):
        instance.install(source, '2')
    assert (instance.root / 'active.json').read_bytes() == before
    assert list((instance.root / '.staging').iterdir()) == []


def test_playground_overlay_exact_installed_name_409_is_rights_independent(overlay, tmp_path, monkeypatch):
    module, instance = overlay
    installed = {'name': 'docassemble.Example', 'version': '9.0', 'source': {'kind': 'registry'}}
    monkeypatch.setattr(module, 'installed_packages', lambda sites: {'docassemble-example': installed})
    payloads = []
    for owner in ('2', '1'):
        with pytest.raises(module.OverlayRefusal) as error:
            instance.install(wheel(tmp_path), owner)
        assert error.value.status == 409
        payloads.append(error.value.payload)
    assert payloads[0] == payloads[1]
    assert payloads[0]['code'] == 'playground_name_conflicts_with_installed'
    assert payloads[0]['installed'] == installed
    assert payloads[0]['resolution']['body'] == {'package': 'docassemble.Example'}
    assert payloads[0]['resolution']['path'] == '/api/package'
    assert payloads[0]['resolution']['next_step'] == 'retry after removal'


def test_playground_overlay_module_and_owner_conflicts_but_upgrade_allowed(overlay):
    module, _instance = overlay
    catalog = {'docassemble-example': {'name': 'docassemble-example', 'import_name': 'docassemble.Example', 'owner': '2'}}
    module.check_collisions('docassemble-example', 'docassemble.Example', [], catalog, '2')
    for name, owner, code in [('different-distribution', '2', 'playground_module_conflict'),
                               ('docassemble-example', '3', 'playground_owner_conflict')]:
        with pytest.raises(module.OverlayRefusal) as error:
            module.check_collisions(name, 'docassemble.Example', [], catalog, owner)
        assert error.value.status == 409 and error.value.payload['code'] == code
        if code == 'playground_module_conflict':
            assert error.value.payload['packages'] == ['docassemble-example', 'different-distribution']


@pytest.mark.parametrize('extra', ['docassemble/__init__.py', 'docassemble.py', 'evil.pth',
                                  'docassemble/Example/native.so', 'docassemble/Other/__init__.py',
                                  '../escape', 'docassemble_Example-1.0.dist-info/entry_points.txt'])
def test_playground_overlay_rejects_unsafe_and_native_wheel_payload(overlay, tmp_path, extra):
    module, _ = overlay
    source = wheel(tmp_path, extra={extra: b'raise RuntimeError("must not execute")'})
    with pytest.raises(module.OverlayRefusal):
        module.validate_wheel(source)


def test_playground_overlay_corrupt_and_orphan_scratch_is_not_repaired(overlay):
    module, instance = overlay
    (instance.root / 'active.json').write_text('{broken')
    with pytest.raises(module.OverlayRefusal, match='corrupt'):
        instance.catalog()
    assert (instance.root / 'active.json').read_text() == '{broken'


def test_playground_overlay_remove_missing_payload_and_symlink_slot_never_follows(overlay, tmp_path):
    _, instance = overlay
    outside = tmp_path / 'outside'
    outside.mkdir()
    (outside / 'sentinel').write_text('untouched')
    slot = 'a' * 32
    (instance.root / 'packages').mkdir()
    (instance.root / 'packages' / slot).symlink_to(outside)
    instance.save_catalog({'docassemble-example': {'name': 'docassemble-example', 'import_name': 'docassemble.Example', 'owner': '2', 'project': 'default', 'slot': slot}})
    assert instance.remove('docassemble-example', '2')['status'] == 'removed'
    assert (outside / 'sentinel').read_text() == 'untouched'


def test_playground_overlay_strict_generation_sanitized_build_and_custom_hook_refusal(overlay, tmp_path):
    module, _ = overlay
    fixture = load('strict_generator_fixture', ROOT / 'uv-experiment/preparation/playground_fixture.py')
    generated = fixture.generator(tmp_path / 'source')
    with generated['make_package_zip']('Example', fixture.package_info(dependencies=['absent>=1']), fixture.author_info(), 'UTC', strict=True) as archive:
        project = tmp_path / 'clean'
        material = module.sanitize_source(Path(archive.name), project)
        assert material.dependencies == ('absent>=1',)
        assert not (project / 'setup.py').exists()
        files = module.archive_files(Path(archive.name))
    for bad in ['import os\nos.system("touch /outside")', files['docassemble-Example/setup.py'].decode().replace("name='docassemble.Example'", "name=__import__('os').getcwd()")]:
        files['docassemble-Example/setup.py'] = bad.encode()
        path = tmp_path / 'bad.zip'
        with zipfile.ZipFile(path, 'w') as archive:
            for name, data in files.items():
                archive.writestr(name, data)
        with pytest.raises(module.OverlayRefusal, match='Custom setup.py'):
            module.sanitize_source(path, tmp_path / 'must-not-exist')
        assert not (tmp_path / 'must-not-exist').exists()


def test_playground_overlay_inventory_and_verification_use_venv_not_global_path(overlay, tmp_path, monkeypatch):
    from docassemble_executor.inventory import (
        inspect_environment,
        inspect_material,
        verify_environment,
    )
    from test_inventory import fixture_environment
    _, instance = overlay
    venv = fixture_environment(tmp_path / 'runtime')
    before = inspect_environment(venv), inspect_material(venv)
    scratch = instance.root / 'site'
    with zipfile.ZipFile(wheel(tmp_path)) as archive:
        archive.extractall(scratch)
    monkeypatch.syspath_prepend(str(scratch))
    assert (inspect_environment(venv), inspect_material(venv)) == before
    assert verify_environment(venv, before[0]).ok
    shutil.rmtree(scratch)
    assert (inspect_environment(venv), inspect_material(venv)) == before


def test_playground_overlay_has_no_managed_or_legacy_imports():
    import ast

    from playground_overlay_fixture import WEB
    for path in (WEB / 'packages/playground_overlay.py', WEB / 'develop/overlay.py'):
        text = path.read_text()
        tree = ast.parse(text)
        imports = [node.module or '' for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)]
        assert not any(name.endswith(('packages.managed', 'develop.views', 'develop.helpers', 'develop.api')) for name in imports)
        assert 'copy_playground_modules' not in text and 'preview_request' not in text
    assert 'managed_playground_zip' not in (WEB / 'develop/views.py').read_text()
    assert 'zip_factory=managed_playground_zip' not in (WEB / 'develop/views.py').read_text()


@pytest.mark.parametrize('backend', ['poetry.core.masonry.api', 'hatchling.build', 'pdm.backend'])
def test_playground_overlay_unsupported_backend_developer_refusal_before_build(overlay, tmp_path, backend):
    module, instance = overlay
    source = tmp_path / 'source.zip'
    with zipfile.ZipFile(source, 'w') as archive:
        archive.writestr('project/pyproject.toml', '[build-system]\nrequires=[]\nbuild-backend=' + repr(backend) + '\n[project]\nname="docassemble.Example"\nversion="1"\n')
        archive.writestr('project/docassemble/Example/__init__.py', 'raise RuntimeError("never imported")')
    with pytest.raises(module.OverlayRefusal) as error:
        instance.install(source, '2')
    assert error.value.status == 409 and error.value.payload['code'] == 'playground_unsupported_payload'
    assert not (instance.root / 'active.json').exists()
    assert not (instance.root / 'overlay-install.log').exists()


@pytest.mark.parametrize('name', ['invalid name', 'name @ https://example.invalid/a.whl', 'name[extra]', 'name>=1'])
def test_playground_overlay_invalid_distribution_identity_is_developer_refusal(overlay, tmp_path, name):
    module, _ = overlay
    path = wheel(tmp_path / 'invalid.whl', name=name)
    with pytest.raises(module.OverlayRefusal) as error:
        module.validate_wheel(path)
    assert error.value.status == 409


@pytest.mark.parametrize('config', [
    'build-system=[]\nproject={}\n',
    'build-system={}\nproject=[]\n',
    'build-system={}\nproject={}\ntool=[]\n',
    'build-system={}\nproject={}\n[tool]\nsetuptools=[]\n',
])
def test_playground_overlay_malformed_source_metadata_is_developer_refusal(overlay, tmp_path, config):
    module, _ = overlay
    source = tmp_path / 'source.zip'
    with zipfile.ZipFile(source, 'w') as archive:
        archive.writestr('project/pyproject.toml', config)
    with pytest.raises(module.OverlayRefusal) as error:
        module.sanitize_source(source, tmp_path / 'sanitized')
    assert error.value.status == 409


@pytest.mark.parametrize('setting', ['UPLOAD_DIRECTORY', 'PACKAGE_DIRECTORY', 'FULL_PACKAGE_DIRECTORY'])
@pytest.mark.parametrize('nested', [False, True])
def test_playground_overlay_refuses_effective_nondefault_application_roots(tmp_path, monkeypatch, setting, nested):
    import sys
    configured = tmp_path / 'custom-root'
    configured.mkdir(mode=0o700)
    overlay_root = configured / 'child' if nested else configured
    overlay_root.mkdir(mode=0o700, exist_ok=True)
    setattr(sys.modules['docassemble.webapp.config'], setting, str(configured))
    monkeypatch.setenv('DA_PLAYGROUND_OVERLAY_ENABLED', 'true')
    monkeypatch.setenv('DA_PLAYGROUND_SITE', str(overlay_root))
    core = adapter()
    with pytest.raises(core.OverlayRefusal, match='unconfigured'):
        core.Overlay(owner_uid=os.getuid())
    assert list(overlay_root.iterdir()) == []


@pytest.mark.parametrize('name', ['Scratch26', 'AnythingElse'])
def test_generated_nonexample_package_sanitizes_and_dispatches_install(overlay, tmp_path, monkeypatch, name):
    module, instance = overlay
    fixture = load('nonexample_generator', ROOT / 'uv-experiment/preparation/playground_fixture.py')
    generated = fixture.generator(tmp_path / 'source')
    monkeypatch.setattr(module, 'UV', Path('/usr/bin/true'))
    monkeypatch.setattr(instance, 'tooling', list)
    dispatched = []
    def command(argv, workspace, deadline):
        dispatched.append(argv)
        if '--version' in argv:
            return 'uv 0.12.21'
        if 'build' in argv:
            output = Path(argv[argv.index('--out-dir') + 1])
            output.mkdir()
            wheel(output, name='docassemble.' + name, module=name, dependency='absent>=1')
        if '--target' in argv:
            with zipfile.ZipFile(argv[-1]) as archive:
                archive.extractall(argv[argv.index('--target') + 1])
        return ''
    monkeypatch.setattr(instance, 'command', command)
    with generated['make_package_zip'](name, fixture.package_info(dependencies=['absent>=1']), fixture.author_info(), 'UTC', strict=True) as archive:
        assert instance.install(Path(archive.name), '2')['status'] == 'installed'
    assert any('--target' in argv for argv in dispatched)
    assert instance.catalog()['docassemble-' + name.lower()]['import_name'] == 'docassemble.' + name


@pytest.mark.parametrize('replacement', ["docassemble.Other", "docassemble/Other/"])
def test_generated_setup_import_identity_cannot_be_rebound(overlay, tmp_path, replacement):
    core, _ = overlay
    fixture = load('rebound_generator', ROOT / 'uv-experiment/preparation/playground_fixture.py')
    generated = fixture.generator(tmp_path / 'source')
    with generated['make_package_zip']('Scratch26', fixture.package_info(), fixture.author_info(), 'UTC', strict=True) as archive:
        files = core.archive_files(Path(archive.name))
    setup = 'docassemble-Scratch26/setup.py'
    original = 'docassemble/Scratch26/' if '/' in replacement else 'docassemble.Scratch26'
    files[setup] = files[setup].replace(original.encode(), replacement.encode())
    path = tmp_path / 'rebound.zip'
    with zipfile.ZipFile(path, 'w') as archive:
        for filename, content in files.items():
            archive.writestr(filename, content)
    with pytest.raises(core.OverlayRefusal, match='Custom setup.py'):
        core.sanitize_source(path, tmp_path / 'sanitized')
    assert not (tmp_path / 'sanitized').exists()
