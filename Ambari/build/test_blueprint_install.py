"""Exercise the two provisioning stages without contacting a running cluster."""
import importlib.util
import re
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

spec = importlib.util.spec_from_file_location("install", Path(__file__).resolve().parents[1] / "blueprint/install.py")
install = importlib.util.module_from_spec(spec)
spec.loader.exec_module(install)

HOSTS = {"items": [{"Hosts": {"host_name": f"bigtop-hostname{i}.demo.local"}} for i in range(4)]}
EMPTY = {"items": []}
VERSIONS = {"items": [{"RepositoryVersions": {"id": 7}}]}


class BlueprintTests(unittest.TestCase):
    def test_existing_cluster_or_missing_hosts_stops_before_writes(self):
        for responses in ([{"items": [{}]}], [EMPTY, EMPTY]):
            for action in ("register", "deploy"):
                api = Mock(side_effect=responses)
                with self.assertRaises(ValueError):
                    install.provision(api, action)
                self.assertTrue(all(call.args[0] == "GET" for call in api.call_args_list))

    def test_registration_sets_local_repo_and_four_host_topology(self):
        api = Mock(side_effect=[EMPTY, HOSTS, EMPTY, {}, VERSIONS, {}, {}])
        install.provision(api, "register")
        save_repo, register = [call.args for call in api.call_args_list[-2:]]
        self.assertEqual(save_repo[:2], ("PUT", install.VERSIONS + "/7"))
        os_info, = save_repo[2]["operating_systems"]
        self.assertEqual(os_info["OperatingSystems"]["os_type"], "redhat8")
        self.assertEqual(os_info["repositories"][0]["Repositories"]["base_url"], install.REPO_URL)
        self.assertEqual(register[:2], ("POST", "/blueprints/mov-ambari"))
        groups = {g["name"]: {c["name"] for c in g["components"]} for g in register[2]["host_groups"]}
        template = install.read_json("clustertemplate.json")
        for group in template["host_groups"]:
            components = groups.pop(group["name"])
            worker = group["hosts"][0]["fqdn"] != "bigtop-hostname0.demo.local"
            self.assertEqual(worker, "DATANODE" in components)
            self.assertEqual(worker, "NODEMANAGER" in components)
            self.assertNotIn("ROUTER", components)
            self.assertTrue({"HDFS_CLIENT", "YARN_CLIENT", "MAPREDUCE2_CLIENT",
                             "ZOOKEEPER_CLIENT", "METRICS_MONITOR"} <= components)
        self.assertFalse(groups)
        for entry in register[2]["configurations"]:
            props = next(iter(entry.values()))["properties"]
            self.assertFalse(any(value for key, value in props.items() if "password" in key.lower()))

    def test_worker_budget_fits_compose_and_timeline_plus_mapreduce(self):
        blueprint = install.read_json("blueprint.json")
        configs = {name: value["properties"] for entry in blueprint["configurations"]
                   for name, value in entry.items()}
        yarn = configs["yarn-site"]
        mr = configs["mapred-site"]
        ats = configs["yarn-hbase-env"]
        worker = int(yarn["yarn.nodemanager.resource.memory-mb"])
        compose = (install.HERE.parent / "docker-compose.yml").read_text()
        limits = re.findall(r"^    mem_limit: (\d+)g$", compose, re.MULTILINE)
        self.assertEqual(len(limits), 4)
        reserve = min(map(int, limits)) * 1024 - worker
        self.assertGreaterEqual(reserve, 5 * 1024)
        heap_by_role = {
            "DATANODE": int(configs["hadoop-env"]["dtnode_heapsize"]),
            "NODEMANAGER": int(configs["yarn-env"]["nodemanager_heapsize"]),
            "SECONDARY_NAMENODE": int(configs["hadoop-env"]["namenode_heapsize"]),
            "APP_TIMELINE_SERVER": int(configs["yarn-env"]["apptimelineserver_heapsize"]),
            "HISTORYSERVER": int(configs["mapred-env"]["jobhistory_heapsize"]),
            "ZOOKEEPER_SERVER": int(configs["zookeeper-env"]["zk_server_heapsize"]),
            "METRICS_COLLECTOR": (int(configs["ams-env"]["metrics_collector_heapsize"]) +
                                  int(configs["ams-hbase-env"]["hbase_master_heapsize"]) +
                                  int(configs["ams-hbase-env"]["hbase_regionserver_heapsize"])),
        }
        for group in blueprint["host_groups"]:
            roles = {component["name"] for component in group["components"]}
            if "NODEMANAGER" in roles:
                daemon_heaps = sum(heap_by_role[role] for role in roles & heap_by_role.keys())
                self.assertGreaterEqual(reserve - daemon_heaps, 1536, group["name"])

        quantum = int(yarn["yarn.scheduler.minimum-allocation-mb"])
        maximum = int(yarn["yarn.scheduler.maximum-allocation-mb"])
        self.assertLessEqual(maximum, worker)
        mr_requests = []
        for memory, opts in (("mapreduce.map.memory.mb", "mapreduce.map.java.opts"),
                             ("mapreduce.reduce.memory.mb", "mapreduce.reduce.java.opts"),
                             ("yarn.app.mapreduce.am.resource.mb", "yarn.app.mapreduce.am.command-opts")):
            request = int(mr[memory])
            heap = int(re.search(r"-Xmx(\d+)m", mr[opts])[1])
            self.assertLessEqual(heap, request * 0.8)
            if memory == "mapreduce.map.memory.mb":
                self.assertLessEqual(int(mr["mapreduce.task.io.sort.mb"]), heap // 4)
            mr_requests.append(request)

        service_am = int(yarn["yarn.service.am-resource.memory"])
        ats_requests = [service_am]
        for role, minimum in (("master", 2048), ("regionserver", 2048), ("client", 1024)):
            request = int(ats[f"yarn_hbase_{role}_memory"])
            self.assertGreaterEqual(request, minimum)
            ats_requests.extend([request] * int(ats[f"yarn_hbase_{role}_containers"]))
        for request in mr_requests + ats_requests:
            self.assertTrue(quantum <= request <= maximum and request % quantum == 0)
        workers = sum({"name": "NODEMANAGER"} in group["components"] for group in blueprint["host_groups"])
        capacity = workers * worker
        self.assertLessEqual(sum(ats_requests) + sum(mr_requests), capacity)
        am_share = float(configs["capacity-scheduler"]["yarn.scheduler.capacity.maximum-am-resource-percent"])
        self.assertGreaterEqual(capacity * am_share, service_am + int(mr["yarn.app.mapreduce.am.resource.mb"]))

    def test_deploy_checks_repo_before_submitting(self):
        for url in ("http://old.invalid/", install.REPO_URL):
            api = Mock(side_effect=[EMPTY, HOSTS, {}, VERSIONS, {"Repositories": {"base_url": url}}, {}])
            with patch.object(install.getpass, "getpass", return_value="per-install-test"):
                if url != install.REPO_URL:
                    with self.assertRaises(ValueError):
                        install.provision(api, "deploy")
                    self.assertEqual(api.call_args.args[0], "GET")
                    continue
                install.provision(api, "deploy")
            method, path, payload = api.call_args.args
            self.assertEqual((method, path), ("POST", "/clusters/mov-ambari"))
            self.assertEqual(payload["repository_version_id"], "7")
            self.assertEqual(payload["configurations"], [{"ams-grafana-env": {"metrics_grafana_password": "per-install-test"}}])
            self.assertEqual(payload["provision_action"], "INSTALL_AND_START")
