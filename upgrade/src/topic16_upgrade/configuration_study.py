"""Fresh Nerfacto configuration study using the established Room worker."""
from __future__ import annotations

import csv
import os
from pathlib import Path
import shutil
from statistics import mean, median
import sys
import threading
import time

from .contracts import digest_json, inside, read_json, relative, sha256, utc_now, validate_metrics, write_json
from .sessions import SessionPaused, check_stop
from .source_pin import freeze_current, source_files, verify_pin
from .teacher import baseline_records, reference, resolve, score_arm, score_baseline, verify_inputs

STUDY = 'configuration-v1'
SCENES = {
    'room': ((272, 39), (1557, 1037), ['D']),
    'bonsai': ((255, 37), (1559, 1039), ['D', 'C']),
    'garden': ((161, 24), (2593, 1680), ['C']),
}
METRICS = ('psnr', 'ssim', 'lpips')
TRAIN_SECONDS_LIMIT = 3 * 3600


def read_reference(base, ref):
    return read_json(resolve(base, ref))


def verify_common(path, count):
    from .evidence import EVALUATOR
    result = read_json(path)
    identity = result['identity']
    frames = result['frames']
    if (result['status'] != 'succeeded' or identity.get('evaluator') != EVALUATOR
            or [item['index'] for item in frames] != list(range(count))):
        raise ValueError(f'Incomplete or mismatched common evaluation: {path}')
    validate_metrics({'results': result['metrics']})
    for frame in frames:
        validate_metrics({'results': frame})
    for metric in METRICS:
        if abs(mean(view[metric] for view in frames) - result['metrics'][metric]) > 1e-10:
            raise ValueError(f'Aggregate and per-view data differ: {path}')
    return result


def saved_room(root, split, runtime):
    from .runtime import validate_runtime_snapshot
    from .teacher_worker import ARMS

    directory = root / 'artifacts/jobs/teacher/teacher-room-v1'
    declaration, state = directory / 'declaration.json', read_json(directory / 'state.json')
    previous = read_json(declaration)
    if (sha256(declaration) != state['declaration_sha256'] or previous['split'] != split
            or state['teacher_assignment'] != 'complete'):
        raise ValueError('Room A/B/C cannot be reused with this declaration')
    validate_runtime_snapshot(previous['runtime_sha256'])
    if previous['runtime_sha256'] != runtime:
        raise ValueError('Room common metrics have a different runtime fingerprint')
    old_pin, _ = verify_pin(root, resolve(root, previous['source_pin']), 'teacher-room-v1')
    for name in ('training_worker.py', 'evidence.py'):
        path = 'src/topic16_upgrade/' + name
        if old_pin['source_files'][path] != sha256(root / path):
            raise ValueError(f'Room reused numerical source differs: {name}')
    reused = {}
    for arm in ('A', 'B', 'C'):
        for stage in ('train', 'eval', 'common'):
            for ref in state['stages'][f'{arm}-{stage}']:
                resolve(root, ref)
        output = inside(root, state['arms'][arm]['output'])
        training = read_json(output / 'training.json')
        initialization = read_json(output / 'initialization.json')
        evaluation = read_json(output / 'evaluation.json')
        mode, appearance = ARMS[arm]
        common = verify_common(output / 'common.json', 39)
        if (training['step'] != 29999 or not training['fresh_initialization']
                or initialization['start_step'] != 0 or initialization['loaded_checkpoint'] is not None
                or initialization['camera_optimizer'] != mode or initialization['appearance_enabled'] != appearance
                or not initialization['all_camera_and_frame_checks'] or not evaluation['all39_gt_pixels_equal_historical']
                or common['identity']['evaluation_sha256'] != sha256(output / 'evaluation.json')
                or common['identity']['frames_sha256'] != digest_json(evaluation['frames'])):
            raise ValueError(f'Room {arm} does not meet the reuse contract')
        reused[arm] = reference(root, output / 'common.json')
        reused[arm]['output'] = relative(root, output)
    return reused, reference(root, declaration), reference(root, directory / 'state.json')


