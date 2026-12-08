"""Fixed firstparty source inventory; bytes declaration, never test execution evidence.

Executor/shared modules are already image-installed, not recursively copied.
Preparation contains only fixed collector/arm/credential dependencies. Runtime
application imports remain bound by the original verified installed-image material.
"""
from pathlib import Path

PYTHON = '/usr/share/docassemble/executor-venv/bin/python'
CODE = Path('/opt/docassemble-control-resumption')
SOURCE_PATHS = (
    'docassemble_webapp/docassemble/webapp/api/helpers.py',
    'docassemble_webapp/docassemble/webapp/utils/api_key.py',
    'docassemble_base/docassemble/base/managed_adoption.py',
    'docassemble_base/docassemble/base/managed_artifacts.py',
    'docassemble_base/docassemble/base/managed_checkpoint.py',
    'docassemble_base/docassemble/base/managed_config.py',
    'docassemble_base/docassemble/base/managed_direct.py',
    'docassemble_base/docassemble/base/managed_git.py',
    'docassemble_base/docassemble/base/managed_json.py',
    'docassemble_base/docassemble/base/managed_migration.py',
    'docassemble_base/docassemble/base/managed_preparation.py',
    'docassemble_base/docassemble/base/managed_publication.py',
    'docassemble_base/docassemble/base/managed_python.py',
    'docassemble_base/docassemble/base/managed_qualification.py',
    'docassemble_base/docassemble/base/managed_records.py',
    'docassemble_base/docassemble/base/managed_release.py',
    'docassemble_base/docassemble/base/managed_requests.py',
    'docassemble_base/docassemble/base/managed_rollback.py',
    'uv-experiment/executor/src/docassemble_executor/__init__.py',
    'uv-experiment/executor/src/docassemble_executor/_private_build_backend.py',
    'uv-experiment/executor/src/docassemble_executor/admission.py',
    'uv-experiment/executor/src/docassemble_executor/alembic_probe.py',
    'uv-experiment/executor/src/docassemble_executor/authority.py',
    'uv-experiment/executor/src/docassemble_executor/boot_observation.py',
    'uv-experiment/executor/src/docassemble_executor/bundles.py',
    'uv-experiment/executor/src/docassemble_executor/cache.py',
    'uv-experiment/executor/src/docassemble_executor/capabilities.py',
    'uv-experiment/executor/src/docassemble_executor/checkpoint_restore.py',
    'uv-experiment/executor/src/docassemble_executor/checkpoints.py',
    'uv-experiment/executor/src/docassemble_executor/cli.py',
    'uv-experiment/executor/src/docassemble_executor/cloud_checkpoints.py',
    'uv-experiment/executor/src/docassemble_executor/cold_restore.py',
    'uv-experiment/executor/src/docassemble_executor/cold_restore_boot.py',
    'uv-experiment/executor/src/docassemble_executor/config.py',
    'uv-experiment/executor/src/docassemble_executor/consumers.py',
    'uv-experiment/executor/src/docassemble_executor/controller.py',
    'uv-experiment/executor/src/docassemble_executor/convert_client.py',
    'uv-experiment/executor/src/docassemble_executor/development.py',
    'uv-experiment/executor/src/docassemble_executor/direct_sources.py',
    'uv-experiment/executor/src/docassemble_executor/durable_work.py',
    'uv-experiment/executor/src/docassemble_executor/error_notification.py',
    'uv-experiment/executor/src/docassemble_executor/git_sources.py',
    'uv-experiment/executor/src/docassemble_executor/health.py',
    'uv-experiment/executor/src/docassemble_executor/helper_runtime.py',
    'uv-experiment/executor/src/docassemble_executor/helpers.py',
    'uv-experiment/executor/src/docassemble_executor/image_baseline.py',
    'uv-experiment/executor/src/docassemble_executor/image_migration.py',
    'uv-experiment/executor/src/docassemble_executor/infrastructure.py',
    'uv-experiment/executor/src/docassemble_executor/installation.py',
    'uv-experiment/executor/src/docassemble_executor/inventory.py',
    'uv-experiment/executor/src/docassemble_executor/journal.py',
    'uv-experiment/executor/src/docassemble_executor/legacy_adoption.py',
    'uv-experiment/executor/src/docassemble_executor/mail_runtime.py',
    'uv-experiment/executor/src/docassemble_executor/maintenance.py',
    'uv-experiment/executor/src/docassemble_executor/managed_backup.py',
    'uv-experiment/executor/src/docassemble_executor/paths.py',
    'uv-experiment/executor/src/docassemble_executor/preparation.py',
    'uv-experiment/executor/src/docassemble_executor/preparation_containers.py',
    'uv-experiment/executor/src/docassemble_executor/preparation_poller.py',
    'uv-experiment/executor/src/docassemble_executor/preparation_processes.py',
    'uv-experiment/executor/src/docassemble_executor/private_build.py',
    'uv-experiment/executor/src/docassemble_executor/private_index.py',
    'uv-experiment/executor/src/docassemble_executor/published.py',
    'uv-experiment/executor/src/docassemble_executor/registry_builder.py',
    'uv-experiment/executor/src/docassemble_executor/release_catalog.py',
    'uv-experiment/executor/src/docassemble_executor/request_continuation.py',
    'uv-experiment/fixture/executor/docassemble_executor/resumption_authorization.py',
    'uv-experiment/fixture/executor/docassemble_executor/resumption_capture.py',
    'uv-experiment/fixture/executor/docassemble_executor/resumption_sources.py',
    'uv-experiment/executor/src/docassemble_executor/role_probe.py',
    'uv-experiment/executor/src/docassemble_executor/roles.py',
    'uv-experiment/executor/src/docassemble_executor/rollback_schema.py',
    'uv-experiment/executor/src/docassemble_executor/scheduled_backup.py',
    'uv-experiment/executor/src/docassemble_executor/selected_baseline.py',
    'uv-experiment/executor/src/docassemble_executor/service_runtime.py',
    'uv-experiment/executor/src/docassemble_executor/services.py',
    'uv-experiment/executor/src/docassemble_executor/socket_ingress.py',
    'uv-experiment/executor/src/docassemble_executor/startup.py',
    'uv-experiment/executor/src/docassemble_executor/state.py',
    'uv-experiment/executor/src/docassemble_executor/status.py',
    'uv-experiment/executor/src/docassemble_executor/supervision.py',
    'uv-experiment/executor/src/docassemble_executor/uvsync.py',
    'uv-experiment/executor/src/docassemble_executor/watchdog_runtime.py',
    'uv-experiment/executor/src/docassemble_executor/web_runtime.py',
    'uv-experiment/executor/src/docassemble_executor/webapp.py',
    'uv-experiment/executor/src/docassemble_executor/worker_runtime.py',
    'uv-experiment/fixture/executor/docassemble_executor/fixture_boot.py',
    'uv-experiment/fixture/executor/docassemble_executor/fixture_cli.py',
    'uv-experiment/fixture/executor/docassemble_executor/fixture_sync.py',
    'uv-experiment/preparation/playground_control_audit.py',
    'uv-experiment/preparation/playground_control_authority.py',
    'uv-experiment/preparation/playground_control_collector.py',
    'uv-experiment/preparation/playground_control_credentials.py',
    'uv-experiment/preparation/playground_control_diagnostics.py',
    'uv-experiment/preparation/playground_control_handoff.py',
    'uv-experiment/preparation/playground_control_resumption.py',
    'uv-experiment/preparation/playground_control_retained.py',
    'uv-experiment/preparation/playground_control_runner.py',
)

