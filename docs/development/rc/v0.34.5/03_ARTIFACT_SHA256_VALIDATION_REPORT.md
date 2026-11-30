# Artifact SHA256 真实校验报告（机器生成）

每个 Artifact 必须包含 `name/path/checksum/size/source_commit`。校验器流式读取真实文件，
重算 SHA256 与字节数，并与 Manifest 比对；来源 Commit 必须与 Release Commit 一致。
路径先规范化再解析，拒绝绝对路径、`..` 穿越与指向仓库外的符号链接。

| Name | Size | SHA256 | Source Commit |
| --- | ---: | --- | --- |
| alert-delivery-failure.xml | 1291 | `7cca57ea3ca19b0ba05c287c53be7550605f0e0661bb067f118d0b07fd92cc5a` | `2d02268ffac77f2f7b83b76f7383d71e11196d44` |
| alert-outbox.xml | 3901 | `9bbcfb692f59477681f44f964227237129672ca4bf9683644fad865ae42fdadd` | `2d02268ffac77f2f7b83b76f7383d71e11196d44` |
| backend-pytest.xml | 739113 | `570ae3785cc530879e22ec40fed25f622422ae2e2cc8a804cc1834062ab7a47f` | `2d02268ffac77f2f7b83b76f7383d71e11196d44` |
| docx-render.xml | 4122 | `a82902de9092777f7da32ba0a4c6736173f9cb6d5d2a968c1849519b38fea0b5` | `2d02268ffac77f2f7b83b76f7383d71e11196d44` |
| long-running-reliability-smoke.xml | 382 | `c2a1f131c2712a4a4bd6b00746b94ce8a09ba39508038c2f924c418ce27b0a56` | `2d02268ffac77f2f7b83b76f7383d71e11196d44` |
| migration-compatibility.xml | 1282 | `ccea27748f95d9baa6d87770216757ef0bec7409775fb2717feb2d5ac7cb5726` | `2d02268ffac77f2f7b83b76f7383d71e11196d44` |
| pg-compat-matrix.xml | 1430 | `69f3cd33dd80849701307f85089b68352b5f271635075627eaa697ee65399084` | `2d02268ffac77f2f7b83b76f7383d71e11196d44` |
| postgresql.xml | 148646 | `b79af5fff14e88c3ccd2724f57c4e6d4d3a4afd5bd033222eae78637a410e06b` | `2d02268ffac77f2f7b83b76f7383d71e11196d44` |
| postgres-reliability.xml | 6932 | `844e366bba7a5c05566f836d19d15d55b91df239deedf2a6355f383216d2540f` | `2d02268ffac77f2f7b83b76f7383d71e11196d44` |
| reconciliation-scheduler.xml | 1742 | `860d96dc5c378ccdf660e41571833b13e5d164e77fa133cab9df434c5e82313e` | `2d02268ffac77f2f7b83b76f7383d71e11196d44` |
| sqlite-multiworker.xml | 2118 | `749bcc8dd00d862f068ca33c651a70956090dbf581228cfc2e35be3d630ddf37` | `2d02268ffac77f2f7b83b76f7383d71e11196d44` |
| bandit.json | 70661 | `1bd466a57bfd8ae1e55ff3dcc0a14df37f428dba7c59ad2e36b42de81f56d40f` | `2d02268ffac77f2f7b83b76f7383d71e11196d44` |

验证结果明细（含实际与期望 SHA256）见 `artifacts/evidence-validation.md`。
