import json
from io import StringIO
from types import SimpleNamespace

from tasks import perf_summary

PS = """\
  900     0  5000 sudo adjust-ulimits ceph-coverage /c daemon-helper kill ceph-osd -f --cluster ceph -i 1
  900    45 204800 ceph-osd -f --cluster ceph -i 1
  900     9 102400 ceph-osd -f --cluster backup -i 1
  100     2 102400 /usr/bin/ceph-osd-crimson -f --cluster ceph -i 11
"""


def avg(total, count):
    return {'avgcount': count, 'sum': total, 'avgtime': 0}


def test_parse_ps():
    assert perf_summary.parse_ps(PS, 'osd', '1', 'ceph') == {
        'uptime_s': 900, 'cpu_s': 45, 'rss_mb': 200}
    assert perf_summary.parse_ps(PS, 'osd', '1', 'backup')['cpu_s'] == 9
    assert perf_summary.parse_ps(PS, 'osd', '11', 'ceph')['uptime_s'] == 100
    assert perf_summary.parse_ps(PS, 'osd', '2', 'ceph') == {}
    assert perf_summary.parse_ps(PS, 'mon', '1', 'ceph') == {}


def test_busiest():
    perf = {'finisher-a': {'complete_latency': avg(0.5, 100), 'queue_len': 0},
            'finisher-startup': {'complete_latency': avg(0.4, 2)},
            'finisher-idle': {'complete_latency': avg(0, 0)}}
    assert perf_summary.busiest(perf, 'finisher-*.complete_latency') == (
        'finisher-a.complete_latency', 5.0, 100)
    assert perf_summary.busiest(perf, 'osd.*') is None


def test_format_table():
    table = perf_summary.format_table({
        'osd.0': {'uptime_s': 900, 'cpu_s': 45, 'rss_mb': 200,
                  'restarted': True,
                  'perf': {'osd': {'op_w_process_latency': avg(1.0, 500)}}},
        'osd.1': {'perf': None}}).splitlines()
    assert '5.0' in table[1].split()
    assert 'osd.op_w_process_latency 2.00 ms (n=500)' in table[1]
    assert 'RESTARTED' in table[1]
    assert 'no perf dump' in table[2]


def test_collect_never_raises():
    # no managers, no cluster: everything inside fails
    perf_summary.collect(SimpleNamespace(), {'cluster': 'ceph'}, 0)


def test_collect_skips_thrashed_cluster(tmp_path):
    # the other cluster of the job is still measured
    ctx = SimpleNamespace(
        archive=str(tmp_path), config={}, managers={'a': None, 'b': None},
        cluster=SimpleNamespace(only=lambda _: SimpleNamespace(remotes={})),
        ceph={'a': SimpleNamespace(thrashers=['thrashosds']),
              'b': SimpleNamespace(thrashers=[])})
    for cluster in 'a', 'b':
        perf_summary.collect(ctx, {'cluster': cluster}, 0)
    assert [p.name for p in tmp_path.iterdir()] == ['perf_summary.b.json']


def test_collect_crimson(tmp_path):
    # the osd has cpu and rss only, and is not asked for a perf dump
    asked = []

    def admin_socket(type_, id_, command, timeout, quiet):
        asked.append(type_)
        return SimpleNamespace(stdout=StringIO('{}'))

    remote = SimpleNamespace(sh=lambda args, quiet: PS)
    ctx = SimpleNamespace(
        archive=str(tmp_path), config={},
        managers={'ceph': SimpleNamespace(admin_socket=admin_socket)},
        cluster=SimpleNamespace(only=lambda _: SimpleNamespace(
            remotes=SimpleNamespace(
                items=lambda: [(remote, ['mon.a', 'osd.1'])]))),
        ceph={'ceph': SimpleNamespace(thrashers=[])})
    perf_summary.collect(ctx, {'cluster': 'ceph', 'crimson_compat': True}, 0)
    daemons = json.loads(
        (tmp_path / 'perf_summary.ceph.json').read_text())['daemons']
    assert asked == ['mon']
    assert daemons['osd.1']['cpu_s'] == 45
    assert daemons['osd.1']['perf'] is None