def fixed_path(name, executor_code, shared_code, code=CODE):
    if name.startswith(('uv-experiment/executor/src/docassemble_executor/',
                        'uv-experiment/fixture/executor/docassemble_executor/')):
        return executor_code / Path(name).name
    if name.startswith('docassemble_base/docassemble/base/'):
        return shared_code / Path(name).name
    if name.startswith('docassemble_webapp/'):
        return code / 'sources' / name
    assert name.startswith('uv-experiment/preparation/')
    return code / Path(name).name


def verify_loaded_sources(sources, paths):
    """Loaded origins/code; only dataclass, literal Protocol and contextmanager generation.

    Unloaded entries are byte declarations, not execution claims. Regeneration
    executes only the verified declaration and checked stdlib producers, never
    workflow instance methods. It does not qualify/mutate runtime state. Real
    image proof is separate; this is not generalized Python runtime attestation.
    """
    import ast
    import dataclasses
    import contextlib
    import reprlib
    import typing
    import hashlib
    import importlib.machinery
    import sys
    import sysconfig
    import types
    expected = {str(path): sources[name] for name, path in paths.items()}
    cache = {}
    def same_constant(actual, original):
        if type(actual) is not type(original): return False
        if isinstance(actual, types.CodeType): return same_code(actual, original)
        if isinstance(actual, tuple): return len(actual) == len(original) and all(same_constant(x, y) for x, y in zip(actual, original))
        if isinstance(actual, frozenset): return len(actual) == len(original) and all(any(same_constant(x, y) for y in original) for x in actual)
        return actual == original
    def same_code(actual, original):
        # Marshal intern/reference flags vary between pyc loading and compilation.
        # Code equality covers executable fields; recursively bind constant-code
        # origins too, because CodeType equality alone omits source metadata.
        return (actual == original and actual.co_filename == original.co_filename
                and actual.co_qualname == original.co_qualname and actual.co_firstlineno == original.co_firstlineno
                and actual.co_linetable == original.co_linetable and actual.co_exceptiontable == original.co_exceptiontable
                and same_constant(actual.co_consts, original.co_consts))
    def codes(code):
        result = {(code.co_qualname, code.co_firstlineno): code}
        for value in code.co_consts:
            if isinstance(value, types.CodeType): result.update(codes(value))
        return result
    def compiled(filename):
        if filename not in cache:
            raw = Path(filename).read_bytes()
            if filename in expected:
                assert hashlib.sha256(raw).hexdigest() == expected[filename], 'loaded firstparty source mismatch'
            code = compile(raw, filename, 'exec', dont_inherit=True)
            cache[filename] = (raw, code, codes(code))
        return cache[filename]
    def functions(value):
        if isinstance(value, (staticmethod, classmethod)): return [value.__func__]
        if isinstance(value, property): return [item for item in (value.fget, value.fset, value.fdel) if item]
        return [value] if isinstance(value, types.FunctionType) else []
    def source_function(function):
        code = function.__code__
        if code.co_filename == contextlib.__file__:
            inner = getattr(function, '__wrapped__', None)
            assert isinstance(inner, types.FunctionType) and inner.__code__.co_filename in expected, 'contextmanager wrapped origin mismatch'
            definitions = [node for node in ast.walk(ast.parse(compiled(inner.__code__.co_filename)[0])) if isinstance(node, ast.FunctionDef)
                           and node.name == inner.__code__.co_name and min([node.lineno] + [item.lineno for item in node.decorator_list]) == inner.__code__.co_firstlineno]
            assert len(definitions) == 1 and any(isinstance(item, ast.Name) and item.id == 'contextmanager' for item in definitions[0].decorator_list), 'undeclared contextmanager wrapper'
            original = compiled(contextlib.__file__)[2].get((code.co_qualname, code.co_firstlineno))
            assert original is not None and same_code(code, original), 'contextmanager wrapper code mismatch'
            assert function.__globals__ is contextlib.__dict__ and len(function.__closure__ or ()) == 1 and function.__closure__[0].cell_contents is inner, 'contextmanager wrapper binding mismatch'
            source_function(inner)
            return
        assert code.co_filename in expected, 'foreign firstparty function origin'
        original = compiled(code.co_filename)[2].get((code.co_qualname, code.co_firstlineno))
        assert original is not None and same_code(code, original), 'loaded firstparty bytecode mismatch'
    # Regeneration is trustworthy only after checking the actual pinned stdlib
    # source origin and every source-defined generation function/wrapper's code.
    stdlib = str(Path(sysconfig.get_path('stdlib')) / 'dataclasses.py')
    spec = dataclasses.__spec__
    assert dataclasses.__file__ == stdlib and spec.origin == stdlib and isinstance(spec.loader, importlib.machinery.SourceFileLoader), 'dataclass stdlib origin mismatch'
    for library in (dataclasses, contextlib, reprlib, typing):
        origin = str(Path(sysconfig.get_path('stdlib')) / (library.__name__ + '.py'))
        assert library.__file__ == library.__spec__.origin == origin and isinstance(library.__spec__.loader, importlib.machinery.SourceFileLoader), 'generation stdlib origin mismatch'
        compiled(origin)
    # Resolve actual producer bindings from verified declarations, never from
    # replacement functions' self-reported module/filename. Missing/nonfunctions
    # must fail before any source class is regenerated.
    def declared_binding(library, owner, node, qualname):
        assert node.name in vars(owner), 'generation producer binding missing'
        binding = vars(owner)[node.name]
        decorators = {item.id for item in node.decorator_list if isinstance(item, ast.Name)}
        implicit = owner is not library
        descriptor = (classmethod if 'classmethod' in decorators or implicit and node.name in ('__class_getitem__', '__init_subclass__')
                      else staticmethod if 'staticmethod' in decorators or implicit and node.name == '__new__'
                      else types.FunctionType)
        assert type(binding) is descriptor, 'generation producer descriptor binding mismatch'
        values = functions(binding)
        assert len(values) == 1, 'generation producer binding is not a function'
        function = values[0]
        while hasattr(function, '__wrapped__'):
            code = function.__code__
            wrapper_library = {item.__file__: item for item in (reprlib, contextlib)}.get(code.co_filename)
            assert wrapper_library is not None and function.__globals__ is wrapper_library.__dict__, 'generation producer wrapper binding mismatch'
            original = compiled(code.co_filename)[2].get((code.co_qualname, code.co_firstlineno))
            assert original is not None and same_code(code, original), 'generation producer wrapper code mismatch'
            function = function.__wrapped__
            assert isinstance(function, types.FunctionType), 'generation producer wrapped binding mismatch'
        first = min([node.lineno] + [item.lineno for item in node.decorator_list])
        original = compiled(library.__file__)[2].get((qualname, first))
        assert original is not None and same_code(function.__code__, original), 'generation producer declaration mismatch'
        assert function.__module__ == library.__name__ and function.__globals__ is library.__dict__, 'generation producer globals mismatch'
        if '__class__' in function.__code__.co_freevars:
            cell = function.__closure__[function.__code__.co_freevars.index('__class__')]
            assert cell.cell_contents is owner, 'generation producer class closure mismatch'
        def default(value):
            if isinstance(value, ast.Name):
                import builtins
                return vars(library)[value.id] if value.id in vars(library) else vars(builtins)[value.id]
            return ast.literal_eval(value)
        positional = tuple(default(value) for value in node.args.defaults) or None
        keywords = {argument.arg: default(value) for argument, value in zip(node.args.kwonlyargs, node.args.kw_defaults) if value is not None} or None
        assert function.__defaults__ == positional and function.__kwdefaults__ == keywords, 'generation producer default binding mismatch'
    scopes = ((dataclasses, None, None),
              (reprlib, {'recursive_repr'}, set()),
              (contextlib, {'contextmanager'}, {'ContextDecorator', '_GeneratorContextManagerBase', '_GeneratorContextManager'}),
              (typing, {'_get_protocol_attrs', '_proto_hook', '_no_init_or_replace_init'}, {'_ProtocolMeta', 'Protocol'}))
    for library, function_names, class_names in scopes:
        for node in ast.parse(compiled(library.__file__)[0]).body:
            if isinstance(node, ast.FunctionDef) and (function_names is None or node.name in function_names):
                declared_binding(library, library, node, node.name)
            elif isinstance(node, ast.ClassDef) and (class_names is None or node.name in class_names):
                owner = vars(library).get(node.name)
                assert isinstance(owner, type) and owner.__module__ == library.__name__, 'generation producer class binding mismatch'
                for method in node.body:
                    if isinstance(method, ast.FunctionDef):
                        declared_binding(library, owner, method, node.name + '.' + method.name)
    assert dataclasses.recursive_repr is reprlib.recursive_repr, 'dataclass repr producer binding mismatch'
    def generated(actual, recreated, owner, fresh_owner):
        assert isinstance(actual, types.FunctionType) and isinstance(recreated, types.FunctionType)
        assert same_code(actual.__code__, recreated.__code__), 'generated dataclass code mismatch'
        libraries = {library.__file__: library for library in (dataclasses, reprlib, typing)}
        if actual.__code__.co_filename in libraries:
            library = libraries[actual.__code__.co_filename]
            assert actual.__globals__ is library.__dict__, 'dataclass wrapper globals mismatch'
        else:
            assert actual.__code__.co_filename == '<string>', 'unexpected generated dataclass origin'
            assert actual.__globals__ is sys.modules[owner.__module__].__dict__, 'generated dataclass globals mismatch'
        assert actual.__defaults__ == recreated.__defaults__ and actual.__kwdefaults__ == recreated.__kwdefaults__, 'generated dataclass defaults mismatch'
        left, right = actual.__closure__ or (), recreated.__closure__ or ()
        assert len(left) == len(right), 'generated dataclass closure mismatch'
        for first, second in zip(left, right):
            x, y = first.cell_contents, second.cell_contents
            if y is fresh_owner: assert x is owner, 'generated dataclass class binding mismatch'
            elif isinstance(y, types.FunctionType):
                if y.__code__.co_filename in expected:
                    assert x is y, 'generated dataclass factory identity mismatch'
                    source_function(x)
                else: generated(x, y, owner, fresh_owner)
            else: assert x is y or type(x) is type(y) and x == y, 'generated dataclass closure binding mismatch'
    for module in tuple(sys.modules.values()):
        filename = getattr(module, '__file__', None)
        if not filename or filename not in expected: continue
        spec = getattr(module, '__spec__', None)
        fixed_main = module.__name__ == '__main__' and filename in {str(CODE / 'playground_control_runner.py'), str(CODE / 'playground_control_collector.py')}
        assert fixed_main or spec is not None and isinstance(spec.loader, importlib.machinery.SourceFileLoader), 'non-source firstparty loader'
        assert fixed_main or spec.origin == filename, 'firstparty origin mismatch'
        raw, code, _ = compiled(filename)
        declarations = {node.name: node for node in ast.parse(raw).body if isinstance(node, ast.ClassDef)}
        for value in vars(module).values():
            for function in functions(value):
                if function.__module__ == module.__name__: source_function(function)
            if not isinstance(value, type) or value.__module__ != module.__name__: continue
            node = declarations.get(value.__name__)
            fresh = None
            if node and any((isinstance(item, ast.Name) and item.id == 'dataclass') or
                            (isinstance(item, ast.Call) and isinstance(item.func, ast.Name) and item.func.id == 'dataclass') for item in node.decorator_list):
                assert module.__dict__['dataclass'] is dataclasses.dataclass, 'dataclass decorator binding mismatch'
                if 'field' in module.__dict__: assert module.__dict__['field'] is dataclasses.field
                namespace = dict(vars(module))
                exec(compile(ast.Module(body=[node], type_ignores=[]), filename, 'exec', flags=code.co_flags, dont_inherit=True), namespace)
                fresh = namespace[node.name]
                assert {name for name, item in vars(value).items() if functions(item)} == {name for name, item in vars(fresh).items() if functions(item)}, 'dataclass method set mismatch'
                left, right = dataclasses.fields(value), dataclasses.fields(fresh)
                assert len(left) == len(right), 'dataclass fields mismatch'
                for actual, recreated in zip(left, right):
                    for name in ('name', 'type', 'default', 'default_factory', 'init', 'repr', 'hash', 'compare', 'metadata', 'kw_only'):
                        x, y = getattr(actual, name), getattr(recreated, name)
                        assert type(x) is type(y) and x == y, 'dataclass declaration binding mismatch'
            elif node and len(node.bases) == 1 and isinstance(node.bases[0], ast.Name) and node.bases[0].id == 'Protocol':
                assert module.__dict__['Protocol'] is typing.Protocol, 'protocol base binding mismatch'
                namespace = dict(vars(module))
                exec(compile(ast.Module(body=[node], type_ignores=[]), filename, 'exec', flags=code.co_flags, dont_inherit=True), namespace)
                fresh = namespace[node.name]
                assert {name for name, item in vars(value).items() if functions(item)} == {name for name, item in vars(fresh).items() if functions(item)}, 'protocol method set mismatch'
                assert value.__protocol_attrs__ == fresh.__protocol_attrs__ and value._is_protocol == fresh._is_protocol, 'protocol declaration binding mismatch'
            if node:
                assert {item.name for item in node.body if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))} <= set(vars(value)), 'source class method missing'
            for name, member in vars(value).items():
                for function in functions(member):
                    if function.__code__.co_filename in expected or function.__code__.co_filename == contextlib.__file__: source_function(function)
                    else:
                        assert fresh is not None and name in vars(fresh), 'foreign class function origin'
                        peers = functions(vars(fresh)[name])
                        assert len(peers) == 1, 'unexpected generated dataclass member'
                        generated(function, peers[0], value, fresh)


def decode_boot_command(raw):
    assert isinstance(raw, bytes) and 0 < len(raw) <= 4096 and raw.endswith(b'\0'), 'invalid executor cmdline framing'
    # Remove only the kernel terminator, not an extra empty argv element.
    return raw[:-1].split(b'\0')


def validate_boot_command(command, executable):
    """Actual shebang topology: pinned Python, fixed da-executor, sole boot argv."""
    assert isinstance(command, list) and len(command) == 3 and all(isinstance(item, bytes) for item in command)
    assert command[1:] == [str(Path(PYTHON).with_name('da-executor')).encode(), b'boot'], 'unexpected executor boot argv'
    assert Path(command[0].decode()).is_absolute() and Path(command[0].decode()).resolve() == Path(PYTHON).resolve(), 'unexpected executor interpreter argv'
    assert executable == str(Path(PYTHON).resolve()), 'unexpected executor kernel executable'
