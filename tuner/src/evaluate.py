"""
PromptEvaluator — Prompt 评测引擎

对指定 Prompt 模板在给定数据集上运行评测，输出 EvaluationReport。
支持 JSONL 格式数据集，每个样本包含 input / expected_output / category / difficulty。
"""

from __future__ import annotations

import json
import logging
import os
import re
import socket
import sys
import time
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

logger = logging.getLogger(__name__)

#: 离线模式告警去重标志：整个进程内只显式告警一次，避免每个样本重复刷屏
_OFFLINE_WARNED = False


def _warn_offline_mode(message: str) -> None:
    """显式告警离线模式（同时打印与写日志，每进程仅一次）。

    离线模式下所有样本返回空输出，评测指标全 0 且无意义；此处显式提示
    用户结果不可作为 Prompt 质量依据，而非静默返回空 dict。
    """
    global _OFFLINE_WARNED
    full = f"[离线模式] {message}"
    logger.warning(full)
    if not _OFFLINE_WARNED:
        _OFFLINE_WARNED = True
        print(full, file=sys.stderr)


# ─── Model Client (llm_d 网关) ────────────────────────────


def _resolve_llm_sock() -> str:
    """解析 llm_d 的 Unix socket 路径（与 daemon 的 run/llm.sock 约定一致）。"""
    explicit = os.environ.get("AIRY_LLM_SOCK", "").strip()
    if explicit:
        return explicit
    runtime = os.environ.get("AIRY_RUNTIME_DIR", "").strip()
    if runtime:
        return os.path.join(runtime, "llm.sock")
    home = os.environ.get("AIRY_HOME", "").strip()
    if home:
        return os.path.join(home, "run", "llm.sock")
    return os.path.join(os.path.expanduser("~/.airymaxrt"), "run", "llm.sock")


