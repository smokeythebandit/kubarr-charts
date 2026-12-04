"""security_gate decides which Trivy findings block a PR (see the security jobs in ci.yml)."""

import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent


def load(name):
    spec = importlib.util.spec_from_file_location(name, HERE / "ci" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(name, module)
    spec.loader.exec_module(module)
    return module


G = load("security_gate")


def vuln(vid, severity, fixed=""):
    return {"VulnerabilityID": vid, "Severity": severity, "PkgName": "libfoo",
            "InstalledVersion": "1.0", "FixedVersion": fixed}


def image_report(*vulns, secrets=()):
    return {"ArtifactName": "ghcr.io/x/app:1.0",
            "Results": [{"Target": "app", "Vulnerabilities": list(vulns), "Secrets": list(secrets)}]}


def misconfig(check, severity, message, status="FAIL"):
    return {"ID": check, "Severity": severity, "Message": message, "Status": status}


def config_report(**charts):
    return {"Results": [{"Target": f"/tmp/rendered/{name}.yaml", "Misconfigurations": items}
                        for name, items in charts.items()]}


class ImageGateTests(unittest.TestCase):
    def test_only_fixable_criticals_block(self):
        blocking, other = G.image_findings(image_report(
            vuln("CVE-1", "CRITICAL", fixed="1.1"),
            vuln("CVE-2", "CRITICAL"),
            vuln("CVE-3", "HIGH", fixed="1.1"),
        ))
        self.assertEqual([b[1] for b in blocking], ["CVE-1"])
        self.assertEqual(sorted(o[1] for o in other), ["CVE-2", "CVE-3"])

    def test_critical_secret_blocks_lesser_one_does_not(self):
        blocking, other = G.image_findings(image_report(secrets=[
            {"RuleID": "aws-access-key-id", "Severity": "CRITICAL", "StartLine": 3},
            {"RuleID": "jwt-token", "Severity": "MEDIUM", "StartLine": 9},
        ]))
        self.assertEqual([b[1] for b in blocking], ["aws-access-key-id"])
        self.assertEqual([o[1] for o in other], ["jwt-token"])

    def test_report_only_and_merged_sarif(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "a.json").write_text(json.dumps(image_report(vuln("CVE-2", "CRITICAL"))))
            for name in ("a", "b"):
                (tmp / f"{name}.sarif").write_text(json.dumps({"runs": [{
                    "tool": {"driver": {"name": "Trivy", "rules": [{"id": f"R-{name}"}, {"id": "R-shared"}]}},
                    "results": [{"ruleId": f"R-{name}", "ruleIndex": 0}],
                }]}))
            self.assertEqual(G.gate_images(tmp, sarif=tmp / "out.sarif"), 0)
            merged = json.loads((tmp / "out.sarif").read_text())
            self.assertEqual(len(merged["runs"]), 1)
            run = merged["runs"][0]
            self.assertEqual(sorted(r["id"] for r in run["tool"]["driver"]["rules"]), ["R-a", "R-b", "R-shared"])
            self.assertEqual([r["ruleId"] for r in run["results"]], ["R-a", "R-b"])
            self.assertFalse(any("ruleIndex" in r for r in run["results"]))

            # A fixable CRITICAL is reported, never blocking: the bump that
            # fixes it must not be held back.
            (tmp / "b.json").write_text(json.dumps(image_report(vuln("CVE-1", "CRITICAL", fixed="2"))))
            self.assertEqual(G.gate_images(tmp), 0)

    def test_no_reports_warns_but_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(G.gate_images(tmp), 0)


class MisconfigGateTests(unittest.TestCase):
    PRIV = "Container 'nfs' of Deployment 'nfs' should set 'securityContext.privileged' to false"

    def run_gate(self, report, baseline):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "report.json").write_text(json.dumps(report))
            (tmp / "baseline.json").write_text(json.dumps(baseline))
            return G.gate_misconfig(tmp / "report.json", tmp / "baseline.json")

    def test_only_gated_checks_and_criticals_count(self):
        keys = G.misconfig_findings(config_report(system__nfs=[
            misconfig("KSV-0017", "HIGH", self.PRIV),
            misconfig("KSV-0014", "HIGH", "read-only root"),
            misconfig("KSV-9999", "CRITICAL", "something new"),
            misconfig("KSV-0023", "MEDIUM", "hostPath", status="PASS"),
        ]))
        self.assertEqual(keys, [f"system/nfs|KSV-0017|{self.PRIV}",
                                "system/nfs|KSV-9999|something new"])

    def test_baselined_finding_passes_new_one_fails(self):
        report = config_report(system__nfs=[misconfig("KSV-0017", "HIGH", self.PRIV)])
        self.assertEqual(self.run_gate(report, [f"system/nfs|KSV-0017|{self.PRIV}"]), 0)
        self.assertEqual(self.run_gate(report, []), 1)

    def test_second_privileged_container_in_a_baselined_chart_is_new(self):
        other = self.PRIV.replace("'nfs' of", "'sidecar' of")
        report = config_report(system__nfs=[misconfig("KSV-0017", "HIGH", self.PRIV),
                                            misconfig("KSV-0017", "HIGH", other)])
        self.assertEqual(self.run_gate(report, [f"system/nfs|KSV-0017|{self.PRIV}"]), 1)

    def test_update_writes_what_the_gate_then_accepts(self):
        report = config_report(system__nfs=[misconfig("KSV-0017", "HIGH", self.PRIV)])
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "report.json").write_text(json.dumps(report))
            G.gate_misconfig(tmp / "report.json", tmp / "baseline.json", update=True)
            self.assertEqual(G.gate_misconfig(tmp / "report.json", tmp / "baseline.json"), 0)


class BaselineFileTests(unittest.TestCase):
    def test_baseline_is_sorted_unique_and_well_formed(self):
        baseline = json.loads((HERE.parent / ".github/security/misconfig-baseline.json").read_text())
        self.assertEqual(baseline, sorted(set(baseline)))
        for key in baseline:
            chart, check, message = key.split("|", 2)
            self.assertTrue((HERE.parent / chart / "Chart.yaml").is_file(), key)
            self.assertTrue(check.startswith("KSV-") and message, key)


if __name__ == "__main__":
    unittest.main()
