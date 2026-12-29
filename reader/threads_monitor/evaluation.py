"""Оценка классификатора на размеченной выборке (JSONL).

Бинарная цель («целевой спрос»): категория ∈ классы спроса И география
входит в основную статистику (TBILISI_CONFIRMED) И relevance ≥ порога —
ровно то, что попадёт в «Всего запросов». Precision/Recall/F1 считаются
по ней; дополнительно — точность категории, географии, препаратов и
матрица ошибок по категориям.
"""

import json
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from reader.threads_monitor.classifier import ClassificationResult, DemandClassifier


@dataclass
class EvalCase:
    id: str
    text: str
    lang: str
    expected_category: str
    expected_geo: str
    expected_products: list[str]
    unknown_product: str | None
    is_target: bool
    dup_group: str | None


@dataclass
class EvalReport:
    total: int
    tp: int
    fp: int
    fn: int
    tn: int
    category_correct: int
    geo_correct: int
    products_exact: int
    product_mentions_expected: int
    product_mentions_found: int
    unknown_expected: int
    unknown_found: int
    confusion: Counter = field(default_factory=Counter)
    geo_confusion: Counter = field(default_factory=Counter)
    errors: list[dict] = field(default_factory=list)
    by_lang: dict = field(default_factory=dict)

    @property
    def precision(self) -> float:
        return self.tp / (self.tp + self.fp) if self.tp + self.fp else 0.0

    @property
    def recall(self) -> float:
        return self.tp / (self.tp + self.fn) if self.tp + self.fn else 0.0

    @property
    def f1(self) -> float:
        p, r = self.precision, self.recall
        return 2 * p * r / (p + r) if p + r else 0.0


def load_cases(path: Path | str) -> list[EvalCase]:
    cases = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        raw = json.loads(line)
        cases.append(EvalCase(
            id=raw["id"], text=raw["text"], lang=raw.get("lang", "?"),
            expected_category=raw["expected_category"], expected_geo=raw["expected_geo"],
            expected_products=list(raw.get("expected_products") or []),
            unknown_product=raw.get("unknown_product"), is_target=bool(raw["is_target"]),
            dup_group=raw.get("dup_group"),
        ))
    return cases


def evaluate(classifier: DemandClassifier, cases: list[EvalCase]) -> EvalReport:
    report = EvalReport(
        total=0, tp=0, fp=0, fn=0, tn=0, category_correct=0, geo_correct=0, products_exact=0,
        product_mentions_expected=0, product_mentions_found=0, unknown_expected=0, unknown_found=0,
    )
    lang_stats: dict[str, Counter] = {}
    for case in cases:
        r: ClassificationResult = classifier.classify_rules(case.text)
        report.total += 1
        predicted = r.counted
        ls = lang_stats.setdefault(case.lang, Counter())
        if predicted and case.is_target:
            report.tp += 1
            ls["tp"] += 1
        elif predicted and not case.is_target:
            report.fp += 1
            ls["fp"] += 1
        elif not predicted and case.is_target:
            report.fn += 1
            ls["fn"] += 1
        else:
            report.tn += 1
            ls["tn"] += 1
        if r.category == case.expected_category:
            report.category_correct += 1
        if r.geo == case.expected_geo:
            report.geo_correct += 1
        if list(r.products) == case.expected_products or set(r.products) == set(case.expected_products):
            report.products_exact += 1
        report.product_mentions_expected += len(case.expected_products)
        report.product_mentions_found += len(set(r.products) & set(case.expected_products))
        if case.unknown_product:
            report.unknown_expected += 1
            expected_norm = case.unknown_product.casefold()[:5]
            if any(t.startswith(expected_norm[:4]) for t in r.unknown_terms):
                report.unknown_found += 1
        report.confusion[(case.expected_category, r.category)] += 1
        report.geo_confusion[(case.expected_geo, r.geo)] += 1
        wrong_target = predicted != case.is_target
        if wrong_target or r.category != case.expected_category or r.geo != case.expected_geo:
            report.errors.append({
                "id": case.id, "lang": case.lang,
                "kind": ("FP" if predicted else "FN") if wrong_target else "label",
                "expected": f"{case.expected_category}/{case.expected_geo}",
                "got": f"{r.category}/{r.geo}/rel={r.relevance_score}",
                "text": case.text,
            })
    for lang, c in lang_stats.items():
        p = c["tp"] / (c["tp"] + c["fp"]) if c["tp"] + c["fp"] else 0.0
        rc = c["tp"] / (c["tp"] + c["fn"]) if c["tp"] + c["fn"] else 0.0
        report.by_lang[lang] = {"n": sum(c.values()), "precision": p, "recall": rc, **c}
    return report


def format_report(report: EvalReport, *, title: str, show_errors: bool = True) -> str:
    lines = [
        f"== {title} ==",
        f"cases: {report.total} | target true: {report.tp + report.fn} | predicted: {report.tp + report.fp}",
        f"TP {report.tp}  FP {report.fp}  FN {report.fn}  TN {report.tn}",
        f"Precision {report.precision:.1%}  Recall {report.recall:.1%}  F1 {report.f1:.1%}",
        f"category accuracy {report.category_correct}/{report.total} ({report.category_correct / max(1, report.total):.1%})",
        f"geo accuracy {report.geo_correct}/{report.total} ({report.geo_correct / max(1, report.total):.1%})",
        f"products exact {report.products_exact}/{report.total}; mentions found "
        f"{report.product_mentions_found}/{report.product_mentions_expected}",
        f"unknown products surfaced {report.unknown_found}/{report.unknown_expected}",
        "by language: " + ", ".join(
            f"{lang} n={v['n']} P={v['precision']:.0%} R={v['recall']:.0%}" for lang, v in sorted(report.by_lang.items())
        ),
    ]
    if show_errors and report.errors:
        lines.append("-- errors --")
        for e in report.errors:
            lines.append(f"{e['id']} [{e['kind']}] exp {e['expected']} got {e['got']} | {e['text']}")
    return "\n".join(lines)