class GatewayModelClient:
    """经 agentrt/llm_d 网关执行一次真实对话（JSON-RPC ``complete``）。

    连接失败/网关错误/空输出均抛 :class:`RuntimeError`，绝不伪造输出。
    """

    def __init__(self, sock_path: Optional[str] = None, timeout_s: float = 30.0):
        self._sock_path = sock_path or _resolve_llm_sock()
        self._timeout = timeout_s

    def chat(
        self,
        messages: List[Dict[str, Any]],
        *,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
    ) -> str:
        params: Dict[str, Any] = {"messages": messages}
        if temperature is not None:
            params["temperature"] = temperature
        if max_tokens is not None:
            params["max_tokens"] = max_tokens
        request = {"jsonrpc": "2.0", "method": "complete", "params": params, "id": 1}
        data = json.dumps(request, ensure_ascii=False).encode("utf-8")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(self._timeout)
            try:
                sock.connect(self._sock_path)
            except OSError as exc:
                raise RuntimeError(
                    f"无法连接 llm_d 网关 {self._sock_path}: {exc}"
                ) from exc
            sock.sendall(data)
            chunks: List[bytes] = []
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                chunks.append(chunk)
                try:
                    json.loads(b"".join(chunks).decode("utf-8"))
                    break
                except json.JSONDecodeError:
                    continue
        if not chunks:
            raise RuntimeError(f"llm_d 网关未返回响应（{self._sock_path}）")
        response = json.loads(b"".join(chunks).decode("utf-8"))
        if response.get("error") is not None:
            raise RuntimeError(f"llm_d 网关返回错误：{response['error']}")
        result = response.get("result") or {}
        try:
            content = result["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise RuntimeError(f"llm_d 网关响应缺少 choices/message: {result!r}") from exc
        if not isinstance(content, str) or not content.strip():
            raise RuntimeError("llm_d 网关返回空补全内容")
        return content


def _parse_actual_output(content: str) -> Dict[str, Any]:
    """把模型输出解析为结构化 dict；无法解析时如实报错。"""
    text = content.strip()
    fenced = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if fenced:
        text = fenced.group(1).strip()
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"模型输出不是合法 JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError("模型输出须为 JSON 对象")
    return parsed

# ─── Data Models ──────────────────────────────────────────


@dataclass
class PromptCase:
    """单个评测样本。"""

    input: str
    expected_output: Dict[str, Any]
    category: str = "general"
    difficulty: str = "medium"  # easy / medium / hard


@dataclass
class EvaluatedCase(PromptCase):
    """评测后的样本，包含实际输出和评测指标。"""

    actual_output: Dict[str, Any] = field(default_factory=dict)
    precision: float = 0.0
    recall: float = 0.0
    hallucination: bool = False
    latency_ms: int = 0
    error: Optional[str] = None


@dataclass
class EvaluationReport:
    """完整评测报告。"""

    prompt_name: str
    version: str
    dataset_path: str
    total_cases: int = 0
    passed_cases: int = 0
    failed_cases: int = 0
    error_cases: int = 0
    avg_precision: float = 0.0
    avg_recall: float = 0.0
    hallucination_rate: float = 0.0
    avg_latency_ms: float = 0.0
    p95_latency_ms: float = 0.0
    by_category: Dict[str, Dict[str, float]] = field(default_factory=dict)
    by_difficulty: Dict[str, Dict[str, float]] = field(default_factory=dict)
    cases: List[Dict[str, Any]] = field(default_factory=list)
    timestamp: str = ""


# ─── Dataset Loader ───────────────────────────────────────


def load_dataset(dataset_path: str) -> List[PromptCase]:
    """从 JSONL 文件加载评测数据集。

    每行格式: {"input": "...", "expected_output": {...}, "category": "...", "difficulty": "..."}
    """
    cases: List[PromptCase] = []
    path = Path(dataset_path)
    if not path.exists():
        raise FileNotFoundError(f"Dataset not found: {dataset_path}")

    with open(path, "r", encoding="utf-8") as f:
        for line_no, line in enumerate(f, 1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            try:
                obj = json.loads(line)
                cases.append(
                    PromptCase(
                        input=obj["input"],
                        expected_output=obj.get("expected_output", {}),
                        category=obj.get("category", "general"),
                        difficulty=obj.get("difficulty", "medium"),
                    )
                )
            except (json.JSONDecodeError, KeyError) as exc:
                logger.warning("Skipping invalid line %d: %s", line_no, exc)

    logger.info("Loaded %d cases from %s", len(cases), dataset_path)
    return cases


# ─── Prompt Template Loader ───────────────────────────────


def load_prompt_template(prompts_dir: str, prompt_name: str) -> Dict[str, Any]:
    """从 registry.yaml 查找并加载指定 Prompt 模板。"""
    registry_path = Path(prompts_dir) / "registry.yaml"
    if not registry_path.exists():
        raise FileNotFoundError(f"Registry not found: {registry_path}")

    with open(registry_path, "r", encoding="utf-8") as f:
        registry = yaml.safe_load(f)

    for entry in registry.get("prompts", []):
        if entry["name"] == prompt_name:
            template_path = Path(prompts_dir) / entry["path"]
            with open(template_path, "r", encoding="utf-8") as tf:
                return yaml.safe_load(tf)

    raise ValueError(f"Prompt '{prompt_name}' not found in registry")


# ─── Scoring Helpers ──────────────────────────────────────


def _compute_field_precision(
    expected: Dict[str, Any], actual: Dict[str, Any]
) -> float:
    """计算字段级精确率：actual 中正确字段数 / actual 中总字段数。"""
    if not actual:
        return 0.0
    correct = 0
    total = 0
    for key, value in actual.items():
        total += 1
        if key in expected and actual[key] == expected[key]:
            correct += 1
    return correct / total if total > 0 else 0.0


def _compute_field_recall(
    expected: Dict[str, Any], actual: Dict[str, Any]
) -> float:
    """计算字段级召回率：expected 中被正确覆盖的字段数 / expected 中总字段数。"""
    if not expected:
        return 1.0
    correct = 0
    for key, value in expected.items():
        if key in actual and actual[key] == value:
            correct += 1
    return correct / len(expected)


def _detect_hallucination(
    expected: Dict[str, Any], actual: Dict[str, Any]
) -> bool:
    """检测幻觉：actual 中存在 expected 中没有的字段且值不匹配。"""
    for key, value in actual.items():
        if key not in expected:
            # 新增字段不一定是幻觉，但如果值明显不合理则标记
            if isinstance(value, str) and len(value) > 200:
                return True
        elif actual[key] != expected[key] and expected[key] is not None:
            # 字段存在但值不匹配
            if isinstance(value, (int, float)) and isinstance(
                expected[key], (int, float)
            ):
                # 数值偏差超过 50% 视为幻觉
                if expected[key] != 0 and abs(value - expected[key]) / abs(expected[key]) > 0.5:
                    return True
    return False


# ─── Evaluator ────────────────────────────────────────────


class PromptEvaluator:
    """Prompt 评测引擎。

    用法::

        evaluator = PromptEvaluator(
            prompts_dir="ecosystem/prompts",
            gateway_url="http://localhost:8080",
        )
        report = evaluator.evaluate(
            prompt_name="extract_facts",
            version="1.0.0",
            dataset_path="eval/extract_facts.jsonl",
        )
    """

    def __init__(
        self,
        prompts_dir: str = "",
        timeout_ms: int = 30000,
        **kwargs: Any,
    ):
        """Prompt 评测引擎。

        通过 llm_d 网关（或注入的 llm_client）调用真实模型产出 actual_output；
        模型不可达/输出无法解析时逐样本如实记录 error，不伪造评测输入。
        """
        if not prompts_dir:
            prompts_dir = str(Path(__file__).resolve().parents[2])
        self._prompts_dir = prompts_dir
        self._timeout_ms = timeout_ms
        # 可注入真实模型客户端（需提供 chat(messages, **kw) -> str）；
        # 缺省经 llm_d 网关调用，绝不把模板渲染冒充模型输出。
        self._llm_client = kwargs.get("llm_client")

    # ── Main API ──────────────────────────────────────────

    def evaluate(
        self,
        prompt_name: str,
        version: str,
        dataset_path: str,
        *,
        max_cases: Optional[int] = None,
        categories: Optional[List[str]] = None,
    ) -> EvaluationReport:
        """对指定 Prompt 模板在给定数据集上运行评测。"""
        cases = load_dataset(dataset_path)
        if categories:
            cases = [c for c in cases if c.category in categories]
        if max_cases:
            cases = cases[:max_cases]

        template = load_prompt_template(self._prompts_dir, prompt_name)
        target_metrics = template.get("metrics", {})

        evaluated: List[EvaluatedCase] = []
        for idx, case in enumerate(cases):
            logger.info(
                "Evaluating case %d/%d [%s/%s]",
                idx + 1,
                len(cases),
                case.category,
                case.difficulty,
            )
            evaluated.append(self._evaluate_single(case, template))

        return self._build_report(
            prompt_name=prompt_name,
            version=version,
            dataset_path=dataset_path,
            evaluated=evaluated,
            target_metrics=target_metrics,
        )

    # ── Internal ──────────────────────────────────────────

    def _evaluate_single(
        self, case: PromptCase, template: Dict[str, Any]
    ) -> EvaluatedCase:
        """评测单个样本。"""
        start = time.monotonic()
        try:
            actual_output = self._run_model(case, template)
            latency_ms = int((time.monotonic() - start) * 1000)

            precision = _compute_field_precision(case.expected_output, actual_output)
            recall = _compute_field_recall(case.expected_output, actual_output)
            hallucination = _detect_hallucination(case.expected_output, actual_output)

            return EvaluatedCase(
                input=case.input,
                expected_output=case.expected_output,
                category=case.category,
                difficulty=case.difficulty,
                actual_output=actual_output,
                precision=precision,
                recall=recall,
                hallucination=hallucination,
                latency_ms=latency_ms,
            )
        except Exception as exc:
            latency_ms = int((time.monotonic() - start) * 1000)
            logger.error("Case evaluation failed: %s", exc)
            return EvaluatedCase(
                input=case.input,
                expected_output=case.expected_output,
                category=case.category,
                difficulty=case.difficulty,
                latency_ms=latency_ms,
                error=str(exc),
            )

    def _get_client(self) -> Any:
        """返回真实模型客户端（注入优先，否则经 llm_d 网关）。"""
        if self._llm_client is not None:
            return self._llm_client
        return GatewayModelClient(timeout_s=max(self._timeout_ms, 1) / 1000.0)

    @staticmethod
    def _render_user_template(case: PromptCase, user_tpl: str) -> str:
        """用样本字段渲染 user_template 的占位符。"""
        rendered = user_tpl
        for key, val in case.__dict__.items():
            placeholder = "{" + key + "}"
            if placeholder in rendered:
                rendered = rendered.replace(placeholder, str(val))
        unresolved = re.findall(r"\{[a-zA-Z_][a-zA-Z0-9_]*\}", rendered)
        if unresolved:
            raise ValueError(f"模板存在未解析占位符: {unresolved}")
        return rendered

    def _run_model(
        self, case: PromptCase, template: Dict[str, Any]
    ) -> Dict[str, Any]:
        """调用真实模型产出 actual_output；失败时异常上抛由调用方如实记录。"""
        system = template.get("system", "") or ""
        user = self._render_user_template(
            case, template.get("user_template", "") or ""
        )
        messages: List[Dict[str, Any]] = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": user})

        temperature = template.get("temperature")
        max_tokens = template.get("max_tokens")
        content = self._get_client().chat(
            messages, temperature=temperature, max_tokens=max_tokens
        )
        return _parse_actual_output(content)

    def _build_report(
        self,
        prompt_name: str,
        version: str,
        dataset_path: str,
        evaluated: List[EvaluatedCase],
        target_metrics: Dict[str, Any],
    ) -> EvaluationReport:
        """汇总评测结果生成报告。"""
        total = len(evaluated)
        error_cases = sum(1 for e in evaluated if e.error is not None)
        valid = [e for e in evaluated if e.error is None]

        avg_precision = (
            sum(e.precision for e in valid) / len(valid) if valid else 0.0
        )
        avg_recall = sum(e.recall for e in valid) / len(valid) if valid else 0.0
        hallucination_rate = (
            sum(1 for e in valid if e.hallucination) / len(valid) if valid else 0.0
        )
        latencies = sorted([e.latency_ms for e in valid])
        avg_latency = sum(latencies) / len(latencies) if latencies else 0.0
        p95_latency = (
            latencies[int(len(latencies) * 0.95)] if latencies else 0.0
        )

        # 按类别分组统计
        by_category: Dict[str, Dict[str, float]] = {}
        for e in valid:
            cat = e.category
            if cat not in by_category:
                by_category[cat] = {
                    "count": 0,
                    "precision_sum": 0.0,
                    "recall_sum": 0.0,
                    "hallucination_count": 0,
                }
            by_category[cat]["count"] += 1
            by_category[cat]["precision_sum"] += e.precision
            by_category[cat]["recall_sum"] += e.recall
            by_category[cat]["hallucination_count"] += int(e.hallucination)

        for cat, stats in by_category.items():
            n = stats.pop("count")
            stats["avg_precision"] = stats.pop("precision_sum") / n if n else 0.0
            stats["avg_recall"] = stats.pop("recall_sum") / n if n else 0.0
            stats["hallucination_rate"] = (
                stats.pop("hallucination_count") / n if n else 0.0
            )

        # 按难度分组统计
        by_difficulty: Dict[str, Dict[str, float]] = {}
        for e in valid:
            diff = e.difficulty
            if diff not in by_difficulty:
                by_difficulty[diff] = {
                    "count": 0,
                    "precision_sum": 0.0,
                    "recall_sum": 0.0,
                }
            by_difficulty[diff]["count"] += 1
            by_difficulty[diff]["precision_sum"] += e.precision
            by_difficulty[diff]["recall_sum"] += e.recall

        for diff, stats in by_difficulty.items():
            n = stats.pop("count")
            stats["avg_precision"] = stats.pop("precision_sum") / n if n else 0.0
            stats["avg_recall"] = stats.pop("recall_sum") / n if n else 0.0

        # 判断通过/失败
        passed = sum(
            1
            for e in valid
            if e.precision >= target_metrics.get("target_precision", 0.8)
            and e.recall >= target_metrics.get("target_recall", 0.75)
            and not e.hallucination
        )

        return EvaluationReport(
            prompt_name=prompt_name,
            version=version,
            dataset_path=dataset_path,
            total_cases=total,
            passed_cases=passed,
            failed_cases=len(valid) - passed,
            error_cases=error_cases,
            avg_precision=round(avg_precision, 4),
            avg_recall=round(avg_recall, 4),
            hallucination_rate=round(hallucination_rate, 4),
            avg_latency_ms=round(avg_latency, 1),
            p95_latency_ms=round(p95_latency, 1),
            by_category=by_category,
            by_difficulty=by_difficulty,
            cases=[asdict(e) for e in evaluated],
            timestamp=time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        )


# ─── CLI Entry Point ──────────────────────────────────────


def main() -> None:
    """CLI 入口: agentrt prompt tune <name> --dataset=<path>"""
    import argparse

    parser = argparse.ArgumentParser(description="AgentRT Prompt Evaluator")
    parser.add_argument("prompt_name", help="Prompt template name")
    parser.add_argument("--version", default="1.0.0", help="Template version")
    parser.add_argument("--dataset", required=True, help="Path to JSONL dataset")
    parser.add_argument(
        "--prompts-dir",
        default="ecosystem/prompts",
        help="Prompts directory",
    )
    parser.add_argument(
        "--gateway-url",
        default=None,
        help="(已废弃，0.1.6 S-3) 历史参数：prompts 为离线评测定位，不再调用网关",
    )
    parser.add_argument("--max-cases", type=int, default=None)
    parser.add_argument("--output", default=None, help="Output report path (JSON)")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO)

    evaluator = PromptEvaluator(
        prompts_dir=args.prompts_dir,
        gateway_url=args.gateway_url,
    )
    report = evaluator.evaluate(
        prompt_name=args.prompt_name,
        version=args.version,
        dataset_path=args.dataset,
        max_cases=args.max_cases,
    )

    report_dict = asdict(report)
    output = json.dumps(report_dict, indent=2, ensure_ascii=False)

    if args.output:
        Path(args.output).parent.mkdir(parents=True, exist_ok=True)
        Path(args.output).write_text(output, encoding="utf-8")
        logger.info("Report saved to %s", args.output)
    else:
        print(output)  # noqa: T201


if __name__ == "__main__":
    main()
