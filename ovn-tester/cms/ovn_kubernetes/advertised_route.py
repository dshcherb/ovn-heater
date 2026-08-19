import inspect
import shlex

import netaddr

import ovn_exceptions
import ovn_load_balancer as lb
from cms.ovn_kubernetes import advertised_route_listener
from ovn_ext_cmd import ExtCmd


DEFAULT_VIP_SUBNET = netaddr.IPNetwork('198.18.0.0/15')
DEFAULT_VIP_PORT = 80
DEFAULT_BACKEND_PORT = 10000
MAX_BACKEND_PORT = 65535
HEALTH_CHECK_OPTIONS = {
    'timeout': '1',
    'success_count': '1',
    'failure_count': '1',
}


class AdvertisedRouteWorkload(ExtCmd):
    def __init__(self, config, clusters, global_cfg, workload_config):
        super().__init__(config, clusters)
        self.config = workload_config
        if (
            self.config.n_advertisers < 1
            or self.config.n_lbs < 1
            or self.config.n_advertised_lbs < 1
            or self.config.n_advertised_lbs > self.config.n_lbs
            or self.config.n_backends < 1
            or self.config.batch_size < 1
            or self.config.n_sparse_lbs < 1
            or self.config.n_sparse_lbs > self.config.n_lbs
            or self.config.n_sparse_lbs > self.config.n_advertised_lbs
            or self.config.n_sparse_iterations < 1
            or self.config.health_check_interval_s < 1
            or DEFAULT_BACKEND_PORT + self.config.n_lbs > MAX_BACKEND_PORT
            or (2 * self.config.n_lbs + 2) >= DEFAULT_VIP_SUBNET.size
            or (self.config.distributed and not self.config.advertise)
            or global_cfg.run_ipv6
            or not global_cfg.run_ipv4
        ):
            raise ovn_exceptions.OvnInvalidConfigException()

        self.load_balancers = {}
        self.health_checks = {}
        self.backends = {}
        self.advertisers = {}

    def health_check_options(self):
        return {
            **HEALTH_CHECK_OPTIONS,
            'interval': str(self.config.health_check_interval_s),
        }

    def configure_advertisers(self, cluster):
        if self.config.n_advertisers > len(cluster.worker_nodes):
            raise ovn_exceptions.OvnInvalidConfigException()

        advertisers = cluster.worker_nodes[: self.config.n_advertisers]
        self.advertisers[cluster] = advertisers
        if not self.config.advertise:
            return

        for advertiser in advertisers:
            cluster.nbctl.lr_set_options(
                advertiser.gw_router,
                {
                    'dynamic-routing': 'true',
                    'dynamic-routing-vrf-id': 1000 + advertiser.id,
                },
            )
            cluster.nbctl.lr_port_set_options(
                advertiser.gw_rp,
                {
                    'dynamic-routing-redistribute': 'lb',
                    'dynamic-routing-maintain-vrf': 'true',
                },
            )

    @staticmethod
    def lb_options(distributed, advertise=True):
        if not advertise:
            return {}
        return {
            'distributed': str(distributed).lower(),
            'dynamic-routing-advertise': 'true',
        }

    def initial_lb_options(self, distributed, advertise):
        if self.config.advertise and not advertise:
            return {'dynamic-routing-advertise': 'false'}
        return self.lb_options(distributed, advertise)

    def create_load_balancers(self, cluster, distributed=False):
        backends = cluster.provision_ports(
            self.config.n_backends, passive=False
        )
        self.backends[cluster] = backends
        self.load_balancers[cluster] = []
        self.health_checks[cluster] = []
        vips = DEFAULT_VIP_SUBNET.iter_hosts()

        for i in range(self.config.n_lbs):
            vip = str(next(vips))
            backend_port = DEFAULT_BACKEND_PORT + i
            ovn_lb = lb.OvnLoadBalancer(
                f'advertised-route-status-{i}',
                cluster.nbctl,
                protocols=['tcp'],
            )
            lb_row = ovn_lb.lbs[0]
            advertise = (
                self.config.advertise and i < self.config.n_advertised_lbs
            )
            options = self.initial_lb_options(distributed, advertise)
            if options:
                cluster.nbctl.lb_set_options(lb_row, options)
            ovn_lb.add_vip(
                vip,
                DEFAULT_VIP_PORT,
                backends,
                backend_port,
                4,
            )
            for backend in backends:
                cluster.nbctl.lb_add_ip_port_mapping(
                    lb_row,
                    backend.ip,
                    backend.name,
                    backend.metadata.rp.ip.ip4,
                )
            ovn_lb.add_to_routers([cluster.router.name])
            self.load_balancers[cluster].append(ovn_lb)
            self.health_checks[cluster].append(
                (lb_row, f'{vip}:{DEFAULT_VIP_PORT}')
            )

        cluster.nbctl.lb_add_health_checks(
            self.health_checks[cluster],
            self.health_check_options(),
            self.config.batch_size,
        )

    def set_load_balancers_distributed(self, cluster, distributed, n_lbs=None):
        n_lbs = self.config.n_advertised_lbs if n_lbs is None else n_lbs
        lb_rows = [
            ovn_lb.lbs[0] for ovn_lb in self.load_balancers[cluster][:n_lbs]
        ]
        cluster.nbctl.lb_set_options_batch(
            lb_rows,
            self.lb_options(distributed, self.config.advertise),
            self.config.batch_size,
        )

    def monitor_rows(self, n_lbs=None):
        n_lbs = self.config.n_lbs if n_lbs is None else n_lbs
        return n_lbs * self.config.n_backends

    @staticmethod
    def listener_pid_file(backend):
        return f'/tmp/advertised-route-status-{backend.name}.pid'

    def listener_ports(self, sparse):
        n_lbs = self.config.n_sparse_lbs if sparse else self.config.n_lbs
        return range(DEFAULT_BACKEND_PORT, DEFAULT_BACKEND_PORT + n_lbs)

    def start_backend_listeners(self, cluster, sparse):
        source = shlex.quote(inspect.getsource(advertised_route_listener))
        ports = ' '.join(str(port) for port in self.listener_ports(sparse))
        for backend in self.backends[cluster]:
            pid_file = self.listener_pid_file(backend)
            log_file = f'{pid_file}.log'
            listener_command = (
                f'ip netns exec {backend.name} python3 -c {source} '
                f'{ports} >{log_file} 2>&1 & echo $! >{pid_file}'
            )
            backend.metadata.run_output(
                f'sh -c {shlex.quote(listener_command)}',
                raise_on_error=True,
            )
            backend.metadata.run_output(
                f'sleep 0.1; pkill -0 -F {pid_file} || '
                f'{{ cat {log_file}; false; }}',
                raise_on_error=True,
            )

    def stop_backend_listeners(self, cluster):
        for backend in self.backends[cluster]:
            pid_file = self.listener_pid_file(backend)
            backend.metadata.run_output(
                f'pkill -F {pid_file} 2>/dev/null || true',
                raise_on_error=True,
            )

    def destroy_topology(self, cluster):
        for ovn_lb in self.load_balancers[cluster]:
            ovn_lb.destroy()
        cluster.unprovision_ports(self.backends[cluster])
