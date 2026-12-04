"""Decide whether Trivy's findings block a change.

    security_gate.py images REPORT_DIR [--sarif OUT]
        Report only, never fails. Lists CRITICAL vulnerabilities that have a
        fixed version and CRITICAL secrets first, then counts the rest. The
        images are upstream's (tdarr, frigate, the linuxserver ones...) and
        routinely ship old OS packages no chart change can fix: blocking on
        them would stop the very bumps that bring the fixes, and a stalled
        update is the bigger risk.
    security_gate.py misconfig REPORT BASELINE [--update]
        Fail on a privilege, host-access or RBAC-escalation finding in the
        rendered charts (`trivy config --format json`) that BASELINE does not
        list. The charts that need the host today (node-exporter, fluent-bit,
        the flow exporter, managed NFS, the Kubarr control plane's RBAC) are
        in the baseline; anything new -- a chart quietly turning privileged,
        mounting the host or granting itself `escalate` -- has to be added by
        hand in the same change, where a reviewer sees it. --update rewrites
        the baseline from the report.

Both write a Markdown summary to $GITHUB_STEP_SUMMARY when it is set. `images`
also merges the per-image SARIF files into one run for GitHub code scanning.
"""

import argparse
import json
import os
import sys
from pathlib import Path

# Checks a chart must not newly fail. The read-only-root, UID and resource
# checks are left out on purpose: half the charts fail them by design (the
# linuxserver images need a writable root and start as root), so they would
# be noise in a gate. CRITICAL misconfigurations are gated whatever their ID.
GATED_MISCONFIG = {
    "KSV-0005",  # SYS_ADMIN capability
    "KSV-0008",  # hostIPC
    "KSV-0009",  # hostNetwork
    "KSV-0010",  # hostPID
    "KSV-0017",  # privileged
    "KSV-0022",  # capabilities added
    "KSV-0023",  # hostPath volume
    "KSV-0024",  # hostPort
    "KSV-0121",  # disallowed volume types
    "KSV-0041",  # manage secrets
    "KSV-0044",  # manage all resources
    "KSV-0046",  # manage all resources at cluster scope
    "KSV-0047",  # nodes/proxy
    "KSV-0050",  # RBAC escalate/bind/impersonate
    "KSV-0053",  # pods/exec
    "KSV-0056",  # manage networking
    "KSV-0109",  # secrets in a ConfigMap
    "KSV-0111",  # cluster-admin binding
    "KSV-0113",  # manage namespace secrets
    "KSV-0114",  # manage webhook configurations
}


def summary(lines):
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a") as handle:
            handle.write("\n".join(lines) + "\n")


def merge_sarif(paths, out):
    """One SARIF run per tool: code scanning rejects several runs in one category."""
    merged, rules, results = None, {}, []
    for path in paths:
        for run in json.loads(Path(path).read_text()).get("runs", []):
            if merged is None:
                merged = run
            for rule in run.get("tool", {}).get("driver", {}).get("rules", []):
                rules.setdefault(rule["id"], rule)
            results.extend(run.get("results", []))
    if merged is None:
        return
    merged["tool"]["driver"]["rules"] = list(rules.values())
    # Rule indexes point into each run's own rule list; ids are enough.
    for result in results:
        result.pop("ruleIndex", None)
    merged["results"] = results
    Path(out).write_text(json.dumps({
        "version": "2.1.0",
        "$schema": "https://json.schemastore.org/sarif-2.1.0.json",
        "runs": [merged],
    }))


def image_findings(report):
    """(blocking, other) findings from one `trivy image` JSON report."""
    image = report.get("ArtifactName", "?")
    blocking, other = [], []
    for result in report.get("Results") or []:
        for vuln in result.get("Vulnerabilities") or []:
            item = (image, vuln["VulnerabilityID"], vuln["Severity"],
                    f'{vuln["PkgName"]} {vuln.get("InstalledVersion", "")}'
                    f' -> {vuln.get("FixedVersion") or "no fix"}')
            if vuln["Severity"] == "CRITICAL" and vuln.get("FixedVersion"):
                blocking.append(item)
            else:
                other.append(item)
        for secret in result.get("Secrets") or []:
            item = (image, secret["RuleID"], secret["Severity"],
                    f'secret in {result.get("Target", "?")}:{secret.get("StartLine", "?")}')
            (blocking if secret["Severity"] == "CRITICAL" else other).append(item)
    return blocking, other