def audit_references(root, settings, runtime):
    import yaml
    from PIL import Image, ImageChops
    from .runtime import gpu_identity, validate_runtime_snapshot
    from .teacher_worker import baseline_config, differences, plain

    baseline = Path(settings['BaselineRoot']).resolve()
    gpu = gpu_identity(root)
    result = {}
    for scene, (counts, grid, arms) in SCENES.items():
        print(f'[configuration] Verify {scene} archive and frozen inputs', flush=True)
        frozen, split, records = baseline_records(root, baseline, scene, counts)
        if any((f['width'], f['height']) != grid for f in frozen['train'] + frozen['eval']):
            raise ValueError(f'{scene} input grid differs from the declared grid')
        doc = {'scene': scene, 'root': str(root), 'baseline': str(baseline), 'study': f'{STUDY}-{scene}',
            'arms': arms, 'spec': {'train': counts[0], 'eval': counts[1], 'grid': grid},
            'canonical': Path(frozen['train'][0]['path']).parent.parent.as_posix(), 'split': split,
            'baselines': records, 'settings': settings, 'runtime_sha256': runtime}
        verify_inputs(doc)
        nerf, splat = (records[k] for k in ('nerfacto', 'splatfacto'))
        nerf_eval, splat_eval = (read_reference(baseline, k['evaluation']) for k in (nerf, splat))
        if any(len(item['frames']) != counts[1] for item in (nerf_eval, splat_eval)):
            raise ValueError(f'{scene} reference evaluation is incomplete')
        for i, (n, s) in enumerate(zip(nerf_eval['frames'], splat_eval['frames'])):
            with (Image.open(inside(baseline, nerf['render_directory']) / n['gt']) as left,
                  Image.open(inside(baseline, splat['render_directory']) / s['gt']) as right):
                if left.size != grid or right.size != grid or ImageChops.difference(left.convert('RGB'), right.convert('RGB')).getbbox():
                    raise ValueError(f'{scene} reference GT differs at view {i}')
        source = read_reference(baseline, nerf['provenance'])
        if scene == 'room':
            doc['reused'], doc['prior_declaration'], doc['prior_state'] = saved_room(root, split, runtime)
        elif scene == 'bonsai':
            resumed = source['resumed_from']
            run_key = resumed['run_key']
            for ref in resumed['evidence']:
                if Path(ref['path']).name in ('split.json', 'provenance.json'):
                    resolve(baseline, ref)
            ancestor = inside(baseline, Path('artifacts/runs') / run_key / 'config.yml')
            doc['fresh_recipe'] = reference(baseline, ancestor)
            current = yaml.load(resolve(baseline, nerf['config']).read_text(encoding='utf-8'), Loader=yaml.Loader)
            original = baseline_config(doc)
            delta = differences(plain(original), plain(current))
            if set(delta) != {'timestamp', 'load_checkpoint'} or current.load_checkpoint.resolve() != inside(baseline, resumed['checkpoint']):
                raise ValueError('Bonsai pre-resume recipe differ beyond the checkpoint and run identity')
            doc['recipe_ancestry_diff'] = delta
        else:
            validate_runtime_snapshot(source['runtime_sha256'])
            manifest = read_reference(baseline, nerf['manifest'])
            historical_settings = inside(baseline, Path(nerf['manifest']['path']).parent / 'settings.json')
            policy = read_json(historical_settings)
            safety_fields = [key for key in settings if key.startswith('Gpu') and key != 'GpuSampleSeconds']
            if (source.get('resumed_from') or source['gpu'] != gpu or manifest['status'] != 'succeeded'
                    or manifest['protocol'] != {'iterations': settings['TrainIterations'],
                        'downscale_factor': settings['DownscaleFactor'], 'seed': settings['RandomSeed'],
                        'eval_interval': settings['EvalInterval']}
                    or any(policy.get(key) != settings[key] for key in safety_fields)):
                raise ValueError('Garden archived control failed the declared fresh/protocol/hardware audit')
            training_source = 'src/topic16/training_worker.py'
            if source['source_files'][training_source] != sha256(inside(baseline, training_source)):
                raise ValueError('Garden archived training-loop bytes could not be verified')
            doc['historical_control_audit'] = {'provenance': nerf['provenance'],
                'settings': reference(baseline, historical_settings),
                'trainer_sha256': source['source_files'][training_source],
                'scope': 'Matched scientific settings and GPU. Historical and new controllers and image-load threading differ.'}
        baseline_config(doc)
        result[scene] = doc
    return result


