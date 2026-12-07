"""Analyze complete, verified timing samples without changing their files."""
import argparse
import csv
import json
import math
import random
import statistics
from pathlib import Path

from ..configuration import EXPECTED, REPETITIONS, WARMUPS
from ..integrity import file_digest, load_checkpoint, save_checkpoint
from ..measurements import summarize
from ..runner import source_hashes
from ..workflow import checked_artifacts, stamp, stage_is_complete


def median_interval(values):
    """Use the 10th and 21st ordered observations of a complete 30-run sample."""
    if len(values) != 30 or not all(math.isfinite(v) for v in values):
        raise ValueError('The median interval requires 30 finite observations.')
    ordered = sorted(values)
    return [ordered[9], ordered[20]]


def paired_effect(a, b, draws=10000, seed=2713):
    """Resample matched repetition pairs, preserving the balanced execution order.

    The interval is conditional on independent pairs and the observed session.
    It does not account for drift between sessions or prove causal effects.
    """
    if len(a) != REPETITIONS or len(b) != REPETITIONS or draws < 1:
        raise ValueError('Complete paired samples and a positive draw count are required.')
    if any(not math.isfinite(v) or v <= 0 for v in a + b):
        raise ValueError('Latency must be finite and positive.')
    rng = random.Random(seed)
    differences, ratios = [], []
    # Resample pairs within odd/even repetition groups to preserve the order balance.
    for _ in range(draws):
        indices = [rng.choice(range(start, len(a), 2)) for start in (0, 1)
                   for _ in range(len(a[start::2]))]
        ma = statistics.median(a[i] for i in indices)
        mb = statistics.median(b[i] for i in indices)
        differences.append(ma - mb)
        ratios.append(ma / mb)
    def interval(values):
        ordered = sorted(values)
        return [ordered[int(.025 * (len(values)-1))], ordered[int(.975 * (len(values)-1))]]
    return {'median_difference_ms': statistics.median(a) - statistics.median(b),
            'median_ratio': statistics.median(a) / statistics.median(b),
            'approx_paired_bootstrap_difference_ci95_ms': interval(differences),
            'approx_paired_bootstrap_ratio_ci95': interval(ratios),
            'draws': draws, 'seed': seed,
            'assumptions': 'Independent repetition pairs within order groups; one session only.'}


def read_sample(path, names, expected=None):
    """Reject partial or invalid timing samples and retain their repetition numbers."""
    with path.open(newline='', encoding='utf-8') as stream:
        rows = list(csv.DictReader(stream))
    if len(rows) != len(names) * (WARMUPS + REPETITIONS):
        raise ValueError(f'Incorrect number of executions: {path}')
    if [int(r['sequence']) for r in rows] != list(range(1, len(rows)+1)):
        raise ValueError(f'Incorrect execution sequence: {path}')
    expected = EXPECTED if expected is None else expected
    groups = {}
    for name in names:
        selected = [r for r in rows if r['query_id'] == name]
        for phase, count in [('warmup', WARMUPS), ('measured', REPETITIONS)]:
            phase_rows = [r for r in selected if r['phase'] == phase]
            if sorted(int(r['repetition']) for r in phase_rows) != list(range(1, count+1)):
                raise ValueError(f'Incomplete or duplicate repetitions: {name} {phase}')
        for r in selected:
            if r['valid'] != 'True' or int(r['violations']) != expected[name] or int(r['expected']) != expected[name]:
                raise ValueError(f'Unexpected violation count: {name}')
            if not math.isfinite(float(r['client_elapsed_ms'])) or float(r['client_elapsed_ms']) <= 0:
                raise ValueError(f'Invalid client latency: {name}')
        groups[name] = sorted((r for r in selected if r['phase'] == 'measured'),
                              key=lambda r: int(r['repetition']))
    return groups


def values(rows, field='client_elapsed_ms'):
    return [float(row[field]) for row in rows]


