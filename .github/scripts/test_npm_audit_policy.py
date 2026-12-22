from __future__ import annotations

import unittest

import check_npm_audit_policy as policy


class NpmAuditPolicyTests(unittest.TestCase):
    def test_accepts_no_high_or_critical_advisories(self) -> None:
        self.assertEqual(
            policy.check_policy({"vulnerabilities": {
                "example": {"severity": "moderate", "via": []},
            }}),
            [],
        )

    def test_rejects_high_and_critical_advisories_including_braces(self) -> None:
        report = {"vulnerabilities": {
            "braces": {"severity": "high", "via": [
                {"url": "https://github.com/advisories/GHSA-vfj7-8cjw-p6xm"},
            ]},
            "example": {"severity": "critical", "via": ["braces"]},
        }}
        failures = policy.check_policy(report)
        self.assertEqual(len(failures), 2)
        self.assertTrue(all("unapproved high-severity" in item for item in failures))
        self.assertTrue(all("GHSA-vfj7-8cjw-p6xm" in item for item in failures))

    def test_rejects_missing_audit_metadata(self) -> None:
        self.assertEqual(
            policy.check_policy({}),
            ["npm audit report lacks vulnerability metadata"],
        )

    def test_rejects_cyclic_audit_dependency(self) -> None:
        failures = policy.check_policy({"vulnerabilities": {
            "example": {"severity": "high", "via": ["example"]},
        }})
        self.assertTrue(any("cyclic audit dependency" in item for item in failures))


if __name__ == "__main__":
    unittest.main()
