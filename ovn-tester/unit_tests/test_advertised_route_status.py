import contextlib
import threading
import unittest
import uuid
from types import SimpleNamespace
from unittest import mock

import netaddr

import ovn_exceptions
from cms.ovn_kubernetes.tests.advertised_route_status import (
    ADVERTISED,
    WITHDRAWN_BY_MONITOR,
    AdvertisedRouteStatus,
)
from ovn_utils import LoadBalancer, OvnNbctl, OvnSbctl


class AdvertisedRouteStatusTest(unittest.TestCase):
    def make_test(self, **overrides):
        test_config = {
            'n_advertisers': 2,
            'n_lbs': 5,
            'n_backends': 3,
            'n_sparse_lbs': 2,
            'n_sparse_iterations': 2,
        }
        test_config.update(overrides)
        config = {
            'advertised_route_status': test_config,
        }
        global_cfg = SimpleNamespace(run_ipv4=True, run_ipv6=False)
        return AdvertisedRouteStatus(config, [], global_cfg)

    def test_expected_row_counts_and_states(self):
        test = self.make_test()

        self.assertEqual(test.expected_counts(), (30, 15))
        self.assertEqual(test.all_state(ADVERTISED), {ADVERTISED: 30})
        self.assertEqual(
            test.sparse_state(ADVERTISED),
            {ADVERTISED: 12, WITHDRAWN_BY_MONITOR: 18},
        )
        self.assertEqual(test.monitor_state(True), {'online': 15})
        self.assertEqual(
            test.monitor_state(True, sparse=True),
            {'online': 6, 'offline': 9},
        )
        self.assertEqual(test.monitor_state(False), {'offline': 15})
        self.assertEqual(test.expected_counts(n_distributed=3), (22, 15))
        self.assertEqual(test.status_rows(n_distributed=3), 18)
        self.assertEqual(
            test.expected_kernel_routes(False, n_distributed=3), (2, 0)
        )

    def test_centralized_row_counts_and_route_state(self):
        test = self.make_test(distributed=False, verify_status=False)

        self.assertEqual(test.expected_counts(), (10, 15))
        self.assertEqual(test.status_rows(), 0)
        self.assertEqual(test.all_state(ADVERTISED), {})
        self.assertEqual(test.expected_kernel_routes(False), (5, 0))
        self.assertEqual(
            test.expected_kernel_routes(True, sparse=True), (5, 0)
        )

        cluster = mock.sentinel.cluster
        advertiser = mock.sentinel.advertiser
        test.backends[cluster] = [
            SimpleNamespace(metadata=advertiser),
            SimpleNamespace(metadata=mock.sentinel.other_advertiser),
        ]
        self.assertEqual(test.kernel_route_priorities(cluster, advertiser), 2)

    def test_feature_disabled_has_no_routes_or_status(self):
        test = self.make_test(
            distributed=False, advertise=False, verify_status=False
        )

        self.assertEqual(test.expected_counts(), (0, 15))
        self.assertEqual(test.status_rows(), 0)
        self.assertEqual(test.status_rows(n_distributed=3), 0)
        self.assertEqual(test.all_state(ADVERTISED), {})
        self.assertEqual(test.expected_kernel_routes(False), (0, 0))
        self.assertEqual(test.expected_kernel_routes(True), (0, 0))

    def test_feature_disabled_has_no_lb_options(self):
        self.assertEqual(
            AdvertisedRouteStatus.lb_options(False, advertise=False), {}
        )

    def test_subset_advertisement_keeps_all_service_monitors(self):
        test = self.make_test(n_advertised_lbs=2)

        self.assertEqual(test.expected_counts(), (12, 15))
        self.assertEqual(test.status_rows(), 12)
        self.assertEqual(test.monitor_state(False), {'offline': 15})
        self.assertEqual(test.expected_counts(n_distributed=1), (8, 15))
        self.assertEqual(
            test.initial_lb_options(False, advertise=False),
            {'dynamic-routing-advertise': 'false'},
        )

    def test_sparse_subset_must_fit_advertised_subset(self):
        with self.assertRaises(ovn_exceptions.OvnInvalidConfigException):
            self.make_test(n_advertised_lbs=1)

    def test_distributed_feature_disabled_is_rejected(self):
        with self.assertRaises(ovn_exceptions.OvnInvalidConfigException):
            self.make_test(distributed=True, advertise=False)

    def test_feature_disabled_does_not_configure_dynamic_routing(self):
        test = self.make_test(
            distributed=False, advertise=False, verify_status=False
        )
        cluster = mock.MagicMock()
        cluster.worker_nodes = [mock.sentinel.worker_0, mock.sentinel.worker_1]

        test.configure_advertisers(cluster)

        self.assertEqual(test.advertisers[cluster], cluster.worker_nodes)
        cluster.nbctl.lr_set_options.assert_not_called()
        cluster.nbctl.lr_port_set_options.assert_not_called()
        self.assertEqual(test.initial_lb_options(False, advertise=False), {})

    def test_status_identity_check_detects_row_replacement(self):
        test = self.make_test()
        cluster = mock.MagicMock()
        advertisers = [
            SimpleNamespace(container='worker-0'),
            SimpleNamespace(container='worker-1'),
        ]
        test.advertisers[cluster] = advertisers
        original = frozenset({mock.sentinel.original})
        cluster.sbctl.advertised_route_status_ids.return_value = frozenset(
            {mock.sentinel.replacement}
        )

        with self.assertRaises(ovn_exceptions.OvnTestException):
            test.check_status_ids(cluster, original)

    def test_run_uses_only_regression_phases(self):
        test = self.make_test()
        phases = [
            'run_setup',
            'run_distributed_transition',
            'run_sparse_distributed_flaps',
            'run_monitor_status_transition',
            'run_sparse_monitor_flaps',
            'run_forced_recompute',
            'run_sb_reconnect',
            'run_cleanup',
        ]
        for phase in phases:
            setattr(test, phase, mock.Mock())

        clusters = [mock.sentinel.cluster]
        test.run(clusters, SimpleNamespace(cleanup=True))

        test.run_setup.assert_called_once_with(clusters)
        test.run_distributed_transition.assert_called_once_with(clusters)
        test.run_sparse_distributed_flaps.assert_called_once_with(clusters)
        self.assertEqual(
            test.run_monitor_status_transition.call_args_list,
            [
                mock.call(clusters, online=True),
                mock.call(clusters, online=False),
            ],
        )
        test.run_sparse_monitor_flaps.assert_called_once_with(clusters)
        test.run_forced_recompute.assert_called_once_with(clusters)
        test.run_sb_reconnect.assert_called_once_with(clusters)
        test.run_cleanup.assert_called_once_with(clusters)

    def test_centralized_run_skips_distributed_transition(self):
        test = self.make_test(distributed=False, verify_status=False)
        phases = [
            'run_setup',
            'run_distributed_transition',
            'run_sparse_distributed_flaps',
            'run_monitor_status_transition',
            'run_sparse_monitor_flaps',
            'run_forced_recompute',
            'run_sb_reconnect',
            'run_cleanup',
        ]
        for phase in phases:
            setattr(test, phase, mock.Mock())

        clusters = [mock.sentinel.cluster]
        test.run(clusters, SimpleNamespace(cleanup=False))

        test.run_distributed_transition.assert_not_called()
        test.run_sparse_distributed_flaps.assert_not_called()
        test.run_sb_reconnect.assert_called_once_with(clusters)
        test.run_cleanup.assert_not_called()

    @mock.patch(
        'cms.ovn_kubernetes.tests.advertised_route_status.ovn_stats.measure',
        side_effect=lambda _: contextlib.nullcontext(),
    )
    @mock.patch('cms.ovn_kubernetes.tests.advertised_route_status.Context')
    def test_sb_reconnect_waits_for_controller_and_route_state(
        self, context, _measure
    ):
        test = self.make_test()
        cluster = mock.MagicMock()
        cluster.central_nodes = [mock.Mock(), mock.Mock()]
        advertisers = [
            SimpleNamespace(container='worker-0'),
            SimpleNamespace(container='worker-1'),
        ]
        test.advertisers[cluster] = advertisers
        status_ids = frozenset({mock.sentinel.status_id})
        cluster.sbctl.advertised_route_status_ids.return_value = status_ids
        context.return_value.__enter__.return_value.__iter__.return_value = [0]
        before = {mock.sentinel.advertiser: 10}
        test.engine_runs = mock.Mock(return_value=before)
        test.wait_for_engine_runs = mock.Mock()
        test.wait_for_state = mock.Mock()

        test.run_sb_reconnect([cluster])

        command = (
            'ovs-appctl -t /run/ovn/ovnsb_db.ctl ' 'ovsdb-server/reconnect'
        )
        for central in cluster.central_nodes:
            central.run_output.assert_called_once_with(
                command, raise_on_error=True
            )
        test.wait_for_engine_runs.assert_called_once_with(before)
        self.assertEqual(
            cluster.sbctl.advertised_route_status_ids.call_args_list,
            [
                mock.call(
                    ['worker-0', 'worker-1'],
                    netaddr.IPNetwork('198.18.0.0/15'),
                ),
                mock.call(
                    ['worker-0', 'worker-1'],
                    netaddr.IPNetwork('198.18.0.0/15'),
                ),
            ],
        )
        test.wait_for_state.assert_called_once_with(
            cluster,
            test.all_state(WITHDRAWN_BY_MONITOR),
            test.expected_kernel_routes(False),
            test.monitor_state(False),
        )

    def test_set_load_balancers_distributed_uses_requested_subset(self):
        test = self.make_test()
        cluster = mock.Mock()
        lb_rows = [mock.sentinel.lb_0, mock.sentinel.lb_1]
        test.load_balancers[cluster] = [
            SimpleNamespace(lbs=[lb_row]) for lb_row in lb_rows
        ]

        test.set_load_balancers_distributed(cluster, False, n_lbs=1)

        cluster.nbctl.lb_set_options_batch.assert_called_once_with(
            [mock.sentinel.lb_0],
            {
                'distributed': 'false',
                'dynamic-routing-advertise': 'true',
            },
            test.config.batch_size,
        )

    def test_set_load_balancers_distributed_defaults_to_advertised_subset(
        self,
    ):
        test = self.make_test(n_advertised_lbs=2)
        cluster = mock.Mock()
        lb_rows = [
            mock.sentinel.lb_0,
            mock.sentinel.lb_1,
            mock.sentinel.lb_2,
        ]
        test.load_balancers[cluster] = [
            SimpleNamespace(lbs=[lb_row]) for lb_row in lb_rows
        ]

        test.set_load_balancers_distributed(cluster, True)

        args = cluster.nbctl.lb_set_options_batch.call_args.args
        self.assertEqual(args[0], lb_rows[:2])

    def test_listener_is_detached_from_persistent_shell(self):
        test = self.make_test()
        cluster = mock.sentinel.cluster
        node = mock.Mock()
        test.backends[cluster] = [SimpleNamespace(name='lp-0', metadata=node)]

        test.start_backend_listeners(cluster, sparse=True)

        start_command = node.run_output.call_args_list[0].args[0]
        self.assertTrue(start_command.startswith('sh -c '))
        self.assertNotIn('base64', start_command)
        self.assertIn('pkill -0 -F', node.run_output.call_args_list[1].args[0])


