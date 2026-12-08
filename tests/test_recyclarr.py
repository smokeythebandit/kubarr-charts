"""Recyclarr 9 runs as a long-lived server, not a one-shot CLI.

Container arguments no longer run CLI commands, so 8.x's CronJob would only
start a server and never sync. The chart therefore runs one server replica that
syncs on the schedule in settings.yml, refuses to start without an API key of
32+ characters, and keeps its writable state outside the read-only /config.
"""

import base64
import os
import subprocess
import unittest

import yaml

from chart_artifacts import ROOT, chart_input


CHART = "media-manager/recyclarr"
RADARR = "recyclarr.instances.radarr.apiKeySecret.name=radarr-api-key"


def render(*sets, check=True):
    command = [os.environ.get("HELM", "helm"), "template", "recyclarr",
               str(chart_input(ROOT / CHART))]
    for value in sets:
        command += ["--set", value]
    result = subprocess.run(command, capture_output=True, text=True)
    if not check:
        return result
    if result.returncode:
        raise AssertionError(result.stderr)
    return [d for d in yaml.safe_load_all(result.stdout) if d]


def kinds(docs, name):
    return [d for d in docs if d["kind"] == name]


def container(docs):
    deployment, = kinds(docs, "Deployment")
    return deployment, deployment["spec"]["template"]["spec"]["containers"][0]


def settings(docs):
    configmap, = kinds(docs, "ConfigMap")
    return yaml.safe_load(configmap["data"]["settings.yml"])["server"]


