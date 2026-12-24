# 大模型招标解析评测报告（SYNTHETIC_ONLY）

## 数据集来源与授权
`tests/fixtures/tender_llm/` 共 3 份**合成**招标文本（SYN-001-basic、SYN-002-multilot、SYN-003-ocr-noise-long），均标注 `SYNTHETIC_ONLY`，**无真实客户招标语料授权**，不得作为真实客户效果或生产准入结论。

文件类型分布：普通文本 1、多标段文本 1、OCR 噪声长文本 1；真实 PDF/扫描 PDF/DOCX、澄清补充、大型评分表、多页参数表场景未覆盖。

## 标注方法
`tests/fixtures/tender_llm/annotations.json` 人工标注项目基本信息、金额、日期、工期、评分项目/分值、资格/实质性/废标要求及原文位置。

## 模型与 Prompt
本评测使用 `tests/test_tender_llm_evaluation.py::SyntheticModel`（确定性模拟，仅从当前片段逐字抽取），不是真实云端/本地大模型；`PROMPT_VERSION=tender_parse_llm_v2`。

## 指标与结果
指标计算见 `synthetic_metrics.json`：字段/评分 TP/FP/FN、调用次数、接受/拒绝条目、覆盖率与人工复核项。合成用例暴露真实风险：评分项名称常带“评分办法：”等前缀，导致匹配偏差；多标段同名评分项需要 lot 维度去重；OCR 噪声文档中长文本仍会污染片段。这些属于合成模拟下的失败样本与典型误差，不声明真实模型准确率达标。

## 局限
未满足真实语料目标（关键字段 ≥98%、关键数值 ≥99%、资格实质性召回 ≥98%、评分 100%）；样本不足，不给总体 PASS。真实授权语料到位后须重新执行并归档。