def prepare(root, settings, study):
    from .preservation import verify_source
    from .runtime import assert_runtime, runtime_snapshot, validate_runtime_snapshot

    if study != STUDY or (settings['TrainIterations'], settings['RandomSeed'], settings['DownscaleFactor']) != (30000, 42, 2):
        raise ValueError('Unsupported configuration study or runtime registry')
    baseline = Path(settings['BaselineRoot']).resolve()
    directory = root / 'artifacts/jobs/configuration' / study
    path = directory / 'declaration.json'
    state_path = directory / 'state.json'
    with configuration_lock(root, directory):
        if path.exists():
            declaration = read_json(path)
            if digest_json(settings) != declaration['settings_sha256']:
                raise ValueError('Configuration study settings changed')
            resolve(baseline, declaration['plan'])
            verify_pin(root, resolve(root, declaration['source_pin']), study)
            validate_runtime_snapshot(declaration['runtime_sha256'])
            if not state_path.exists():
                write_json(state_path, initial_state(path))
            state = read_json(state_path)
            if state['declaration_sha256'] != sha256(path):
                raise ValueError('Configuration declaration changed')
            return state
        assert_runtime(root, settings)
        verify_source(root, baseline)
        if shutil.disk_usage(root).free < (settings['MinimumUpgradeFreeGiB'] + 12) * 2**30:
            raise ValueError('Projected outputs would violate disk reserve')
        runtime = digest_json(runtime_snapshot())
        scenes = audit_references(root, settings, runtime)
        plan = reference(baseline, baseline / 'project_research_improvements.md')
        source_pin = reference(root, freeze_current(root, study))
        declaration = {'study': study, 'settings_sha256': digest_json(settings), 'source_pin': source_pin,
            'plan': plan, 'scene_order': list(SCENES), 'scenes': scenes, 'runtime_sha256': runtime,
            'maximum_training_seconds': TRAIN_SECONDS_LIMIT, 'created_at': utc_now()}
        write_json(path, declaration)
        state = initial_state(path)
        write_json(state_path, state)
        return state


def configuration_lock(root, directory):
    from .runtime import gpu_lock
    return gpu_lock(root, {'SharedGpuLock': str(directory / 'queue.lock')})


def initial_state(path):
    return {'study': STUDY, 'status': 'planned', 'phase': 'preflight', 'declaration_sha256': sha256(path),
        'stages': {}, 'arms': {}, 'scenes': {}, 'created_at': utc_now()}


