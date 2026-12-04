"""Select what the security workflow scans.

    security_targets.py charts [--changed-since REF]
        Chart directories to scan, one per line: every chart, or only those
        a diff against REF touches.
    security_targets.py images CHART...
        The unique images those charts deploy, one per line.
    security_targets.py render OUT CHART...
        `helm template` each chart into OUT/<category>__<chart>.yaml, the
        input the misconfiguration scan reads.

Charts render with the same arguments the regression tests use, so a chart
that needs a credential to render (see chart_artifacts.credential_args) is
scanned as it ships instead of being skipped.
"""

import argparse
import os
import subprocess
import sys
from pathlib import Path

TESTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TESTS))

from chart_artifacts import ROOT, credential_args  # noqa: E402
from test_registry_consistency import images_of  # noqa: E402

import yaml  # noqa: E402

SCANNER_PATHS = (
    ".github/workflows/security.yml",
    ".github/security/",
    "tests/ci/security_",
)


def all_charts():
    for path in sorted(ROOT.glob("*/*/Chart.yaml")):
        if yaml.safe_load(path.read_text()).get("type") == "library":
            continue
        yield path.parent


def changed_charts(ref):
    out = subprocess.run(
        ["git", "diff", "--name-only", f"{ref}...HEAD"],
        cwd=ROOT, capture_output=True, text=True, check=True,
    ).stdout
    # A change to the scan itself (the workflow, its baseline and ignore
    # list, these scripts) is checked against every chart, so a baseline
    # edit cannot pass on a partial scan.
    if any(line.startswith(SCANNER_PATHS) for line in out.splitlines()):
        return list(all_charts())
    touched = {Path(*Path(line).parts[:2]) for line in out.splitlines()
               if len(Path(line).parts) > 2}
    # A library chart renders inside every chart that depends on it, so a
    # change to one can change any of them: scan everything.
    for directory in touched:
        chart_yaml = ROOT / directory / "Chart.yaml"
        if chart_yaml.is_file() and yaml.safe_load(chart_yaml.read_text()).get("type") == "library":
            return list(all_charts())
    return [chart for chart in all_charts() if chart.relative_to(ROOT) in touched]


def render(chart):
    result = subprocess.run(
        [os.environ.get("HELM", "helm"), "template", chart.name, str(chart),
         *credential_args(chart)],
        capture_output=True, text=True,
    )
    if result.returncode:
        raise SystemExit(f"{chart.relative_to(ROOT)} does not render:\n{result.stderr}")
    return result.stdout


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_charts = sub.add_parser("charts")
    p_charts.add_argument("--changed-since")
    p_images = sub.add_parser("images")
    p_images.add_argument("charts", nargs="*")
    p_render = sub.add_parser("render")
    p_render.add_argument("out")
    p_render.add_argument("charts", nargs="*")
    args = parser.parse_args()

    if args.cmd == "charts":
        charts = changed_charts(args.changed_since) if args.changed_since else all_charts()
        for chart in charts:
            print(chart.relative_to(ROOT))
    elif args.cmd == "images":
        images = set()
        for chart in args.charts:
            images |= images_of(ROOT / chart)
        for image in sorted(images):
            print(image)
    else:
        out = Path(args.out)
        out.mkdir(parents=True, exist_ok=True)
        for chart in args.charts:
            name = "__".join(Path(chart).parts)
            (out / f"{name}.yaml").write_text(render(ROOT / chart))


if __name__ == "__main__":
    main()
