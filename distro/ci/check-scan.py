#!/usr/bin/env python3
"""Reject incomplete bootc inventories and findings lost by path normalization."""
import json
from pathlib import Path
import sys


def go_findings(report):
    findings = {}
    for result in report.get("Results", []):
        if result.get("Type") == "gobinary":
            findings.setdefault(result["Target"], set()).update(
                (v["PkgName"], v["InstalledVersion"], v["VulnerabilityID"])
                for v in result.get("Vulnerabilities", []))
    return findings


def validate(sbom, raw, mounted, provenance):
    rpms = [c for c in sbom.get("components", [])
            if c.get("purl", "").startswith("pkg:rpm/")]
    if not rpms or not provenance.get("rpms"):
        raise ValueError("The Fedora image scan has no RPM inventory; refusing incomplete coverage")
    aliases = {item["target"]: {p["path"].lstrip("/") for p in item["active_paths"]}
               for item in provenance.get("go_binaries", [])}
    mounted_findings = go_findings(mounted)
    missing = []
    for target, findings in go_findings(raw).items():
        observed = set()
        for path in {target} | aliases.get(target, set()):
            observed.update(mounted_findings.get(path, set()))
        missing.extend((target, *finding) for finding in findings - observed)
    if missing:
        raise ValueError("Mounted-root scan lost Go findings from the raw image: " + repr(sorted(missing)))
    return len(rpms)


def main():
    directory = Path(sys.argv[1])
    names = ("sbom.cdx.json", "image-raw-vulnerabilities.json", "vulnerabilities.json",
             "package-provenance.json")
    documents = [json.loads((directory / name).read_text()) for name in names]
    count = validate(*documents)
    print(f"PASS: {count} RPM components inventoried; raw Go findings retained")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, IndexError) as exc:
        raise SystemExit(str(exc)) from exc
