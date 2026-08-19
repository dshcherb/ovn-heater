#!/usr/bin/env python3

import argparse
from collections import defaultdict
import csv
import json
from pathlib import Path
import statistics


PROCESSES = {'ovn-controller', 'ovn-northd', 'ovnsb_db', 'ovs-vswitchd'}


def timing_samples(result_dir):
    samples = {}
    for path in sorted(result_dir.glob('*-report.json')):
        report = json.loads(path.read_text())
        if report.get('version') != 1:
            raise ValueError(f'Unsupported report version in {path}')
        grouped = defaultdict(list)
        for measurement in report.get('measurements', []):
            if measurement.get('failed'):
                raise ValueError(f'Failed measurement in {path}')
            grouped[measurement['counter']].append(measurement['seconds'])
        for counter, values in grouped.items():
            key = f"timing/{report['test_name']}/{counter}"
            samples[key] = (statistics.median(values), 'seconds')
    return samples


def process_samples(result_dir):
    instances = defaultdict(list)
    for path in result_dir.glob('logs/**/process-stats.json'):
        try:
            snapshots = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        for timestamp, snapshot in snapshots.items():
            for identity, usage in snapshot.items():
                process = identity.split('|', 1)[0]
                if process not in PROCESSES:
                    continue
                instances[(process, identity)].append(
                    (
                        float(timestamp),
                        usage.get('cpu_seconds'),
                        float(usage['rss']),
                    )
                )

    cpu = defaultdict(float)
    rss = defaultdict(float)
    has_cpu = defaultdict(bool)
    for (process, _identity), values in instances.items():
        values.sort()
        rss[process] += max(value[2] for value in values)
        cpu_values = [
            float(value[1]) for value in values if value[1] is not None
        ]
        if len(cpu_values) > 1:
            cpu[process] += max(0.0, cpu_values[-1] - cpu_values[0])
            has_cpu[process] = True

    samples = {}
    for process in sorted(rss):
        samples[f'process/{process}/peak-rss-sum'] = (
            rss[process] / (1024 * 1024),
            'MiB',
        )
        if has_cpu[process]:
            samples[f'process/{process}/cpu-time'] = (
                cpu[process],
                'cpu-seconds',
            )
    return samples


def load_runs(root):
    manifest = root / 'perf-runs.tsv'
    with manifest.open(newline='') as stream:
        rows = list(csv.DictReader(stream, delimiter='\t'))
    if not rows:
        raise ValueError(f'No runs in {manifest}')

    runs = []
    for row in rows:
        result_dir = root / row['result_dir']
        if not result_dir.is_dir():
            raise FileNotFoundError(result_dir)
        samples = timing_samples(result_dir)
        samples.update(process_samples(result_dir))
        runs.append({**row, 'samples': samples})
    return runs


def aggregate(runs):
    grouped = defaultdict(list)
    units = {}
    for run in runs:
        for metric, (value, unit) in run['samples'].items():
            key = (run['comparison'], run['scenario'], metric, run['side'])
            grouped[key].append(value)
            units[(run['comparison'], run['scenario'], metric)] = unit

    rows = []
    metrics = sorted({key[:3] for key in grouped})
    for comparison, scenario, metric in metrics:
        baseline = grouped.get((comparison, scenario, metric, 'baseline'), [])
        candidate = grouped.get(
            (comparison, scenario, metric, 'candidate'), []
        )
        if not baseline or not candidate:
            continue
        baseline_median = statistics.median(baseline)
        candidate_median = statistics.median(candidate)
        delta = None
        if baseline_median:
            delta = 100 * (candidate_median / baseline_median - 1)
        rows.append(
            {
                'comparison': comparison,
                'scenario': scenario,
                'metric': metric,
                'unit': units[(comparison, scenario, metric)],
                'baseline_median': baseline_median,
                'candidate_median': candidate_median,
                'delta_percent': delta,
                'baseline_runs': len(baseline),
                'candidate_runs': len(candidate),
            }
        )
    return rows


def markdown(runs, rows):
    lines = [
        '# Advertised route performance',
        '',
        'These measurements are directional. Shared GitHub runners are not '
        'used as a performance gate.',
        '',
    ]
    refs = {}
    for run in runs:
        refs[(run['comparison'], run['side'])] = (run['ref'], run['sha'])

    comparisons = sorted({row['comparison'] for row in rows})
    for comparison in comparisons:
        baseline_ref, baseline_sha = refs[(comparison, 'baseline')]
        candidate_ref, candidate_sha = refs[(comparison, 'candidate')]
        lines.extend(
            [
                f'## {comparison}',
                '',
                f'Baseline: `{baseline_ref}` at `{baseline_sha}`  ',
                f'Candidate: `{candidate_ref}` at `{candidate_sha}`',
                '',
            ]
        )
        scenarios = sorted(
            {
                row['scenario']
                for row in rows
                if row['comparison'] == comparison
            }
        )
        for scenario in scenarios:
            lines.extend(
                [
                    f'### {scenario}',
                    '',
                    '| Metric | Baseline | Candidate | Delta | Runs |',
                    '| --- | ---: | ---: | ---: | ---: |',
                ]
            )
            for row in rows:
                if (
                    row['comparison'] != comparison
                    or row['scenario'] != scenario
                ):
                    continue
                delta = (
                    'n/a'
                    if row['delta_percent'] is None
                    else f"{row['delta_percent']:+.2f}%"
                )
                count = f"{row['baseline_runs']}/{row['candidate_runs']}"
                lines.append(
                    f"| {row['metric']} ({row['unit']}) | "
                    f"{row['baseline_median']:.3f} | "
                    f"{row['candidate_median']:.3f} | {delta} | {count} |"
                )
            lines.append('')
    return '\n'.join(lines)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('result_root', type=Path)
    args = parser.parse_args()

    root = args.result_root.resolve()
    runs = load_runs(root)
    rows = aggregate(runs)
    (root / 'comparison.json').write_text(json.dumps(rows, indent=2) + '\n')
    report = markdown(runs, rows)
    (root / 'SUMMARY.md').write_text(report + '\n')
    print(report)


if __name__ == '__main__':
    main()