def guarded_worker(root, settings, tree, declaration, output, mode, arm=None, attempt=None):
    from .runtime import gpu_lock, gpu_monitor, peak_vram, run_command
    from .safety import current_guard

    check_stop()
    if shutil.disk_usage(root).free < settings['MinimumUpgradeFreeGiB'] * 2**30:
        raise SessionPaused('Configuration study disk reserve reached')
    output.mkdir(parents=True, exist_ok=True)
    argv = [sys.executable, str(tree / 'src/topic16_upgrade/teacher_worker.py'),
        '--declaration', str(declaration), '--mode', mode, '--output', str(output)]
    if arm is not None:
        argv.extend(['--arm', arm])
    if attempt is not None:
        argv.extend(['--attempt', attempt])
    identity = f'{mode}-{time.time_ns()}'
    invocation, telemetry = output / f'{identity}-command.json', output / f'{identity}-gpu.csv'
    proof = output / f'{identity}-execution.json'
    write_json(invocation, {'argv': argv, 'started_at': utc_now()})
    with gpu_lock(root, settings):
        safety = current_guard().path
        stop_path = Path(os.environ['TOPIC16_SESSION_DIRECTORY']) / 'stop.json'
        limit = TRAIN_SECONDS_LIMIT if mode == 'train' else 3600
        timer = threading.Timer(limit, lambda: write_json(stop_path,
            {'requested': True, 'reason': f'{mode} wall-time limit reached'}))
        timer.daemon = True
        timer.start()
        try:
            with gpu_monitor(root, telemetry, settings['GpuSampleSeconds']):
                run_command(root, argv, output / f'{identity}.log', cooperative_training=mode == 'train',
                    environment_overrides={'TOPIC16_TRAIN_TIME_LIMIT': str(limit), 'MKL_THREADING_LAYER': 'SEQUENTIAL'})
        finally:
            timer.cancel()
    if read_json(safety)['status'] != 'succeeded':
        raise ValueError(f'{mode} did not finish under the GPU guard')
    write_json(proof, {'status': 'succeeded', 'safety': reference(root, safety), 'command': reference(root, invocation),
        'sampled_peak_device_vram_mb': peak_vram(telemetry), 'finished_at': utc_now()})
    return [proof, safety, invocation, telemetry]


def execute(root, settings, study, resume=False):
    prepare(root, settings, study)
    directory = root / 'artifacts/jobs/configuration' / study
    with configuration_lock(root, directory):
        declaration = read_json(directory / 'declaration.json')
        state_path = directory / 'state.json'
        state = read_json(state_path)
        if state['status'] not in ('planned', 'succeeded') and not resume:
            raise ValueError('Configuration study has started. Use Resume.')
        pin, tree = verify_pin(root, resolve(root, declaration['source_pin']), study)
        state_refs = [ref for refs in state['stages'].values() for ref in refs]
        for ref in state_refs:
            resolve(root, ref)
        if state['status'] == 'succeeded':
            return state
        # New compute must use the same controller, worker, and evaluator.
        if source_files(root) != pin['source_files']:
            raise ValueError('Configuration-controller source changed after pinning')
        run_matrix(root, settings, directory, state, declaration, tree)
        return state


