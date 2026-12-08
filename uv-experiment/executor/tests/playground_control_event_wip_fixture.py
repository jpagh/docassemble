"""Pre-alternative event orchestration, retained only for follow-up WIP tests.

These extracted functions are not used by the image runner. Native tests keep the
old event/credential refusal assertions executable without making them an active
qualification dependency.
"""
import ast

def restart_control_with_event(run, evidence, control, binding, image):
    """Exactly one explicit control restart, no retries or out-of-band controllers.

    Trust is exclusive runner/operator ownership, not daemon-event attestation.
    Revocation plus unlink precedes every private export on success and failure.
    Cleanup failure cannot rewrite historical completion; it fails the outer phase.
    """
    provision_attempted = False
    cleanup_ok = True

    def retain_diagnostic(value):
        (evidence / ('control-fixed-' + value['action'] + '-failure.json')).write_bytes(DIAGNOSTICS.canonical(value))

    def operation(action, **data):
        return fixed_operation(run, control, binding, action, diagnostic_sink=retain_diagnostic, **data)
    try:
        image_rows = json.loads(run(['docker', 'image', 'inspect', image]).stdout)
        assert len(image_rows) == 1
        before = inspect_control(run, control, binding, image_rows[0]['Id'])
        inspected = operation('inspect')
        assert inspected['python'] == PYTHON
        assert inspected['producer_sources'] == producer_source_manifest(ROOT / 'uv-experiment/preparation'), 'baked sources mismatch'
        validate_runner_boot(inspected['boot'])
        arm = operation('arm', preboot=inspected['boot'], image_id=before['image_id'].removeprefix('sha256:'))
        assert arm['boot'] == inspected['boot']
        assert inspect_control(run, control, binding, before['image_id']) == before, 'control restarted before authorization'
        provision_attempted = True
        cleanup_ok = False
        assert operation('provision') == {'provisioned': True}
        assert inspect_control(run, control, binding, before['image_id']) == before, 'control restarted during provisioning'
        run(['docker', 'restart', control], timeout=600)
        deadline = time.monotonic() + 600
        wait_for_boot(run, evidence, control, 'control-restart', timeout=max(0.001, deadline - time.monotonic()))
        after = inspect_control(run, control, binding, before['image_id'])
        assert after['started_at'] != before['started_at'] and after['host_pid'] != before['host_pid'], 'control incarnation did not change'
        while True:
            remaining = deadline - time.monotonic()
            assert remaining > 0, 'authentic resumption seal wait expired'
            event = operation('event', timeout=min(15, remaining))
            if event != {'pending': True}:
                break
            time.sleep(min(0.1, max(0, deadline - time.monotonic())))
        validate_runner_boot(event['boot'])
        assert event['boot'] != inspected['boot'] and event['boot']['executable'] == inspected['boot']['executable'], 'event preboot replay'
        assert event['binding'] == binding and event['image_id'] == before['image_id'].removeprefix('sha256:')
        assert event['nonce'] == arm['nonce'] and event['authorization_sha256'] == arm['authorization_sha256']
        assert re.fullmatch('[0-9a-f]{64}', event['event_sha256'])
        current = operation('inspect')
        assert current['boot'] == event['boot'] and current['producer_sources'] == inspected['producer_sources']
        assert inspect_control(run, control, binding, before['image_id']) == after
        (evidence / 'control-restart-binding.json').write_text(json.dumps({'before': before, 'after': after, 'event': event, 'exclusive_runner': True, 'explicit_restarts': 1, 'retry_restart': False}, indent=2, sort_keys=True))
        return (after, event)
    except (AssertionError, OSError, RuntimeError, subprocess.TimeoutExpired):
        raise
    finally:
        failure = sys.exc_info()[0] is not None
        if provision_attempted:
            response = None
            try:
                result = operation('revoke', timeout=45)
                cleanup_ok = result.get('revoked') is True and result.get('unlinked') is True
                response = {field: result[field] for field in ('revoked', 'unlinked', 'credential_created')}
            except (AssertionError, OSError, RuntimeError, subprocess.TimeoutExpired):
                cleanup_ok = False
            try:
                (evidence / 'control-credential-cleanup.json').write_text(json.dumps({'revocation_and_unlink_confirmed': cleanup_ok, 'local_expiry_is_not_revocation': True, 'response': response}, indent=2, sort_keys=True))
            except Exception:
                pass
        if failure or not cleanup_ok:
            preserve_failed_stage(run, evidence, control, 'control-restart', private_safe=cleanup_ok)
        if not cleanup_ok:
            raise RuntimeError('control credential revocation/unlink unavailable; private exports blocked') from None

