"""Отчёт прогона: JSON для машин и markdown для статьи."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

Status = Literal["pass", "fail", "skip", "invalid"]


@dataclass
class ScenarioResult:
    status: Status
    metrics: dict[str, Any] = field(default_factory=dict)
    invariants: dict[str, bool] = field(default_factory=dict)
    artifacts: list[str] = field(default_factory=list)
    note: str = ""

    def to_dict(self) -> dict:
        return {
            "status": self.status,
            "metrics": self.metrics,
            "invariants": self.invariants,
            "artifacts": self.artifacts,
            "note": self.note,
        }


@dataclass
class VariantReport:
    name: str
    description: dict[str, Any] = field(default_factory=dict)
    scenarios: dict[str, ScenarioResult] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            **self.description,
            "scenarios": {
                name: result.to_dict() for name, result in sorted(self.scenarios.items())
            },
        }


@dataclass
class RunReport:
    run: dict[str, Any] = field(default_factory=dict)
    variants: dict[str, VariantReport] = field(default_factory=dict)

    def variant(self, name: str) -> VariantReport:
        return self.variants.setdefault(name, VariantReport(name=name))

    def add_description(self, name: str, description: dict[str, Any]) -> None:
        self.variant(name).description.update(description)

    def add_scenario(
        self,
        variant: str,
        scenario: str,
        status: Status,
        metrics: dict[str, Any] | None = None,
        invariants: dict[str, bool] | None = None,
        artifacts: list[str] | None = None,
        note: str = "",
    ) -> ScenarioResult:
        result = ScenarioResult(
            status=status,
            metrics=metrics or {},
            invariants=invariants or {},
            artifacts=artifacts or [],
            note=note,
        )
        self.variant(variant).scenarios[scenario] = result
        return result

    def to_dict(self) -> dict:
        return {
            "run": self.run,
            "variants": {
                name: report.to_dict() for name, report in sorted(self.variants.items())
            },
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=2, sort_keys=True)

    def to_markdown(self) -> str:
        lines: list[str] = ["# e2e: отчёт", ""]
        if self.run:
            lines.append("## Прогон")
            lines.append("")
            for key in sorted(self.run):
                lines.append(f"- **{key}**: `{self.run[key]}`")
            lines.append("")

        lines.extend(["## Сводка", ""])
        lines.append("| Вариант | Сценарий | Статус | Ключевые метрики |")
        lines.append("|---|---|---|---|")
        for variant in sorted(self.variants):
            report = self.variants[variant]
            if not report.scenarios:
                lines.append(f"| `{variant}` | — | — | — |")
                continue
            for scenario, result in sorted(report.scenarios.items()):
                metrics = _short_metrics(result.metrics)
                lines.append(
                    f"| `{variant}` | `{scenario}` | {_status(result.status)} | {metrics} |"
                )
        lines.append("")

        for variant in sorted(self.variants):
            report = self.variants[variant]
            lines.extend([f"## `{variant}`", ""])
            if report.description:
                for key in sorted(report.description):
                    lines.append(f"- **{key}**: {_value(report.description[key])}")
                lines.append("")
            for scenario, result in sorted(report.scenarios.items()):
                lines.extend([f"### `{scenario}` — {_status(result.status)}", ""])
                if result.note:
                    lines.extend([result.note, ""])
                if result.metrics:
                    lines.append("| Метрика | Значение |")
                    lines.append("|---|---|")
                    for key in sorted(result.metrics):
                        lines.append(f"| `{key}` | {_value(result.metrics[key])} |")
                    lines.append("")
                if result.invariants:
                    lines.append("| Инвариант | Результат |")
                    lines.append("|---|---|")
                    for key in sorted(result.invariants):
                        lines.append(
                            f"| `{key}` | {'✅' if result.invariants[key] else '❌'} |"
                        )
                    lines.append("")
                if result.artifacts:
                    lines.append("Артефакты: " + ", ".join(f"`{a}`" for a in result.artifacts))
                    lines.append("")
        return "\n".join(lines).rstrip() + "\n"

    def write(self, directory: Path) -> tuple[Path, Path]:
        directory.mkdir(parents=True, exist_ok=True)
        json_path = directory / "report.json"
        md_path = directory / "report.md"
        json_path.write_text(self.to_json() + "\n", encoding="utf-8")
        md_path.write_text(self.to_markdown(), encoding="utf-8")
        return json_path, md_path


def _status(status: Status) -> str:
    return {
        "pass": "✅ pass",
        "fail": "❌ fail",
        "skip": "⏭️ skip",
        "invalid": "⚠️ invalid",
    }[status]


def _value(value: Any) -> str:
    if isinstance(value, float):
        return f"{value:.3f}"
    if isinstance(value, (dict, list)):
        return f"`{json.dumps(value, ensure_ascii=False)}`"
    return str(value)


def _short_metrics(metrics: dict[str, Any]) -> str:
    preferred = (
        "t_primary_changed_s",
        "t_first_write_s",
        "t_first_write_pooler_s",
        "writes_lost",
        "lost_total",
        "loss_ratio",
        "recovery_s",
    )
    parts = []
    for key in preferred:
        if key in metrics:
            parts.append(f"{key}={_value(metrics[key])}")
    if not parts:
        parts = [f"{key}={_value(value)}" for key, value in sorted(metrics.items())[:3]]
    return ", ".join(parts) if parts else "—"


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