class RecyclarrServerTests(unittest.TestCase):
    def test_one_server_replica_replaces_the_cronjob(self):
        docs = render()
        self.assertEqual(kinds(docs, "CronJob"), [])
        deployment, main = container(docs)
        self.assertEqual(deployment["spec"]["replicas"], 1)
        self.assertEqual(deployment["spec"]["strategy"]["type"], "Recreate")
        # The image rejects 8.x-style CLI arguments.
        self.assertNotIn("args", main)
        self.assertNotIn("command", main)

    def test_probes_use_the_management_port_with_a_long_startup_budget(self):
        _, main = container(render())
        ports = {p["name"]: p["containerPort"] for p in main["ports"]}
        self.assertEqual(ports, {"http": 7982, "management": 7983})
        startup = main["startupProbe"]
        self.assertEqual(startup["httpGet"], {"path": "/livez", "port": "management"})
        # No port opens before the first guide download finishes.
        self.assertGreaterEqual(startup["periodSeconds"] * startup["failureThreshold"], 600)
        self.assertEqual(main["readinessProbe"]["httpGet"]["path"], "/readyz")
        self.assertEqual(main["livenessProbe"]["httpGet"]["path"], "/livez")

    def test_api_key_is_generated_long_enough_and_read_from_a_file(self):
        docs = render()
        secret, = kinds(docs, "Secret")
        self.assertGreaterEqual(len(base64.b64decode(secret["data"]["api-key"])), 32)
        deployment, main = container(docs)
        env = {e["name"]: e.get("value") for e in main["env"]}
        self.assertEqual(env["RECYCLARR_API_KEY"], "")
        self.assertEqual(env["RECYCLARR_API_KEY_FILE"], "/secrets/api-key")
        volumes = {v["name"]: v for v in deployment["spec"]["template"]["spec"]["volumes"]}
        self.assertEqual(volumes["api-key"]["secret"]["secretName"],
                         secret["metadata"]["name"])

    def test_an_existing_api_key_secret_replaces_the_generated_one(self):
        docs = render("recyclarr.apiKey.existingSecret=mine", "recyclarr.apiKey.key=token")
        self.assertEqual(kinds(docs, "Secret"), [])
        deployment, _ = container(docs)
        volume = next(v for v in deployment["spec"]["template"]["spec"]["volumes"]
                      if v["name"] == "api-key")
        self.assertEqual(volume["secret"], {"secretName": "mine",
                                            "items": [{"key": "token", "path": "api-key"}]})

    def test_config_is_read_only_and_writable_dirs_live_outside_it(self):
        deployment, main = container(render())
        mounts = {m["mountPath"]: m for m in main["volumeMounts"]}
        self.assertTrue(mounts["/config"].get("readOnly"))
        for path in ("/state", "/data", "/tmp"):
            self.assertFalse(mounts[path].get("readOnly"), path)
        env = {e["name"]: e.get("value") for e in main["env"]}
        self.assertEqual(env["RECYCLARR_STATE_DIR"], "/state")
        self.assertEqual(env["RECYCLARR_DATA_DIR"], "/data")
        volumes = {v["name"]: v for v in deployment["spec"]["template"]["spec"]["volumes"]}
        items = {i["key"]: i["path"] for i in
                 volumes[mounts["/config"]["name"]]["configMap"]["items"]}
        self.assertEqual(items, {"settings.yml": "settings.yml",
                                 "recyclarr.yml": "configs/recyclarr.yml"})
        # Ephemeral state by default; the claim is opt-in.
        self.assertIn("emptyDir", volumes[mounts["/state"]["name"]])
        self.assertEqual(kinds(render(), "PersistentVolumeClaim"), [])

    def test_the_private_claim_becomes_the_state_directory(self):
        docs = render("storage.config.create=true", "storage.config.existingClaim=",
                      "storage.config.size=1Gi")
        claim, = kinds(docs, "PersistentVolumeClaim")
        deployment, main = container(docs)
        mount = next(m for m in main["volumeMounts"] if m["name"] == "config")
        self.assertEqual(mount["mountPath"], "/state")
        volume = next(v for v in deployment["spec"]["template"]["spec"]["volumes"]
                      if v["name"] == "config")
        self.assertEqual(volume["persistentVolumeClaim"]["claimName"],
                         claim["metadata"]["name"])

    def test_the_schedule_runs_only_once_an_instance_can_sync(self):
        self.assertEqual(settings(render())["schedule"],
                         {"enabled": False, "cron": "0 4 * * *"})
        server = settings(render(RADARR, "recyclarr.schedule.cron=15 3 * * 1",
                                 "recyclarr.syncTimeout=12"))
        self.assertEqual(server["schedule"], {"enabled": True, "cron": "15 3 * * 1"})
        self.assertEqual(server["sync_timeout"], 12)
        self.assertFalse(settings(render(RADARR, "recyclarr.schedule.enabled=false"))
                         ["schedule"]["enabled"])

    def test_8x_cronjob_values_still_steer_the_schedule(self):
        server = settings(render(RADARR, "recyclarr.cronJob.schedule=30 2 * * *",
                                 "recyclarr.cronJob.suspend=false"))
        self.assertEqual(server["schedule"], {"enabled": True, "cron": "30 2 * * *"})
        server = settings(render(RADARR, "recyclarr.cronJob.suspend=true"))
        self.assertFalse(server["schedule"]["enabled"])

    def test_settings_changes_restart_the_server(self):
        def checksum(*sets):
            deployment, _ = container(render(*sets))
            return deployment["spec"]["template"]["metadata"]["annotations"]["checksum/config"]
        self.assertNotEqual(checksum(), checksum("recyclarr.schedule.cron=0 5 * * *"))

    def test_instance_keys_still_arrive_from_secrets(self):
        docs = render(RADARR)
        _, main = container(docs)
        radarr = next(e for e in main["env"] if e["name"] == "RADARR_API_KEY")
        self.assertEqual(radarr["valueFrom"]["secretKeyRef"],
                         {"name": "radarr-api-key", "key": "api-key"})
        self.assertFalse(any(e["name"] == "SONARR_API_KEY" for e in main["env"]))
        configmap, = kinds(docs, "ConfigMap")
        config = configmap["data"]["recyclarr.yml"]
        self.assertIn("\nradarr:\n  movies:\n", config)
        self.assertIn("api_key: !env_var RADARR_API_KEY", config)
        self.assertIn("# sonarr:", config)

    def test_invalid_values_fail_at_render_time(self):
        for setting, message in (
                ("recyclarr.schedule.cron=nightly", "cron expression"),
                ("recyclarr.syncTimeout=0", "syncTimeout"),
                ("recyclarr.env.RECYCLARR_API_KEY=x", "set by the chart"),
        ):
            with self.subTest(setting=setting):
                result = render(setting, check=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr)

    def test_pod_meets_the_restricted_profile(self):
        deployment, main = container(render())
        pod = deployment["spec"]["template"]["spec"]
        self.assertFalse(pod["automountServiceAccountToken"])
        self.assertTrue(pod["securityContext"]["runAsNonRoot"])
        self.assertEqual(pod["securityContext"]["runAsUser"], 1000)
        security = main["securityContext"]
        self.assertTrue(security["readOnlyRootFilesystem"])
        self.assertFalse(security["allowPrivilegeEscalation"])
        self.assertEqual(security["capabilities"]["drop"], ["ALL"])

    def test_network_policy_still_denies_ingress(self):
        policy, = kinds(render(), "NetworkPolicy")
        self.assertEqual(policy["spec"]["ingress"], [])
        self.assertIn("Ingress", policy["spec"]["policyTypes"])


if __name__ == "__main__":
    unittest.main()