def run_matrix(root, settings, directory, state, declaration, tree):
    state_path = directory / 'state.json'
    session = Path(os.environ['TOPIC16_SESSION_DIRECTORY'])

    def save(**values):
        state.update(values, updated_at=utc_now())
        write_json(state_path, state)

    def stage(key, run):
        check_stop()
        if key in state['stages']:
            return
        save(status='running', phase=key, error=None)
        print(f'[configuration] {key}', flush=True)
        state['stages'][key] = [reference(root, path) for path in run()]
        save()

    def run_arm(scene, arm, doc, path, qa_output):
        arm_id = f'{scene}-{arm}'
        stage(f'{arm_id}-integration', lambda: [
            *guarded_worker(root, settings, tree, path, qa_output / arm, 'integration', arm),
            qa_output / arm / f'integration-{arm}.json'])
        if f'{arm_id}-train' not in state['stages']:
            check_stop()
            attempt = str(time.time_ns())
            output = root / 'artifacts/configuration' / STUDY / scene / arm / attempt
            record = state['arms'].setdefault(arm_id, {'attempts': []})
            record.update(attempt=attempt, output=relative(root, output), status='training')
            record['attempts'].append({'attempt': attempt, 'output': record['output'], 'started_at': utc_now()})
            write_json(session / 'active-run.json', {'scene': scene, 'arm': arm, 'attempt': attempt,
                'progress': f'artifacts/logs/{doc["study"]}-{arm}/nerfacto/{attempt}/progress.json'})
            save()

        record = state['arms'][arm_id]
        output = inside(root, record['output'])

        def train():
            evidence = guarded_worker(root, settings, tree, path, output, 'train', arm, record['attempt'])
            trained = read_json(output / 'training.json')
            if trained['step'] != 29999 or not trained['fresh_initialization']:
                raise ValueError('Final training or fresh initialization contract failed')
            record.update(status='trained', execution=reference(root, evidence[0]))
            record['attempts'][-1].update(status='trained', finished_at=utc_now())
            return [output / 'training.json', output / 'initialization.json', output / 'recipe-diff.json',
                resolve(root, {'path': trained['config'], 'sha256': trained['config_sha256']}),
                resolve(root, {'path': trained['checkpoint'], 'sha256': trained['checkpoint_sha256']}), *evidence]

        def evaluate():
            evaluated = output / 'evaluation.json'
            evidence = guarded_worker(root, settings, tree, path, output, 'evaluate', arm)
            result = read_json(evaluated)
            if result['step'] != 29999 or not result['all_gt_pixels_equal_historical'] or result['eval_views'] != doc['spec']['eval']:
                raise ValueError('Held-out evaluation did not satisfy the frozen frame contract')
            return [evaluated, *(resolve(root, f[k]) for f in result['frames'] for k in ('gt', 'pred')), *evidence]

        stage(f'{arm_id}-train', train)
        stage(f'{arm_id}-evaluate', evaluate)
        stage(f'{arm_id}-common', lambda: [score_arm(root, doc, output)])
        verify_common(output / 'common.json', doc['spec']['eval'])
        record.update(status='complete')
        save()

    try:
        for scene in declaration['scene_order']:
            doc = declaration['scenes'][scene]
            path = directory / f'{scene}.json'
            if path.exists():
                if read_json(path) != doc:
                    raise ValueError(f'{scene} worker declaration changed')
            else:
                write_json(path, doc)
            verify_inputs(doc)
            qa_output = directory / 'qa' / scene
            stage(f'{scene}-parser', lambda: [
                *guarded_worker(root, settings, tree, path, qa_output, 'preflight'),
                qa_output / 'preflight.json', *sorted(qa_output.glob('*-config.yml'))])
            for arm in doc['arms']:
                run_arm(scene, arm, doc, path, qa_output)
            for method in ('nerfacto', 'splatfacto'):
                stage(f'{scene}-{method}-reference', lambda: [score_baseline(root, doc, method)])

            def finish_scene():
                paths = publish_scene(root, doc, state)
                state['scenes'][scene] = {'status': 'complete', 'report': reference(root, paths[0])}
                return paths

            stage(f'{scene}-report', finish_scene)
        stage('study-report', lambda: publish_summary(root, state, declaration))
        save(status='succeeded', phase='complete', finished_at=utc_now())
    except BaseException as error:
        status = 'paused' if isinstance(error, SessionPaused) else 'failed'
        for record in state['arms'].values():
            if record['status'] == 'training':
                record['attempts'][-1].update(status=status, error=str(error), finished_at=utc_now())
        save(status=status, error=str(error) or type(error).__name__)
        raise


