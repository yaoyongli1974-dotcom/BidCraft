# 测试证据一致性报告（机器生成）

JUnit XML 是测试数量的唯一事实来源；`release-evidence.json` 由
`scripts/generate_release_evidence.py` 从 JUnit 解析生成，并在生成后再次校验。

| Suite | Collected | Passed | Failed | Skipped | JUnit | Skip reason |
| --- | ---: | ---: | ---: | ---: | --- | --- |
| backend pytest | 4018 | 2945 | 0 | 1073 | `artifacts/backend-pytest.xml` | 需要 BIDCRAFT_TEST_PG_URL（专用测试库）; 缺少渲染工具：LibreOffice(soffice), poppler(pdfinfo), poppler(pdftotext)；黄金 PDF 断言无法执行；本地开发可设置 BIDCRAFT_DOCX_REQUIRE_RENDER=1 强制校验; 需要 BIDCRAFT_RESTORE_DRILL=1（恢复演练是 opt-in，默认跳过）; 需要 BIDCRAFT_TEST_PG_URL 才会运行真实 PostgreSQL 校验; Libre |
| PostgreSQL | 1082 | 1079 | 0 | 3 | `artifacts/postgresql.xml` | 缺少 PostgreSQL 客户端程序 psql; 需要 pg_dump（postgresql-client） |
| PG compat 16->16 | 4 | 1 | 0 | 3 | `artifacts/pg-compat-matrix.xml` | BIDCRAFT_TEST_PG17_URL 指向 PG16（期望 PG17） |
| PG compat 17->17 | 4 | 1 | 0 | 3 | `artifacts/pg-compat-matrix.xml` | BIDCRAFT_TEST_PG17_URL 指向 PG16（期望 PG17） |
| PG compat 17->16 | 4 | 1 | 0 | 3 | `artifacts/pg-compat-matrix.xml` | BIDCRAFT_TEST_PG17_URL 指向 PG16（期望 PG17） |
| PG compat 16->17 | 4 | 1 | 0 | 3 | `artifacts/pg-compat-matrix.xml` | BIDCRAFT_TEST_PG17_URL 指向 PG16（期望 PG17） |
| docx render | 28 | 27 | 0 | 1 | `artifacts/docx-render.xml` | 缺少渲染工具：LibreOffice(soffice), poppler(pdfinfo), poppler(pdftotext)；黄金 PDF 断言无法执行；本地开发可设置 BIDCRAFT_DOCX_REQUIRE_RENDER=1 强制校验 |
| reconciliation-scheduler | 12 | 12 | 0 | 0 | `artifacts/reconciliation-scheduler.xml` | - |
| sqlite-multiworker | 14 | 13 | 0 | 1 | `artifacts/sqlite-multiworker.xml` | 需要 BIDCRAFT_TEST_PG_URL（未配置，不计入 PASS） |
| alert-outbox | 31 | 31 | 0 | 0 | `artifacts/alert-outbox.xml` | - |
| alert-delivery-failure | 8 | 8 | 0 | 0 | `artifacts/alert-delivery-failure.xml` | - |
| migration-compatibility | 9 | 9 | 0 | 0 | `artifacts/migration-compatibility.xml` | - |
| long-running-reliability-smoke | 1 | 1 | 0 | 0 | `artifacts/long-running-reliability-smoke.xml` | - |
| postgres-reliability | 56 | 56 | 0 | 0 | `artifacts/postgres-reliability.xml` | - |
| reliability-api | 56 | 56 | 0 | 0 | `artifacts/postgres-reliability.xml` | - |
| alert-archive | 8 | 8 | 0 | 0 | `artifacts/alert-delivery-failure.xml` | - |

合计：5339 collected / 4249 passed /
0 failed / 1090 skipped。

v0.34.4 已修正：专项报告曾写 12 PASS / 1 SKIP，而 JUnit 实为 13 PASS / 1 SKIP；
v0.34.5 所有数字均由 XML 重新解析，不沿用人工数字。所有 skip 必须带明确原因，
不允许扩大 skip 范围获得通过。
