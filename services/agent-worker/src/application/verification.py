"""
模块定位：application 层 —— 任务意图分类、通用文件完整性核验与专项 CSV 核验器。
核心职责：
    1. 区分“通用文件分析/加工任务”“明确规则的 CSV 有序追加任务”与“真正缺少规则的歧义合并任务”；
    2. 为明确规则的 CSV 追加任务在沙箱干活前固定预期结果，并在交付前独立解析候选字节核对记录；
    3. 为通用文件任务提供内容摘要计算、UTF-8/二进制通用产物完整性校验与结构化核验证据。
设计边界：只读取字节并作客观裁决，不启动容器、不修改工作文件、不以模型自述或退出码替代核验。
协作关系：被 `adapters/inbound/files.py`（受理阶段预检与歧义拦截）和 `application/file_execution.py`
          （执行前制定预期、交付前独立验货）调用；绝不代替 `core/` 做终态迁移。
"""

from __future__ import annotations

import csv
import hashlib
import io
from collections.abc import Sequence
from dataclasses import dataclass
from collections.abc import Callable

RULE = "csv.append.ordered.keep_duplicates.v1"
# 服务支持最多 2 MiB 的候选对象，在进程加载时统一放宽标准库的单字段上限。
csv.field_size_limit(2 * 1024 * 1024)

_MERGE_VERBS = ("合并", "merge", "combine", "拼接", "整合成", "汇总成")
_EXPLICIT_OR_ANALYSIS_HINTS = (
    "追加",
    "保留重复",
    "去重",
    "主键",
    "字段",
    "列",
    "按",
    "join",
    "dedup",
    "分析",
    "解析",
    "统计",
    "总结",
    "摘要",
    "对比",
    "差异",
    "查看",
    "读取",
    "检查",
    "多少",
    "什么",
    "解释",
    "提取",
    "转换",
    "json",
    "markdown",
    "md",
    "txt",
)


def digest(data: bytes) -> str:
    """
    功能：计算输入原件与交付产物的 SHA-256 摘要。
    参数：
        data: 原始字节内容。
    返回：
        str：64 位小写十六进制 SHA-256 摘要。
    """
    return hashlib.sha256(data).hexdigest()


def rows(data: bytes) -> tuple[tuple[str, ...], ...]:
    """
    功能：按标准 CSV 语法解析 UTF-8 字节流并校验矩形表结构。
    参数：
        data: 待解析的 CSV 字节内容。
    返回：
        tuple[tuple[str, ...], ...]：包含表头与全部记录行的二维元组。
    """
    try:
        parsed = tuple(
            tuple(row)
            for row in csv.reader(
                io.StringIO(data.decode("utf-8-sig"), newline=""), strict=True
            )
        )
    except (UnicodeError, csv.Error) as error:
        raise ValueError("不是有效的 UTF-8 CSV") from error
    if not parsed or not parsed[0] or any(len(row) != len(parsed[0]) for row in parsed):
        raise ValueError("CSV 缺少表头或列数不一致")
    return parsed


def _looks_like_csv(data: bytes) -> bool:
    """判断字节内容是否可作为非空矩形 CSV 解析，用于歧义合并检测时识别表格输入。"""
    try:
        parsed = rows(data)
    except ValueError:
        return False
    # 至少有 1 列且有表头，常见含逗号分隔或至少 2 行记录的表格才参与多表合并歧义判定。
    return len(parsed[0]) >= 2 or len(parsed) >= 2


def is_ordered_csv_append_goal(goal: str) -> bool:
    """
    功能：判断用户目标是否明确声明了“按输入顺序追加并保留重复行”的 CSV 合并规则。
    参数：
        goal: 用户提交的任务目标文本。
    返回：
        bool：显式声明该规则时返回 True。
    """
    return "追加" in goal and "保留重复" in goal