def publish_scene(root, doc, state):
    scene = doc['scene']
    baseline = Path(doc['baseline'])
    output = root / 'reports' / doc['study']
    rows, observations = {}, {}

    def add(label, common_path, scope, **metadata):
        result = verify_common(common_path, doc['spec']['eval'])
        observations[label] = result['frames']
        rows[label] = dict(scope=scope, metrics=result['metrics'], common=reference(root, common_path), **metadata)

    for method in ('nerfacto', 'splatfacto'):
        record = doc['baselines'][method]
        manifest = read_reference(baseline, record['manifest'])
        metrics = manifest['execution_metrics']
        historical = 'splatfacto' if method == 'splatfacto' else ('D' if scene == 'garden' else 'historical-nerfacto')
        add(historical, output / 'historical' / f'{method}-common.json',
            'archived fresh control' if scene == 'garden' and method == 'nerfacto' else 'archived benchmark reference',
            training_seconds=metrics['wall_time_seconds'], sampled_peak_device_vram_mb=metrics['peak_vram_mb'],
            baseline=record, native_metrics=read_reference(baseline, record['metrics'])['results'])
    for arm, ref in doc.get('reused', {}).items():
        prior = inside(root, ref['output'])
        training = read_json(prior / 'training.json')
        execution = read_json(prior / 'train-execution.json')
        add(arm, resolve(root, ref), 'reused fresh Room arm', training=training,
            training_seconds=training['training_seconds'], sampled_peak_device_vram_mb=execution['sampled_peak_device_vram_mb'],
            evaluation=reference(root, prior / 'evaluation.json'), native_metrics=read_json(prior / 'evaluation.json')['native_metrics'])
    for arm in doc['arms']:
        record = state['arms'][f'{scene}-{arm}']
        job = inside(root, record['output'])
        trained = read_json(job / 'training.json')
        add(arm, job / 'common.json', 'fresh configuration-v1 arm', training=trained,
            training_seconds=trained['training_seconds'],
            sampled_peak_device_vram_mb=read_reference(root, record['execution'])['sampled_peak_device_vram_mb'],
            evaluation=reference(root, job / 'evaluation.json'), native_metrics=read_json(job / 'evaluation.json')['native_metrics'])

    formulas = {'C-D': {'C': 1, 'D': -1}, 'gap_before': {'splatfacto': 1, 'D': -1},
        'gap_after': {'splatfacto': 1, 'C': -1}}
    if scene == 'room':
        formulas.update({'D-A': {'D': 1, 'A': -1}, 'B-C': {'B': 1, 'C': -1},
            'D-B': {'D': 1, 'B': -1}, 'A-C': {'A': 1, 'C': -1},
            'D-B-A+C': {'D': 1, 'B': -1, 'A': -1, 'C': 1}})
    contrasts = {}
    for name, terms in formulas.items():
        frames = [{k: sum(coef * observations[arm][i][k] for arm, coef in terms.items()) for k in METRICS}
            for i in range(doc['spec']['eval'])]
        psnr = [x['psnr'] for x in frames]
        contrasts[name] = {'mean': {k: mean(f[k] for f in frames) for k in METRICS},
            'median_psnr': median(psnr), 'positive_psnr_views': sum(x > 0 for x in psnr),
            'min_view': min(range(len(psnr)), key=psnr.__getitem__),
            'max_view': max(range(len(psnr)), key=psnr.__getitem__),
            'min_psnr': min(psnr), 'max_psnr': max(psnr), 'frames': frames}
    report = output / 'report.json'
    write_json(report, {'status': 'complete', 'scene': scene, 'split': doc['split'], 'rows': rows,
        'contrasts': contrasts, 'historical_control_audit': doc.get('historical_control_audit'),
        'seed': 42, 'iterations': 30000, 'completed_at': utc_now()})
    per_view = output / 'per-view.csv'
    with per_view.open('w', encoding='utf-8', newline='') as stream:
        writer = csv.writer(stream)
        writer.writerow(['comparison', 'view', *METRICS])
        for name, contrast in contrasts.items():
            for i, frame in enumerate(contrast['frames']):
                writer.writerow([name, i, *(frame[k] for k in METRICS)])
    return [report, per_view]


def publish_summary(root, state, declaration):
    output = root / 'reports' / STUDY
    output.mkdir(parents=True, exist_ok=True)
    path = output / 'summary.json'
    scenes = {scene: read_reference(root, details['report']) for scene, details in state['scenes'].items()}
    if set(scenes) != set(declaration['scene_order']) or any(r['status'] != 'complete' for r in scenes.values()):
        raise ValueError('Configuration study requires a complete report for every declared scene')
    write_json(path, {'status': 'complete', 'study': STUDY, 'new_completed_arms': len(state['arms']),
        'scenes': state['scenes'], 'completed_at': utc_now()})
    return [path]
