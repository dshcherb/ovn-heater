import json
import re
import time
from collections import namedtuple

import netaddr

import ovn_exceptions
import ovn_stats
from cms.ovn_kubernetes.advertised_route import (
    AdvertisedRouteWorkload,
    DEFAULT_VIP_SUBNET,
)
from ovn_context import Context


AdvertisedRouteStatusCfg = namedtuple(
    'AdvertisedRouteStatusCfg',
    [
        'n_advertisers',
        'n_lbs',
        'n_advertised_lbs',
        'n_backends',
        'batch_size',
        'timeout_s',
        'n_sparse_lbs',
        'n_sparse_iterations',
        'health_check_interval_s',
        'distributed',
        'advertise',
        'verify_status',
    ],
)

ADVERTISED = ('advertised', 'installed', frozenset())
WITHDRAWN_BY_MONITOR = (
    'withdrawn',
    'withdrawn',
    frozenset({('service-monitor', 'no-online-backend')}),
)


class AdvertisedRouteStatus(AdvertisedRouteWorkload):
    def __init__(self, config, clusters, global_cfg):
        test_config = config.get('advertised_route_status', {})
        workload_config = AdvertisedRouteStatusCfg(
            n_advertisers=test_config.get('n_advertisers', 1),
            n_lbs=test_config.get('n_lbs', 100),
            n_advertised_lbs=test_config.get(
                'n_advertised_lbs', test_config.get('n_lbs', 100)
            ),
            n_backends=test_config.get('n_backends', 4),
            batch_size=test_config.get('batch_size', 500),
            timeout_s=test_config.get('timeout_s', 600),
            n_sparse_lbs=test_config.get('n_sparse_lbs', 10),
            n_sparse_iterations=test_config.get('n_sparse_iterations', 3),
            health_check_interval_s=test_config.get(
                'health_check_interval_s', 1
            ),
            distributed=test_config.get('distributed', True),
            advertise=test_config.get('advertise', True),
            verify_status=test_config.get('verify_status', True),
        )
        super().__init__(config, clusters, global_cfg, workload_config)

    def distributed_lbs(self):
        return self.config.n_advertised_lbs if self.config.distributed else 0

    def route_rows(self, n_distributed=None):
        if not self.config.advertise:
            return 0
        n_distributed = (
            self.distributed_lbs() if n_distributed is None else n_distributed
        )
        n_centralized = self.config.n_advertised_lbs - n_distributed
        return self.config.n_advertisers * (
            n_centralized + n_distributed * self.config.n_backends
        )

    def status_rows(self, n_distributed=None):
        if not self.config.advertise:
            return 0
        n_distributed = (
            self.distributed_lbs() if n_distributed is None else n_distributed
        )
        return (
            self.config.n_advertisers * n_distributed * self.config.n_backends
        )

    def expected_counts(self, n_distributed=None):
        return self.route_rows(n_distributed), self.monitor_rows()

    def all_state(self, state, n_distributed=None):
        rows = self.status_rows(n_distributed)
        return {state: rows} if rows else {}

    def sparse_state(self, state):
        sparse_rows = (
            self.config.n_advertisers
            * self.config.n_sparse_lbs
            * self.config.n_backends
        )
        states = {state: sparse_rows} if sparse_rows else {}
        remaining = self.status_rows() - sparse_rows
        if remaining:
            states[WITHDRAWN_BY_MONITOR] = remaining
        return states

    def monitor_state(self, online, sparse=False):
        online_rows = self.monitor_rows(
            self.config.n_sparse_lbs if sparse and online else 0
        )
        if online and not sparse:
            online_rows = self.monitor_rows()
        states = {}
        if online_rows:
            states['online'] = online_rows
        offline_rows = self.monitor_rows() - online_rows
        if offline_rows:
            states['offline'] = offline_rows
        return states

    def expected_kernel_routes(self, online, sparse=False, n_distributed=None):
        if not self.config.advertise:
            return 0, 0
        n_distributed = (
            self.distributed_lbs() if n_distributed is None else n_distributed
        )
        n_centralized = self.config.n_advertised_lbs - n_distributed
        if not online:
            return n_centralized, 0
        n_active = self.config.n_sparse_lbs if sparse else n_distributed
        return n_centralized, min(n_active, n_distributed)

    def controller_engine_runs(self, advertiser):
        output = advertiser.run_output(
            'ovn-appctl -t ovn-controller inc-engine/show-stats',
            raise_on_error=True,
        )
        match = re.search(
            r'Node: route_exchange\s+'
            r'- recompute:\s+(\d+)\s+'
            r'- compute:\s+(\d+)',
            output,
        )
        if not match:
            raise ovn_exceptions.OvnTestException(
                f'No route_exchange statistics on {advertiser.container}'
            )
        return int(match.group(1)) + int(match.group(2))

    def engine_runs(self, cluster):
        advertisers = self.advertisers.get(
            cluster,
            cluster.worker_nodes[: self.config.n_advertisers],
        )
        return {
            advertiser: self.controller_engine_runs(advertiser)
            for advertiser in advertisers
        }

    def status_ids(self, cluster):
        if not self.config.verify_status or not self.status_rows():
            return None
        chassis_names = [
            advertiser.container for advertiser in self.advertisers[cluster]
        ]
        return cluster.sbctl.advertised_route_status_ids(
            chassis_names, DEFAULT_VIP_SUBNET
        )

    def check_status_ids(self, cluster, expected):
        if expected is not None and self.status_ids(cluster) != expected:
            raise ovn_exceptions.OvnTestException(
                'Advertised_Route_Status row identities changed while '
                'the advertised routes were stable'
            )

    def check_status_ids_preserved(self, cluster, before, adding):
        if before is None:
            return
        after = self.status_ids(cluster)
        preserved = before <= after if adding else after <= before
        if not preserved:
            raise ovn_exceptions.OvnTestException(
                'Unchanged Advertised_Route_Status rows were replaced'
            )

    def wait_for_engine_runs(self, before):
        deadline = time.perf_counter() + self.config.timeout_s
        pending = dict(before)
        while pending and time.perf_counter() < deadline:
            for advertiser, old_runs in list(pending.items()):
                if self.controller_engine_runs(advertiser) > old_runs:
                    del pending[advertiser]
            if pending:
                time.sleep(0.1)
        if pending:
            names = [advertiser.container for advertiser in pending]
            raise ovn_exceptions.OvnStatusTimeoutException(
                f'Timed out waiting for route_exchange on {names}'
            )

    def kernel_route_count(self, advertiser):
        output = advertiser.run_output(
            'ip -j -4 route show table all proto 84',
            raise_on_error=True,
        )
        table = str(1000 + advertiser.id)
        routes = [
            route
            for route in json.loads(output or '[]')
            if str(route.get('table')) == table
        ]
        return sum(
            1
            for route in routes
            if route.get('dst')
            and netaddr.IPNetwork(route['dst']).ip in DEFAULT_VIP_SUBNET
        )

    def kernel_route_priorities(self, cluster, advertiser):
        return int(
            any(
                backend.metadata == advertiser
                for backend in self.backends[cluster]
            )
        ) + int(
            any(
                backend.metadata != advertiser
                for backend in self.backends[cluster]
            )
        )

    def wait_for_kernel_routes(self, cluster, expected_vips):
        centralized_vips, distributed_vips = expected_vips
        expected = {}
        for advertiser in self.advertisers[cluster]:
            expected[advertiser.container] = (
                centralized_vips
                + distributed_vips
                * self.kernel_route_priorities(cluster, advertiser)
            )

        deadline = time.perf_counter() + self.config.timeout_s
        last = None
        while time.perf_counter() < deadline:
            last = {
                advertiser.container: self.kernel_route_count(advertiser)
                for advertiser in self.advertisers[cluster]
            }
            if last == expected:
                return
            time.sleep(0.1)
        raise ovn_exceptions.OvnStatusTimeoutException(
            'Timed out waiting for advertised kernel routes: '
            f'expected={expected}, observed={last}'
        )

    def wait_for_state(
        self,
        cluster,
        expected_states,
        expected_kernel_routes,
        expected_monitor_states,
        engine_runs_before=None,
        n_distributed=None,
    ):
        expected_routes, expected_monitors = self.expected_counts(
            n_distributed
        )
        chassis_names = [
            advertiser.container for advertiser in self.advertisers[cluster]
        ]
        expected_statuses = (
            self.status_rows(n_distributed)
            if self.config.verify_status
            else None
        )
        duration = cluster.sbctl.wait_for_advertised_route_state(
            chassis_names,
            expected_routes,
            expected_statuses,
            expected_monitors,
            expected_states=(
                expected_states if self.config.verify_status else None
            ),
            expected_monitor_states=expected_monitor_states,
            timeout_s=self.config.timeout_s,
            route_subnet=DEFAULT_VIP_SUBNET,
        )
        if engine_runs_before is not None and not self.config.verify_status:
            self.wait_for_engine_runs(engine_runs_before)
        self.wait_for_kernel_routes(cluster, expected_kernel_routes)
        return duration

    def run_setup(self, clusters):
        for cluster in clusters:
            if (
                self.config.distributed
                and self.config.verify_status
                and not cluster.sbctl.has_table('Advertised_Route_Status')
            ):
                raise ovn_exceptions.OvnInvalidConfigException()

        with Context(
            clusters, 'advertised_route_status_setup', test=self
        ) as ctx:
            for _ in ctx:
                for cluster in clusters:
                    with ovn_stats.measure('Topology mutation'):
                        self.configure_advertisers(cluster)
                        self.create_load_balancers(cluster, distributed=False)
                    with ovn_stats.measure('Initial convergence'):
                        self.wait_for_state(
                            cluster,
                            {},
                            self.expected_kernel_routes(
                                False, n_distributed=0
                            ),
                            self.monitor_state(False),
                            n_distributed=0,
                        )

    def run_distributed_transition(self, clusters):
        with Context(
            clusters,
            'advertised_route_status_distributed_transition',
            test=self,
        ) as ctx:
            for _ in ctx:
                for cluster in clusters:
                    engine_runs = self.engine_runs(cluster)
                    with ovn_stats.measure('Distributed enable mutation'):
                        self.set_load_balancers_distributed(cluster, True)
                    with ovn_stats.measure('Distributed enable convergence'):
                        self.wait_for_state(
                            cluster,
                            self.all_state(WITHDRAWN_BY_MONITOR),
                            self.expected_kernel_routes(False),
                            self.monitor_state(False),
                            engine_runs_before=engine_runs,
                        )

    def transition_sparse_distributed(self, cluster, distributed):
        action = 'restore' if distributed else 'disable'
        n_distributed = (
            self.config.n_advertised_lbs
            if distributed
            else self.config.n_advertised_lbs - self.config.n_sparse_lbs
        )
        engine_runs = self.engine_runs(cluster)
        status_ids = self.status_ids(cluster)
        with ovn_stats.measure(f'Sparse distributed {action} mutation'):
            self.set_load_balancers_distributed(
                cluster, distributed, self.config.n_sparse_lbs
            )
        with ovn_stats.measure(f'Sparse distributed {action} convergence'):
            self.wait_for_state(
                cluster,
                self.all_state(WITHDRAWN_BY_MONITOR, n_distributed),
                self.expected_kernel_routes(
                    False, n_distributed=n_distributed
                ),
                self.monitor_state(False),
                engine_runs_before=engine_runs,
                n_distributed=n_distributed,
            )
        self.check_status_ids_preserved(cluster, status_ids, distributed)

    def run_sparse_distributed_flaps(self, clusters):
        with Context(
            clusters,
            'advertised_route_status_sparse_distributed_flap',
            max_iterations=self.config.n_sparse_iterations,
            test=self,
        ) as ctx:
            for _ in ctx:
                for cluster in clusters:
                    self.transition_sparse_distributed(cluster, False)
                    self.transition_sparse_distributed(cluster, True)

    def transition_monitor_status(self, cluster, online, sparse):
        scope = 'Sparse' if sparse else 'Bulk'
        status = 'online' if online else 'offline'
        engine_runs = (
            self.engine_runs(cluster) if self.config.distributed else None
        )
        status_ids = self.status_ids(cluster)
        with ovn_stats.measure(f'{scope} {status} monitor mutation'):
            if online:
                self.start_backend_listeners(cluster, sparse)
            else:
                self.stop_backend_listeners(cluster)

        expected_states = (
            self.sparse_state(ADVERTISED)
            if sparse and online
            else self.all_state(ADVERTISED if online else WITHDRAWN_BY_MONITOR)
        )
        with ovn_stats.measure(f'{scope} {status} monitor convergence'):
            self.wait_for_state(
                cluster,
                expected_states,
                self.expected_kernel_routes(online, sparse),
                self.monitor_state(online, sparse),
                engine_runs_before=engine_runs,
            )
        self.check_status_ids(cluster, status_ids)

    def run_monitor_status_transition(self, clusters, online):
        status = 'online' if online else 'offline'
        with Context(
            clusters,
            f'advertised_route_status_bulk_{status}',
            test=self,
        ) as ctx:
            for _ in ctx:
                for cluster in clusters:
                    self.transition_monitor_status(
                        cluster, online, sparse=False
                    )

    def run_sparse_monitor_flaps(self, clusters):
        with Context(
            clusters,
            'advertised_route_status_sparse_flap',
            max_iterations=self.config.n_sparse_iterations,
            test=self,
        ) as ctx:
            for _ in ctx:
                for cluster in clusters:
                    self.transition_monitor_status(cluster, True, sparse=True)
                    self.transition_monitor_status(cluster, False, sparse=True)

    def run_forced_recompute(self, clusters):
        with Context(
            clusters,
            'advertised_route_status_forced_recompute',
            test=self,
        ) as ctx:
            for _ in ctx:
                for cluster in clusters:
                    before = self.engine_runs(cluster)
                    status_ids = self.status_ids(cluster)
                    with ovn_stats.measure('Unchanged full recompute'):
                        for advertiser in self.advertisers[cluster]:
                            advertiser.run_output(
                                'ovn-appctl -t ovn-controller '
                                'inc-engine/recompute',
                                raise_on_error=True,
                            )
                        self.wait_for_engine_runs(before)
                        self.wait_for_state(
                            cluster,
                            self.all_state(WITHDRAWN_BY_MONITOR),
                            self.expected_kernel_routes(False),
                            self.monitor_state(False),
                        )
                    self.check_status_ids(cluster, status_ids)

    def run_sb_reconnect(self, clusters):
        with Context(
            clusters,
            'advertised_route_status_sb_reconnect',
            test=self,
        ) as ctx:
            for _ in ctx:
                for cluster in clusters:
                    before = self.engine_runs(cluster)
                    status_ids = self.status_ids(cluster)
                    with ovn_stats.measure('Southbound reconnect mutation'):
                        for central in cluster.central_nodes:
                            central.run_output(
                                'ovs-appctl -t /run/ovn/ovnsb_db.ctl '
                                'ovsdb-server/reconnect',
                                raise_on_error=True,
                            )
                    with ovn_stats.measure('Southbound reconnect convergence'):
                        self.wait_for_engine_runs(before)
                        self.wait_for_state(
                            cluster,
                            self.all_state(WITHDRAWN_BY_MONITOR),
                            self.expected_kernel_routes(False),
                            self.monitor_state(False),
                        )
                    self.check_status_ids(cluster, status_ids)

    def run_cleanup(self, clusters):
        with Context(
            clusters,
            'advertised_route_status_cleanup',
            brief_report=True,
            test=self,
        ) as ctx:
            for _ in ctx:
                for cluster in clusters:
                    engine_runs = (
                        self.engine_runs(cluster)
                        if self.config.advertise
                        else None
                    )
                    with ovn_stats.measure('Topology cleanup mutation'):
                        self.destroy_topology(cluster)
                    verify_status = (
                        self.config.distributed and self.config.verify_status
                    )
                    with ovn_stats.measure(
                        'Route and status cleanup convergence'
                    ):
                        cluster.sbctl.wait_for_advertised_route_state(
                            [
                                advertiser.container
                                for advertiser in self.advertisers[cluster]
                            ],
                            0,
                            0 if verify_status else None,
                            0,
                            expected_states={} if verify_status else None,
                            expected_monitor_states={},
                            timeout_s=self.config.timeout_s,
                            route_subnet=DEFAULT_VIP_SUBNET,
                        )
                        if engine_runs is not None:
                            self.wait_for_engine_runs(engine_runs)
                        self.wait_for_kernel_routes(cluster, (0, 0))

    def run(self, clusters, global_cfg):
        self.run_setup(clusters)
        if self.config.distributed:
            self.run_distributed_transition(clusters)
            self.run_sparse_distributed_flaps(clusters)
        self.run_monitor_status_transition(clusters, online=True)
        self.run_monitor_status_transition(clusters, online=False)
        self.run_sparse_monitor_flaps(clusters)
        self.run_forced_recompute(clusters)
        self.run_sb_reconnect(clusters)
        if global_cfg.cleanup:
            self.run_cleanup(clusters)
