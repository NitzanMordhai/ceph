"""
Record what each mon, mgr and osd cost over a job.

The ceph task calls collect() once, before it stops the daemons. The perf
counters are cumulative, so a single dump covers the daemon's whole life.
"""

import fnmatch
import json
import logging
import os
import time

from teuthology import misc

log = logging.getLogger(__name__)

# Counters shown in the table, as <section>.<name> patterns. When a pattern
# matches several counters the busiest is shown. The json has every counter.
LATENCIES = {
    'mon': ['paxos.commit_latency'],
    'mgr': ['finisher-*.complete_latency'],
    # without the time in the op queue, which follows the load of the test
    'osd': ['osd.op_r_process_latency', 'osd.op_w_process_latency',
            'bluestore.txc_commit_lat'],
}


def parse_ps(listing, type_, id_, cluster):
    """
    Find a daemon in 'ps -eo etimes=,cputimes=,rss=,args=' output.

    Matches on the program itself: sudo and daemon-helper have the daemon's
    whole command line in their own arguments.
    """
    for line in listing.splitlines():
        fields = line.split()
        if len(fields) < 4:
            continue
        args = fields[3:]
        if not os.path.basename(args[0]).startswith('ceph-' + type_):
            continue
        opts = dict(zip(args, args[1:]))
        if opts.get('-i') == id_ and opts.get('--cluster', cluster) == cluster:
            return {'uptime_s': int(fields[0]), 'cpu_s': int(fields[1]),
                    'rss_mb': int(fields[2]) // 1024}
    return {}


def busiest(perf, pattern):
    """
    (name, average ms, count) of the matching counter with the most total
    time, or None. The worst average is usually a startup call that ran a
    few times.
    """
    found = []
    for section, counters in perf.items():
        for name, value in counters.items():
            full = '%s.%s' % (section, name)
            if (fnmatch.fnmatchcase(full, pattern)
                    and isinstance(value, dict) and value.get('avgcount')):
                found.append((value['sum'], full, value['avgcount']))
    if not found:
        return None
    total, full, count = max(found)
    return full, total / count * 1000, count


def format_table(daemons):
    row = '%-10s %8s %7s %6s %8s  %s'
    lines = [row % ('daemon', 'uptime_s', 'cpu_s', 'cpu_%', 'rss_mb',
                    'average latency')]
    for name, d in daemons.items():
        cpu = '-'
        if d.get('uptime_s'):
            cpu = '%.1f' % (100.0 * d['cpu_s'] / d['uptime_s'])
        notes = []
        if d['perf'] is None:
            notes.append('no perf dump')
        for pattern in LATENCIES[name.split('.')[0]]:
            hit = busiest(d['perf'] or {}, pattern)
            if hit:
                notes.append('%s %.2f ms (n=%d)' % hit)
        if d.get('restarted'):
            notes.append('RESTARTED, covers the last start only')
        lines.append(row % (name, d.get('uptime_s', '-'), d.get('cpu_s', '-'),
                            cpu, d.get('rss_mb', '-'), ', '.join(notes)))
    return '\n'.join(lines)


def _collect(ctx, config, job_seconds):
    cluster = config['cluster']
    manager = ctx.managers[cluster]
    daemons = {}
    for type_ in LATENCIES:
        is_type = misc.is_type(type_, cluster)
        for remote, roles in ctx.cluster.only(is_type).remotes.items():
            listing = remote.sh(['ps', '-ww', '-eo',
                                 'etimes=,cputimes=,rss=,args='],
                                quiet=True)
            for role in filter(is_type, roles):
                id_ = misc.split_role(role)[2]
                d = parse_ps(listing, type_, id_, cluster)
                if d:
                    d['restarted'] = d['uptime_s'] < int(job_seconds)
                d['perf'] = None
                daemons['%s.%s' % (type_, id_)] = d
                if type_ == 'osd' and config.get('crimson_compat'):
                    # no 'perf dump', and it does not time its ops
                    continue
                try:
                    d['perf'] = json.loads(manager.admin_socket(
                        type_, id_, ['perf', 'dump'],
                        timeout=30, quiet=True).stdout.getvalue())
                except Exception as e:
                    # e.g. an osd that the job stopped
                    log.info('no perf dump from %s: %s', role, e)
    return daemons


def collect(ctx, config, started_at):
    """
    Log a table and archive perf_summary.<cluster>.json. Never fails the job.

    :param started_at: time.time() when all the daemons had been started
    """
    if config.get('valgrind'):
        log.info('perf summary skipped, valgrind timings mean nothing')
        return
    cluster = config['cluster']
    try:
        # still listed after the thrasher itself has stopped
        if ctx.ceph[cluster].thrashers:
            log.info('perf summary skipped, the job ran a thrasher')
            return
        daemons = _collect(ctx, config, time.time() - started_at)
        log.info('perf summary of cluster %s:\n%s', cluster,
                 format_table(daemons))
        if ctx.archive is not None:
            path = os.path.join(ctx.archive, 'perf_summary.%s.json' % cluster)
            with open(path, 'w') as f:
                json.dump({k: ctx.config.get(k) for k in
                           ('description', 'sha1', 'flavor')}
                          | {'daemons': daemons}, f)
    except Exception:
        log.exception('perf summary failed, ignoring')
