# Release Evidence Validation (0.34.5)

- Manifest: `docs/development/rc/v0.34.5/release-evidence.json`
- Declared decision: `CONDITIONAL PASS`
- Derived decision: `INCOMPLETE`
- Errors: 0
- Incomplete: 30

## Artifact SHA256

| Name | Actual SHA256 | Expected SHA256 | Size (actual/expected) | Source Commit | Status |
| --- | --- | --- | --- | --- | --- |
| alert-delivery-failure.xml | 7cca57ea3ca19b0ba05c287c53be7550605f0e0661bb067f118d0b07fd92cc5a | 7cca57ea3ca19b0ba05c287c53be7550605f0e0661bb067f118d0b07fd92cc5a | 1291/1291 | 3ca882e1122772427c907d2e9cc940aedf447b80 | PASS |
| alert-outbox.xml | 9bbcfb692f59477681f44f964227237129672ca4bf9683644fad865ae42fdadd | 9bbcfb692f59477681f44f964227237129672ca4bf9683644fad865ae42fdadd | 3901/3901 | 3ca882e1122772427c907d2e9cc940aedf447b80 | PASS |
| backend-pytest.xml | 570ae3785cc530879e22ec40fed25f622422ae2e2cc8a804cc1834062ab7a47f | 570ae3785cc530879e22ec40fed25f622422ae2e2cc8a804cc1834062ab7a47f | 739113/739113 | 3ca882e1122772427c907d2e9cc940aedf447b80 | PASS |
| docx-render.xml | a82902de9092777f7da32ba0a4c6736173f9cb6d5d2a968c1849519b38fea0b5 | a82902de9092777f7da32ba0a4c6736173f9cb6d5d2a968c1849519b38fea0b5 | 4122/4122 | 3ca882e1122772427c907d2e9cc940aedf447b80 | PASS |
| long-running-reliability-smoke.xml | c2a1f131c2712a4a4bd6b00746b94ce8a09ba39508038c2f924c418ce27b0a56 | c2a1f131c2712a4a4bd6b00746b94ce8a09ba39508038c2f924c418ce27b0a56 | 382/382 | 3ca882e1122772427c907d2e9cc940aedf447b80 | PASS |
| migration-compatibility.xml | ccea27748f95d9baa6d87770216757ef0bec7409775fb2717feb2d5ac7cb5726 | ccea27748f95d9baa6d87770216757ef0bec7409775fb2717feb2d5ac7cb5726 | 1282/1282 | 3ca882e1122772427c907d2e9cc940aedf447b80 | PASS |
| pg-compat-matrix.xml | 69f3cd33dd80849701307f85089b68352b5f271635075627eaa697ee65399084 | 69f3cd33dd80849701307f85089b68352b5f271635075627eaa697ee65399084 | 1430/1430 | 3ca882e1122772427c907d2e9cc940aedf447b80 | PASS |
| postgresql.xml | b79af5fff14e88c3ccd2724f57c4e6d4d3a4afd5bd033222eae78637a410e06b | b79af5fff14e88c3ccd2724f57c4e6d4d3a4afd5bd033222eae78637a410e06b | 148646/148646 | 3ca882e1122772427c907d2e9cc940aedf447b80 | PASS |
| postgres-reliability.xml | 844e366bba7a5c05566f836d19d15d55b91df239deedf2a6355f383216d2540f | 844e366bba7a5c05566f836d19d15d55b91df239deedf2a6355f383216d2540f | 6932/6932 | 3ca882e1122772427c907d2e9cc940aedf447b80 | PASS |
| reconciliation-scheduler.xml | 860d96dc5c378ccdf660e41571833b13e5d164e77fa133cab9df434c5e82313e | 860d96dc5c378ccdf660e41571833b13e5d164e77fa133cab9df434c5e82313e | 1742/1742 | 3ca882e1122772427c907d2e9cc940aedf447b80 | PASS |
| sqlite-multiworker.xml | 749bcc8dd00d862f068ca33c651a70956090dbf581228cfc2e35be3d630ddf37 | 749bcc8dd00d862f068ca33c651a70956090dbf581228cfc2e35be3d630ddf37 | 2118/2118 | 3ca882e1122772427c907d2e9cc940aedf447b80 | PASS |
| bandit.json | 1bd466a57bfd8ae1e55ff3dcc0a14df37f428dba7c59ad2e36b42de81f56d40f | 1bd466a57bfd8ae1e55ff3dcc0a14df37f428dba7c59ad2e36b42de81f56d40f | 70661/70661 | 3ca882e1122772427c907d2e9cc940aedf447b80 | PASS |

- INCOMPLETE: tag_sha is empty
- INCOMPLETE: ci_run_id missing
- INCOMPLETE: ci_overall_status not PASS
- INCOMPLETE: document PENDING: 00_RC_MASTER_ACCEPTANCE_REPORT.md
- INCOMPLETE: document PENDING: 01_BASELINE_AND_CHANGELOG.md
- INCOMPLETE: document PENDING: 02_RELEASE_GATE_HARDENING_REPORT.md
- INCOMPLETE: document PENDING: 03_ARTIFACT_SHA256_VALIDATION_REPORT.md
- INCOMPLETE: document PENDING: 04_OUTBOX_ATOMIC_FENCING_REPORT.md
- INCOMPLETE: document PENDING: 05_TEST_EVIDENCE_CONSISTENCY_REPORT.md
- INCOMPLETE: document PENDING: 06_CI_AND_SECURITY_REPORT.md
- INCOMPLETE: document PENDING: 07_DATABASE_COMPATIBILITY_REPORT.md
- INCOMPLETE: document PENDING: 08_REMAINING_RISKS.md
- INCOMPLETE: document PENDING: 09_RELEASE_DECISION.md
- INCOMPLETE: required job not successful: python-lint (pending)
- INCOMPLETE: required job not successful: python-tests (pending)
- INCOMPLETE: required job not successful: docker-image (pending)
- INCOMPLETE: required job not successful: web (pending)
- INCOMPLETE: required job not successful: postgres (pending)
- INCOMPLETE: required job not successful: postgres-compat-matrix (pending)
- INCOMPLETE: required job not successful: docx-render (pending)
- INCOMPLETE: required job not successful: security-dependency-audit (pending)
- INCOMPLETE: required job not successful: security-sast (pending)
- INCOMPLETE: required job not successful: security-secret-scan (pending)
- INCOMPLETE: required job not successful: reliability-tests (pending)
- INCOMPLETE: required job not successful: long-running-reliability-smoke (pending)
- INCOMPLETE: required job not successful: release-evidence-validation (pending)
- INCOMPLETE: postgres matrix leg missing/failed: pg16->pg16
- INCOMPLETE: postgres matrix leg missing/failed: pg17->pg17
- INCOMPLETE: postgres matrix leg missing/failed: pg17->pg16
- INCOMPLETE: postgres matrix leg missing/failed: pg16->pg17