def is_ambiguous_merge_goal(goal: str, payloads: Sequence[bytes]) -> bool:
    """
    功能：判断多份表格输入是否属于“缺少必要合并规则的歧义请求”。
    作用：仅在多张 CSV 表且用户只要求合并却未说明按行追加还是按字段去重时拦截，
          绝不误伤单文件解析、多文件对比分析、统计问答或已给出明确规则的加工任务。
    参数：
        goal: 用户提交的任务目标。
        payloads: 本次任务关联的输入文件字节列表。
    返回：
        bool：属于需拒绝猜测的歧义合并请求时返回 True。
    """
    if len(payloads) < 2:
        return False
    if not all(_looks_like_csv(data) for data in payloads):
        return False
    lowered = goal.lower()
    has_merge_verb = any(verb in lowered for verb in _MERGE_VERBS)
    if not has_merge_verb:
        return False
    has_rule_or_analysis = any(hint in lowered for hint in _EXPLICIT_OR_ANALYSIS_HINTS)
    return not has_rule_or_analysis


@dataclass(frozen=True)
class AppendExpectation:
    """
    功能：保存干活前从有序输入计算的 CSV 追加期望表与输入版本清单。
    作用：确保先确定及格线、再让沙箱执行，绝不用沙箱产物反推验收标准。
    """

    versions: tuple[str, ...]
    expected: tuple[tuple[str, ...], ...]

    @classmethod
    def prepare(cls, inputs: Sequence[bytes], rule: str) -> AppendExpectation:
        """
        功能：仅接受明确有序追加规则和表头一致的 CSV 输入，预先计算完整期望表。
        参数：
            inputs: 有序输入字节序列。
            rule: 规则标识，必须等于 `RULE`。
        返回：
            AppendExpectation：绑定输入版本号与期望二维表的不可变对象。
        """
        if rule != RULE:
            raise ValueError("需要明确有序追加并保留重复行的规则")
        tables = [rows(data) for data in inputs]
        if not tables or any(table[0] != tables[0][0] for table in tables):
            raise ValueError("输入缺失或表头不一致")
        return cls(
            tuple(map(digest, inputs)),
            (tables[0][0], *(r for t in tables for r in t[1:])),
        )

    def verify(self, candidate: bytes) -> dict:
        """
        功能：在沙箱外逐记录比对候选字节与期望表，返回绑定三类版本的核验证据。
        参数：
            candidate: 服务侧固定下来的待交付字节流。
        返回：
            dict：包含规则版本、输入版本、SHA-256、字节大小与记录数的证据字典。
        """
        if rows(candidate) != self.expected:
            raise ValueError("候选文件与预期的表头、记录内容或顺序不符")
        return dict(
            rule=RULE,
            inputs=self.versions,
            sha256=digest(candidate),
            size=len(candidate),
            records=len(self.expected) - 1,
        )


@dataclass(frozen=True)
class FileTaskPlan:
    """
    功能：表示带输入文件任务在受理或执行前确定的执行计划。
    作用：把通用文件任务与专项 CSV 有序追加任务统一在一个结构体中向下游交接。
    """

    input_versions: tuple[str, ...]
    candidate_path: str | None = None
    instruction: str = ""
    verify_candidate: Callable[[bytes], dict] | None = None


def select_file_rule(goal: str, inputs: Sequence[bytes]) -> str | None:
    """受理旧版自然语言 CSV 请求，并校验专项输入。"""
    if is_ordered_csv_append_goal(goal):
        AppendExpectation.prepare(inputs, RULE)
        return RULE
    if is_ambiguous_merge_goal(goal, inputs):
        raise ValueError(
            "检测到多个表格的合并请求但缺少明确合并规则；请说明是按输入顺序追加并保留重复行，还是按指定字段去重/汇总"
        )
    return None


def prepare_file_task(inputs: Sequence[bytes], rule: str | None) -> FileTaskPlan:
    """按已受理的规则固定执行时的输入版本与核验期望。"""
    if rule is not None:
        expectation = AppendExpectation.prepare(inputs, rule)
        return FileTaskPlan(
            tuple(map(digest, inputs)),
            "/work/result.csv",
            "请按输入顺序追加、保留重复记录和单个表头，并将结果写入 /work/result.csv。",
            expectation.verify,
        )
    return FileTaskPlan(tuple(map(digest, inputs)))