def describe(rows):
    """Report client statistics and separate server fields without inventing a decomposition."""
    client = values(rows)
    out = summarize(client)
    out['median_ci_ms'] = median_interval(client)
    out['median_ci_coverage'] = 1 - 2 * sum(math.comb(30, k) for k in range(10)) / 2**30
    for field in ('server_available_ms', 'server_consumed_ms'):
        observed = [float(r[field]) for r in rows if r.get(field) not in ('', None)]
        if any(not math.isfinite(v) or v < 0 for v in observed):
            raise ValueError(f'Invalid server timing field: {field}')
        out[field] = {'n': len(observed), 'median_ms': statistics.median(observed) if observed else None,
                      'mean_ms': statistics.mean(observed) if observed else None}
    return out


def descriptive_effect(a, b):
    ma, mb = statistics.median(a), statistics.median(b)
    return {'median_difference_ms': ma - mb, 'median_ratio': ma / mb,
            'median_reduction_pct': 100 * (1 - mb / ma),
            'interpretation': 'Descriptive sequential-block comparison; time-order effects are not isolated.'}


def analyze(workspace):
    """Use only samples linked to complete checkpoints and verified file hashes."""
    workspace = Path(workspace)
    source = load_checkpoint(workspace / 'source.json')
    copy = load_checkpoint(workspace / 'copy.json')
    copy_hash = file_digest(workspace / 'copy.json')
    hashes = source_hashes()
    if (source['code_sha256'] != hashes or copy['code_sha256'] != hashes
            or copy['source_sha256'] != file_digest(workspace / 'source.json')):
        raise RuntimeError('Reference or copy provenance does not match the repository.')
    groups, files = {}, {}
    def add(stage, expected_samples):
        report = load_checkpoint(workspace / f'{stage}.json')
        folder = workspace / report['folder']
        if stage == 'r7_comparison':
            from ..experiments.rule7 import experiment_hashes
            if (report['copy_sha256'] != copy_hash or report['code_sha256'] != hashes
                    or report['experiment_sha256'] != experiment_hashes()
                    or report['artifacts'] != checked_artifacts(folder)):
                raise RuntimeError('Rule 7 checkpoint or artifacts have changed.')
        elif not stage_is_complete(workspace, stage, copy_hash):
            raise RuntimeError(f'Missing completed stage: {stage}')
        for label, relative, names in expected_samples:
            matches = list(folder.glob(relative))
            if len(matches) != 1:
                raise RuntimeError(f'Expected one timing file: {stage} {label}')
            path = matches[0]
            files[str(path.relative_to(workspace))] = file_digest(path)
            if label == 'r1-access':
                # Verify actual order before treating repetitions as matched pairs.
                with path.open(newline='') as stream:
                    rows = list(csv.DictReader(stream))
                from ..measurements import schedule
                actual = [(r['phase'], int(r['repetition']), r['query_id']) for r in rows]
                if actual != list(schedule('r1-access')):
                    raise RuntimeError('Rule 1 sample does not follow the paired schedule.')
            for name, rows in read_sample(path, names).items():
                groups[f'{label}/{name}'] = rows
    add('baseline', [('baseline', 'baseline_timing/*/raw_timings.csv', [f'R{i}' for i in range(1,8)])])
    add('r1_access', [('r1-access', 'r1-access_timing/*/raw_timings.csv', ['R1','R1_scan'])])
    add('r4_comparison', [(f'r4-{c}', f'r4-{c}_timing/*/raw_timings.csv', ['R4']) for c in ('a','b')])
    comparisons = {'R1_scan_to_index': paired_effect(values(groups['r1-access/R1_scan']), values(groups['r1-access/R1'])),
                   'R4_A_to_B': descriptive_effect(values(groups['r4-a/R4']), values(groups['r4-b/R4']))}
    if (workspace / 'r7_comparison.json').exists():
        add('r7_comparison', [(f'r7-{c}', f'r7-{c}/raw_timings.csv', ['R7']) for c in ('a','b')])
        comparisons['R7_A_to_B'] = descriptive_effect(values(groups['r7-a/R7']), values(groups['r7-b/R7']))
    # Helper stages have separate executable hashes and leave the earlier checkpoints intact.
    for rule, stage in (('R4', 'r4_helpers'), ('R5', 'r5_helpers')):
        if not (workspace / f'{stage}.json').exists():
            continue
        if not (workspace / 'r7_comparison.json').exists():
            raise RuntimeError('Helper results require the completed Rule 7 prerequisite.')
        from ..experiments import helpers
        if not helpers.verify_completed(workspace, rule, copy_hash):
            raise RuntimeError(f'Missing completed stage: {stage}')
        checkpoint = load_checkpoint(workspace / f'{stage}.json')
        folder = workspace / checkpoint['folder']
        for config in helpers.CONFIGURATIONS[rule]:
            path = folder / config / 'raw_timings.csv'
            files[str(path.relative_to(workspace))] = file_digest(path)
            groups[f'{stage}-{config}/{rule}'] = read_sample(path, [rule])[rule]
        pairs = [('a', 'c'), ('c', 'd'), ('a', 'd')]
        if 'b' in helpers.CONFIGURATIONS[rule]:
            pairs += [('a', 'b'), ('b', 'c'), ('b', 'd')]
        for a, b in pairs:
            comparisons[f'{rule}_helpers_{a.upper()}_to_{b.upper()}'] = descriptive_effect(
                values(groups[f'{stage}-{a}/{rule}']), values(groups[f'{stage}-{b}/{rule}']))
    if (workspace / 'targeted_validation.json').exists():
        from ..experiments import targeted
        from types import SimpleNamespace
        targeted.prerequisites(workspace, SimpleNamespace(uri=copy['uri']))
        folder = targeted.verify_completed(workspace, copy_hash)
        for case in targeted.CASES:
            path = folder / case / 'raw_timings.csv'
            meta = load_checkpoint(folder / case / 'metadata.json')
            if meta['case'] != case:
                raise RuntimeError('Targeted sample case mismatch.')
            result = targeted.analyze_case(folder / case)
            files[str(path.relative_to(workspace))] = file_digest(path)
            for mode, rows in read_sample(path, ['full','targeted'], expected=meta['expected']).items():
                groups[f'targeted/{case}/{mode}'] = rows
            comparisons[f'targeted_{case}'] = result['comparison']
    # Committed update cycles are a different workload from read-only executions.
    # Keep their counts and timing phases separate; never pool them with E3-E7.
    update_statistics, update_comparisons, update_rows = {}, {}, {}
    if any((workspace/f'r{i}_updates.json').exists() for i in range(1,8)):
        from ..experiments import updates
        from types import SimpleNamespace
        updates.prerequisites(workspace, SimpleNamespace(uri=copy['uri']))
        for rule, configs in updates.CONFIGURATIONS.items():
            folder=updates.verify_completed(workspace,rule,copy_hash)
            if folder is None:
                continue
            for config in configs:
                path=folder/config/'update_timings.csv'
                result=updates.analyze_config(folder/config)
                name=f'{rule}-{config}'
                files[str(path.relative_to(workspace))]=file_digest(path)
                update_rows[name]=result.pop('rows')
                update_statistics[name]=result
            pairs=[('a',c) for c in configs[1:]]
            if 'c' in configs: pairs.append(('c','d'))
            if 'b' in configs and 'd' in configs: pairs.append(('b','d'))
            for left,right in pairs:
                a=update_rows[f'{rule}-{left}']; b=update_rows[f'{rule}-{right}']
                update_comparisons[f'{rule}_{left.upper()}_to_{right.upper()}']={
                    metric:descriptive_effect(values(a,metric),values(b,metric))
                    for metric in ('update_ms','discovery_ms','validation_ms','end_to_end_ms')}
    # The scalability experiment uses fresh samples and the same fixed scopes at every size.
    scaling_statistics, scaling_comparisons, scaling_workloads = {}, {}, {}
    scaling_groups = {}
    from ..experiments import scalability_run
    if any((workspace/(scalability_run.stage_name(size)+'.json')).exists() for size in scalability_run.SIZES):
        from types import SimpleNamespace
        _, _, _, baseline = scalability_run.scalability.prerequisites(workspace, SimpleNamespace(uri=copy['uri']))
        graphs, fixed, provenance = scalability_run.accepted_inputs(workspace,copy,copy_hash,baseline)
        for size in scalability_run.SIZES:
            folder = scalability_run.verify_completed(workspace,size,provenance)
            if folder is None: continue
            graph=graphs[size]
            scaling_workloads[size]={'graph':graph['stats'],'fixed_scopes':fixed,
                'scope_characteristics':json.loads((folder/'scope_characteristics.json').read_text())}
            for rule, configs in scalability_run.CONFIGURATIONS.items():
                for config in configs:
                    sample=folder/rule/config; path=sample/'raw_timings.csv'
                    meta=load_checkpoint(sample/'metadata.json')
                    expected={'full':len(graph['expected'][rule]),
                        'targeted':len(scalability_run.targeted.project(rule,graph['expected'][rule],fixed[rule]))}
                    if (meta['size'],meta['rule'],meta['configuration'],meta['database'],meta['parameters'],meta['expected']) != (size,rule,config,graph['database'],fixed[rule],expected):
                        raise RuntimeError('Scalability sample metadata differs from accepted workload.')
                    result=scalability_run.targeted.analyze_case(sample)
                    name=f'{size}/{rule}/{config}'
                    files[str(path.relative_to(workspace))]=file_digest(path)
                    scaling_statistics[name]=result['statistics']
                    scaling_comparisons[name+'/full_to_targeted']=result['comparison']
                    for mode,rows in read_sample(path,['full','targeted'],expected=expected).items():
                        scaling_groups[f'{name}/{mode}']=rows
                        groups[f'scalability/{name}/{mode}']=rows
            for rule,configs in scalability_run.CONFIGURATIONS.items():
                for config in configs[1:]:
                    for mode in ('full','targeted'):
                        a=f'{size}/{rule}/a/{mode}'; b=f'{size}/{rule}/{config}/{mode}'
                        scaling_comparisons[f'{size}/{rule}/a_to_{config}/{mode}']=descriptive_effect(values(scaling_groups[a]),values(scaling_groups[b]))
        # Across sizes, report descriptive growth ratios, not paired estimates.
        for rule,configs in scalability_run.CONFIGURATIONS.items():
            for config in configs:
                for mode in ('full','targeted'):
                    for small,large in [('small','medium'),('medium','full'),('small','full')]:
                        a=f'{small}/{rule}/{config}/{mode}'; b=f'{large}/{rule}/{config}/{mode}'
                        if a in scaling_groups and b in scaling_groups:
                            scaling_comparisons[f'{rule}/{config}/{mode}/{small}_to_{large}']={
                                'larger_to_smaller_median_latency_ratio':statistics.median(values(scaling_groups[b]))/statistics.median(values(scaling_groups[a])),
                                'larger_to_smaller_node_ratio':graphs[large]['stats']['nodes']/graphs[small]['stats']['nodes'],
                                'larger_to_smaller_relationship_ratio':graphs[large]['stats']['relationships']/graphs[small]['stats']['relationships'],
                                'interpretation':'Descriptive comparison of size, composition and physical storage; not a causal or complexity estimate.'}
    return {'status': 'complete', 'timing_file_sha256': files, 'analysis_code_sha256': file_digest(Path(__file__)),
            'measured_scalability_executions':sum(map(len,scaling_groups.values())),
            'scalability_statistics':scaling_statistics,'scalability_comparisons':scaling_comparisons,
            'scalability_workloads':scaling_workloads,
            'measured_update_cycles':sum(map(len,update_rows.values())), 'update_statistics':update_statistics,
            'update_comparisons':update_comparisons,
            'measured_executions': sum(map(len, groups.values())),
            'statistics': {name: describe(rows) for name, rows in groups.items()}, 'comparisons': comparisons,
            'interval_limitations': 'Median interval assumes independent observations and continuity; mean interval uses an approximate t distribution. Serial dependence, skew and thermal drift can affect coverage.'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--workspace', default='experiment_workspace')
    args = parser.parse_args()
    workspace = Path(args.workspace)
    if (workspace / '.running').exists():
        raise RuntimeError('Finish the benchmark before analyzing its results.')
    output = workspace / 'analysis' / f'{stamp()}_statistics.json'
    save_checkpoint(output, analyze(workspace))
    print(f'PASS: verified statistics saved to {output}')


if __name__ == '__main__':
    main()