def execute_with_event(stage, binding=None):
    global TIMING, WITNESS_FILE
    if stage == 'fence':
        main('fence')
        return
    import select as readiness
    from contextlib import ExitStack
    ROOT.mkdir(exist_ok=True)
    try:
        with ControlHandoff(binding, stage) if stage in STAGES else nullcontext() as handoff, ExitStack() as readers:
            live_reader = None
            if handoff is not None:
                assert source_sha256(Path(__file__).parent) == binding['source_sha256'], 'control proof source changed'
                assert re.fullmatch('[0-9a-f]{12,64}', Path('/etc/hostname').read_text().strip())
                assert binding['container_id'].startswith(Path('/etc/hostname').read_text().strip()), 'control container changed'
                for previous_stage, record in handoff.records.items():
                    assert control_witness(previous_stage) == record['witness'], 'predecessor witness changed'
                if stage == 'control-restart':
                    live_reader = readers.enter_context(ControlLiveReader(handoff, Path(__file__).parent, ExecutorPaths.from_env()))
            with ControlTiming(ROOT / (stage + '-diagnostics')) if stage in ('control', 'control-checkpoint', 'control-restart') else nullcontext() as timing:
                TIMING = timing
                with timed('stage'):
                    WITNESS.mkdir(mode=448, exist_ok=True)
                    WITNESS_FILE = WITNESS / (stage + '.jsonl')
                    witness = subprocess.Popen([sys.executable, str(Path(__file__).with_name('playground_exec_witness.py')), str(WITNESS_FILE)], stdout=subprocess.PIPE, text=True)
                    try:
                        if TIMING is not None:
                            TIMING.witness = witness
                        breadcrumb('witness-started')
                        assert readiness.select([witness.stdout], [], [], 10)[0], 'root exec witness did not start'
                        assert witness.stdout.readline().strip() == 'READY', 'root exec witness unavailable'
                        breadcrumb('witness-ready')
                        pending = main(stage, handoff, live_reader=live_reader) if live_reader is not None else main(stage, handoff) if handoff is not None else main(stage)
                    except BlockingIOError:
                        blocked(ExecutorPaths.from_env(), ROOT, stage, 'exclusive authority contention')
                        raise
                    finally:
                        breadcrumb('witness-stop')
                        witness.terminate()
                        with timed('witness-wait'):
                            assert witness.wait(timeout=10) == 0, 'root exec witness failed'
                        if WITNESS_FILE.exists():
                            save(stage + '-root-execs.json', [json.loads(line) for line in WITNESS_FILE.read_text().splitlines()])
                    if handoff is not None:
                        proof, result_name, result = pending
                        retained_witness = control_witness(stage)
                        with timed('handoff-commit'):
                            if live_reader is not None:
                                assert sha((ROOT / 'Scratch26.zip').read_bytes()) == handoff.binding['zip_sha256'], 'control ZIP changed'
                                assert json.loads((SITE / 'active.json').read_text()) == proof['overlay_catalog'], 'control catalog changed'
                                live_reader.continuity()
                            assert_control_audit(proof['authority']['managed_audit_sha256'], restart=stage == 'control-restart')
                            handoff.complete(proof, retained_witness)
                        if result_name:
                            with timed('final-save'):
                                save(result_name, dict(result, stage=stage, control_run_id=binding['run_id'], control_container_id=binding['container_id']))
    finally:
        TIMING = None

EVENT_PROOF_BRANCH = '''if stage in ('control-checkpoint', 'control-restart'):
    proof = handoff.previous['proof']
    expected = proof['authority']
    overlay_catalog = proof['overlay_catalog']
    with timed('handoff-readback'):
        applied, baseline_health = control_readback(engine, prefix, paths, service, request, key, handoff, proof, restart=stage == 'control-restart', live_reader=live_reader)
    if stage == 'control-checkpoint':
        with timed('post-applied-isolation'):
            assert_qualified_overlay_isolated(paths, overlay_catalog, expected['published_bundle'])
        with timed('post-applied-surface'):
            assert_qualified_overlay_surface(request)
        qualified_checkpoint(engine, prefix, paths, service, request, expected['published_bundle'], expected, key)
        with timed('post-checkpoint-isolation'):
            assert_qualified_overlay_isolated(paths, overlay_catalog, expected['published_bundle'])
        with timed('post-checkpoint-surface'):
            assert_qualified_overlay_surface(request)
        with timed('handoff-readback'):
            applied, _ = control_readback(engine, prefix, paths, service, request, key, handoff, proof)
        result = {'passed': True, 'same_bytes_sha256': handoff.binding['zip_sha256'], 'candidate': applied['candidate_id'], 'request_id': applied['request_id'], 'applied': applied, 'requesting_actor': '1', 'no_promotion': True, 'attempt_ids': expected['attempt_ids'], 'overlay_catalog': overlay_catalog, 'published_bundle': expected['published_bundle'], 'managed_audit_sha256': expected['managed_audit_sha256']}
        return (proof, 'control-result.json', result)
    assert_qualified_overlay_isolated(paths, overlay_catalog, expected['published_bundle'])
    assert_qualified_overlay_surface(request)
    assert live_reader is not None, 'authenticated restart reader required'
    control_readback(engine, prefix, paths, service, request, key, handoff, proof, restart=True, live_reader=live_reader)
    return (proof, 'control-resumption-result.json', {'passed': True, 'applied': applied, 'no_reapply': True, 'no_promotion': True, 'overlay_catalog': overlay_catalog, 'reconciliation': live_reader.event['resumption']['reconciliation']})'''


def event_runner(module):
    namespace = module.__dict__
    node = next(node for node in ast.parse(__file_source()).body if isinstance(node, ast.FunctionDef) and node.name == 'restart_control_with_event')
    exec(compile(ast.Module(body=[node], type_ignores=[]), __file__, 'exec'), namespace)
    module.restart_control = namespace['restart_control_with_event']
    return module


def __file_source():
    from pathlib import Path
    return Path(__file__).read_text()


def event_proof_functions(namespace, source):
    tree = ast.parse(source)
    main = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == 'main')
    index = next(index for index, node in enumerate(main.body) if isinstance(node, ast.If) and
                 ast.unparse(node.test) == "stage in ('control-checkpoint', 'control-restart')")
    main.body[index] = ast.parse(EVENT_PROOF_BRANCH).body[0]
    execute = next(node for node in ast.parse(__file_source()).body if isinstance(node, ast.FunctionDef) and node.name == 'execute_with_event')
    execute.name = 'execute'
    exec(compile(ast.Module(body=[main, execute], type_ignores=[]), __file__, 'exec'), namespace)
    return namespace