class OvnNbctlBatchTest(unittest.TestCase):
    def test_lb_set_options_batch_replaces_options_in_bounded_transactions(
        self,
    ):
        nbctl = OvnNbctl.__new__(OvnNbctl)
        nbctl.idl = mock.MagicMock()
        transaction = nbctl.idl.transaction.return_value.__enter__.return_value
        commands = [mock.sentinel.command_0, mock.sentinel.command_1]
        nbctl.idl.db_set.side_effect = commands
        lbs = [
            LoadBalancer('lb-0', mock.sentinel.uuid_0),
            LoadBalancer('lb-1', mock.sentinel.uuid_1),
        ]

        nbctl.lb_set_options_batch(
            lbs,
            {'distributed': False, 'dynamic-routing-advertise': 'true'},
            batch_size=1,
        )

        self.assertEqual(nbctl.idl.transaction.call_count, 2)
        self.assertEqual(
            nbctl.idl.db_set.call_args_list,
            [
                mock.call(
                    'Load_Balancer',
                    mock.sentinel.uuid_0,
                    (
                        'options',
                        {
                            'distributed': 'False',
                            'dynamic-routing-advertise': 'true',
                        },
                    ),
                ),
                mock.call(
                    'Load_Balancer',
                    mock.sentinel.uuid_1,
                    (
                        'options',
                        {
                            'distributed': 'False',
                            'dynamic-routing-advertise': 'true',
                        },
                    ),
                ),
            ],
        )
        self.assertEqual(
            transaction.add.call_args_list,
            [
                mock.call(mock.sentinel.command_0),
                mock.call(mock.sentinel.command_1),
            ],
        )


