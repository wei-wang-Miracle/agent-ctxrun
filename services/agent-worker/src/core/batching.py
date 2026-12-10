"""
模块定位：洋葱架构 core 层 —— 大文件按完整记录分批切分与依赖覆盖范围合并规则。
核心职责：
    1. 按完整记录边界（兼容 CSV 引号内换行）切分输入数据批次，避免固定字节截断破坏记录结构；
    2. 对跨执行 `dependencies` 或历史分片清单执行覆盖范围合并与冲突检测（支持累计去重与增量拼接）。
设计边界：纯内存字节与区间计算，不读写 MinIO、数据库或磁盘。
协作关系：被 `application/file_execution.py` 与 `application/control.py` 调用，决定分片划界与依赖范围继承。
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class RecordBatchSlice:
    """
    功能：描述切分后的单个完整记录批次切片。
    作用：传递本批字节范围、记录编号起止（从 1 开始闭区间）及完整字节载荷。
    """

    batch_index: int
    start_record: int
    end_record: int
    payload: bytes
    header_bytes: bytes = b""


@dataclass(frozen=True, slots=True)
class CoverageRange:
    """
    功能：描述一个已产出的分片或依赖任务所覆盖的记录范围与版本绑定。
    作用：用于依赖倒序去重、增量拼账及规则变更时判定是否必须作废重算。
    """

    execution_id: str
    input_version: str
    rule_version: str
    start_record: int
    end_record: int
    is_cumulative: bool
    verified: bool
    object_key: str | None = None
    sha256: str | None = None
    size_bytes: int = 0


class CoverageConflictError(ValueError):
    """当多份依赖或分片在相同输入/规则下存在无法拆分核对的重叠范围时抛出。"""


def split_complete_records(
    raw: bytes,
    *,
    max_batch_bytes: int,
    has_header: bool = False,
) -> list[RecordBatchSlice]:
    """
    功能：按完整记录（遵循 CSV 引号内换行语义）将原始字节切分为多个不超过上限的批次。
    作用：防止按固定字节硬切把一条带引号内换行的记录劈成两半，同时避免单次把超大文件全量装入后续处理内存。
    参数：
        raw: 原始输入字节流。
        max_batch_bytes: 单批数据载荷（不含重复表头）期望上限；单条记录本身超过上限时仍完整保留成独立一批。
        has_header: 首条完整记录是否为表头（为 True 时仅提取为 `header_bytes` 不计入数据记录序号）。
    返回：
        list[RecordBatchSlice]：按记录先后排列的完整批次列表。
    """
    if max_batch_bytes < 1:
        raise ValueError("max_batch_bytes 必须大于等于 1")
    if not raw:
        return []

    records = _split_csv_aware_lines(raw)
    header_bytes = b""
    data_records = records
    if has_header and records:
        header_bytes = records[0]
        data_records = records[1:]

    if not data_records:
        return []

    batches: list[RecordBatchSlice] = []
    current_chunks: list[bytes] = []
    current_size = 0
    batch_start_record = 1
    current_record = 0

    for record in data_records:
        current_record += 1
        rec_len = len(record)
        # 若当前缓冲非空且加上本条会超过预算，则先封存当前批，保证每条完整记录不被劈断。
        if current_chunks and current_size + rec_len > max_batch_bytes:
            batches.append(
                RecordBatchSlice(
                    batch_index=len(batches),
                    start_record=batch_start_record,
                    end_record=current_record - 1,
                    payload=b"".join(current_chunks),
                    header_bytes=header_bytes,
                )
            )
            current_chunks = [record]
            current_size = rec_len
            batch_start_record = current_record
        else:
            current_chunks.append(record)
            current_size += rec_len

    if current_chunks:
        batches.append(
            RecordBatchSlice(
                batch_index=len(batches),
                start_record=batch_start_record,
                end_record=current_record,
                payload=b"".join(current_chunks),
                header_bytes=header_bytes,
            )
        )
    return batches


def _split_csv_aware_lines(raw: bytes) -> list[bytes]:
    """按引号状态切分完整记录行，保证双引号包裹的换行符不会触发错误断行。"""
    records: list[bytes] = []
    in_quotes = False
    start = 0
    i = 0
    length = len(raw)

    while i < length:
        byte = raw[i]
        if byte == 0x22:  # '"'
            # 处理双引号转义 ""：成对出现时不切换引号状态。
            if in_quotes and i + 1 < length and raw[i + 1] == 0x22:
                i += 2
                continue
            in_quotes = not in_quotes
        elif byte == 0x0A and not in_quotes:  # '\n'
            records.append(raw[start : i + 1])
            start = i + 1
        i += 1

    if start < length:
        records.append(raw[start:length])
    return records


def merge_coverage_ranges(
    ranges: list[CoverageRange],
    *,
    only_verified: bool = False,
) -> list[CoverageRange]:
    """
    功能：对同一输入版本与规则版本下的依赖/分片范围执行顺序无关的去重与拼账。
    作用：
        1. 若 `only_verified=True`，先剔除未经过独立核验（`verified=False`）的分片，拒绝未验证分片参与合并；
        2. 对于 `is_cumulative=True` 的累计成果（例如 1-40 与 1-80 就算倒序传入），仅保留最大覆盖 1-80，绝不重复叠加；
        3. 对于连续增量分片（例如 1-40 与 41-80），按 `start_record` 升序拼齐；
        4. 若两份无法拆开的增量或部分重叠区间交叉（且并非前缀累计包含关系），抛出 `CoverageConflictError` 要求按原输入重算或澄清。
    """
    if only_verified:
        ranges = [item for item in ranges if item.verified]
    if not ranges:
        return []

    by_group: dict[tuple[str, str], list[CoverageRange]] = {}
    for item in ranges:
        if item.start_record < 1 or item.end_record < item.start_record:
            raise CoverageConflictError(f"非法覆盖范围：{item.start_record}-{item.end_record}")
        by_group.setdefault((item.input_version, item.rule_version), []).append(item)

    merged: list[CoverageRange] = []
    for (_, _), group in sorted(by_group.items()):
        cumulatives = [item for item in group if item.is_cumulative]
        incrementals = [item for item in group if not item.is_cumulative]

        chosen_cum: CoverageRange | None = None
        if cumulatives:
            # 累计范围起点必须从 1 开始，且仅保留覆盖终点最大的那一份，避免数组倒序导致多算。
            for item in cumulatives:
                if item.start_record != 1:
                    raise CoverageConflictError(f"累计范围起点必须为 1，收到 {item.start_record}-{item.end_record}")
            chosen_cum = max(cumulatives, key=lambda x: (x.end_record, 1 if x.verified else 0))
            merged.append(chosen_cum)

        if incrementals:
            # 若存在累计成果 1-K，忽略已完全包含在 1-K 内的旧增量，对越过 K 的新增量先检重叠。
            cum_end = chosen_cum.end_record if chosen_cum is not None else 0
            filtered: list[CoverageRange] = []
            for inc in sorted(incrementals, key=lambda x: (x.start_record, x.end_record)):
                if inc.end_record <= cum_end:
                    continue
                if inc.start_record <= cum_end < inc.end_record:
                    raise CoverageConflictError(
                        f"增量范围 {inc.start_record}-{inc.end_record} 与累计范围 1-{cum_end} 部分交叉且不可拆分"
                    )
                if filtered and inc.start_record <= filtered[-1].end_record:
                    prev = filtered[-1]
                    raise CoverageConflictError(
                        f"增量范围 {inc.start_record}-{inc.end_record} 与 {prev.start_record}-{prev.end_record} 存在重叠"
                    )
                filtered.append(inc)
            merged.extend(filtered)

    return merged