def gate_images(report_dir, sarif=None):
    reports = sorted(Path(report_dir).glob("*.json"))
    if not reports:
        print("::warning::no image reports: nothing was scanned")
        return 0
    blocking, other = [], []
    for path in reports:
        found = image_findings(json.loads(path.read_text()))
        blocking += found[0]
        other += found[1]
    if sarif:
        merge_sarif(sorted(Path(report_dir).glob("*.sarif")), sarif)

    counts = {}
    for _, _, severity, _ in other:
        counts[severity] = counts.get(severity, 0) + 1
    lines = [f"## Image scan: {len(reports)} images", ""]
    if blocking:
        per_image = {}
        for image, finding, _, _ in blocking:
            per_image.setdefault(image, set()).add(finding)
        lines += ["**Notable** (CRITICAL with a fix upstream, or a CRITICAL secret). "
                  "Not gated: the fix arrives with the image bump.", "",
                  "| Image | Findings |", "|---|---|"]
        lines += [f"| `{i}` | {', '.join(sorted(ids))} |"
                  for i, ids in sorted(per_image.items(), key=lambda x: -len(x[1]))]
    else:
        lines.append("No fixable CRITICAL vulnerabilities or secrets.")
    if counts:
        lines += ["", "Not gated: " + ", ".join(f"{n} {s}" for s, n in sorted(counts.items())),
                  "(see the Security tab)."]
    summary(lines)
    for image, finding, _, detail in blocking:
        print(f"{image}: {finding} {detail}")
    return 0


def misconfig_findings(report):
    """Gated findings as sorted 'chart|check|message' keys.

    The message names the resource and container ("Container 'nfs' of
    Deployment 'kubarr-managed-nfs' should ..."), so a second privileged
    container in a chart that already has one is still a new finding.
    """
    keys = set()
    for result in report.get("Results") or []:
        chart = Path(result.get("Target", "?")).stem.replace("__", "/")
        for item in result.get("Misconfigurations") or []:
            if item.get("Status") != "FAIL":
                continue
            if item["ID"] in GATED_MISCONFIG or item.get("Severity") == "CRITICAL":
                keys.add(f'{chart}|{item["ID"]}|{item["Message"]}')
    return sorted(keys)


def gate_misconfig(report_path, baseline_path, update=False):
    found = misconfig_findings(json.loads(Path(report_path).read_text()))
    baseline_path = Path(baseline_path)
    if update:
        baseline_path.write_text(json.dumps(found, indent=2) + "\n")
        print(f"baseline: {len(found)} findings written to {baseline_path}")
        return 0

    accepted = set(json.loads(baseline_path.read_text())) if baseline_path.exists() else set()
    new = [key for key in found if key not in accepted]
    # A partial scan (a PR's changed charts only) cannot tell a fixed finding
    # from an unscanned chart, so only charts that were scanned count as gone.
    scanned = {Path(r.get("Target", "")).stem.replace("__", "/")
               for r in json.loads(Path(report_path).read_text()).get("Results") or []}
    gone = [key for key in sorted(accepted) if key.split("|")[0] in scanned and key not in found]

    lines = [f"## Manifest scan: {len(scanned)} charts", ""]
    if new:
        lines += ["**New privilege, host-access or RBAC finding:**", "",
                  "| Chart | Check | Finding |", "|---|---|---|"]
        for key in new:
            chart, check, message = key.split("|", 2)
            lines.append(f"| `{chart}` | {check} | {message} |")
        lines += ["", "If the chart really needs it, add the line to "
                  "`.github/security/misconfig-baseline.json` in this change "
                  "(`python3 tests/ci/security_gate.py misconfig REPORT BASELINE --update` "
                  "regenerates it) so the reviewer sees the grant."]
    else:
        lines.append("No new gated findings.")
    if gone:
        lines += ["", "No longer found (can be dropped from the baseline):", ""]
        lines += [f"- `{key}`" for key in gone]
    summary(lines)
    for key in new:
        chart, check, message = key.split("|", 2)
        print(f"::error::{chart}: {check} {message}")
    return 1 if new else 0


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_images = sub.add_parser("images")
    p_images.add_argument("report_dir")
    p_images.add_argument("--sarif")
    p_mis = sub.add_parser("misconfig")
    p_mis.add_argument("report")
    p_mis.add_argument("baseline")
    p_mis.add_argument("--update", action="store_true")
    args = parser.parse_args()
    if args.cmd == "images":
        return gate_images(args.report_dir, args.sarif)
    return gate_misconfig(args.report, args.baseline, args.update)


if __name__ == "__main__":
    sys.exit(main())