class AdvertisedRouteStatusSnapshotTest(unittest.TestCase):
    @staticmethod
    def table(*rows):
        return SimpleNamespace(rows={row.uuid: row for row in rows})

    def test_summary_filters_rows_and_preserves_withdrawal_reason(self):
        route_uuid = uuid.uuid4()
        other_route_uuid = uuid.uuid4()
        route = SimpleNamespace(
            uuid=route_uuid,
            ip_prefix='198.18.0.1/32',
            external_ids={'source': 'lb'},
        )
        other_route = SimpleNamespace(
            uuid=other_route_uuid,
            ip_prefix='203.0.113.1/32',
            external_ids={'source': 'lb'},
        )
        status = SimpleNamespace(
            uuid=uuid.uuid4(),
            chassis_name='worker-0',
            advertised_route_uuid=route_uuid,
            desired_status='withdrawn',
            operational_status='withdrawn',
            withdrawal_reasons={'service-monitor': 'no-online-backend'},
            error=[],
        )
        other_status = SimpleNamespace(
            uuid=uuid.uuid4(),
            chassis_name='worker-1',
            advertised_route_uuid=other_route_uuid,
            desired_status='advertised',
            operational_status='installed',
            withdrawal_reasons={},
            error=[],
        )
        offline_monitor = SimpleNamespace(
            uuid=uuid.uuid4(), type=['load-balancer'], status='offline'
        )
        pending_monitor = SimpleNamespace(
            uuid=uuid.uuid4(), type=['load-balancer'], status=[]
        )

        sbctl = OvnSbctl.__new__(OvnSbctl)
        sbctl.idl = SimpleNamespace(
            tables={
                'Advertised_Route': self.table(route, other_route),
                'Advertised_Route_Status': self.table(status, other_status),
                'Service_Monitor': self.table(
                    offline_monitor, pending_monitor
                ),
            },
            ovsdb_connection=SimpleNamespace(lock=threading.Lock()),
        )

        count, states, errors = sbctl.advertised_route_status_summary(
            ['worker-0'], netaddr.IPNetwork('198.18.0.0/15')
        )

        self.assertEqual(count, 1)
        self.assertEqual(states, {WITHDRAWN_BY_MONITOR: 1})
        self.assertEqual(errors, 0)
        self.assertEqual(sbctl.service_monitor_count(), 2)
        self.assertEqual(
            sbctl.service_monitor_summary(),
            (2, {'offline': 1, None: 1}),
        )
        self.assertEqual(
            sbctl.advertised_route_status_ids(
                ['worker-0'], netaddr.IPNetwork('198.18.0.0/15')
            ),
            frozenset({(status.uuid, route_uuid)}),
        )

    def test_route_snapshot_accepts_legacy_rows_in_workload_subnet(self):
        legacy_uuid = uuid.uuid4()
        unrelated_uuid = uuid.uuid4()
        legacy = SimpleNamespace(
            uuid=legacy_uuid,
            ip_prefix='198.18.0.1/32',
            external_ids={},
        )
        unrelated = SimpleNamespace(
            uuid=unrelated_uuid,
            ip_prefix='198.18.0.2/32',
            external_ids={'source': 'nat'},
        )
        sbctl = OvnSbctl.__new__(OvnSbctl)
        sbctl.idl = SimpleNamespace(
            tables={'Advertised_Route': self.table(legacy, unrelated)},
            ovsdb_connection=SimpleNamespace(lock=threading.Lock()),
        )

        self.assertEqual(
            sbctl.advertised_lb_routes(netaddr.IPNetwork('198.18.0.0/15')),
            [(legacy_uuid, '198.18.0.1/32')],
        )
        self.assertEqual(sbctl.advertised_lb_routes(), [])

    def test_wait_can_ignore_status_table(self):
        sbctl = OvnSbctl.__new__(OvnSbctl)
        sbctl.advertised_lb_route_count = mock.Mock(return_value=2)
        sbctl.service_monitor_summary = mock.Mock(
            return_value=(1, {'offline': 1})
        )
        sbctl.advertised_route_status_summary = mock.Mock(
            side_effect=AssertionError('status table should not be read')
        )

        sbctl.wait_for_advertised_route_state(
            ['worker-0'],
            expected_routes=2,
            expected_statuses=None,
            expected_monitors=1,
            expected_states=None,
            expected_monitor_states={'offline': 1},
            timeout_s=1,
            route_subnet=netaddr.IPNetwork('198.18.0.0/15'),
        )

        sbctl.advertised_route_status_summary.assert_not_called()


if __name__ == '__main__':
    unittest.main()
