import io
import json
from typing import Any, Dict, List
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Query
from fastapi.responses import StreamingResponse
from sqlalchemy import String, cast, exists, func, select
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.models.dataset import Dataset, DatasetRow
from app.schemas.dataset import (
    DatasetCloneRequest,
    DatasetCreate,
    DatasetRowCloneRequest,
    DatasetRowIdsCheckRequest,
    DatasetUpdate,
    DatasetResponse,
    DatasetRowCreate,
    DatasetRowUpdate,
    DatasetRowResponse,
    DatasetRowsResponse,
)


def _validate_row_data(data: Dict[str, Any], field_schema: list) -> List[str]:
    errors = []
    schema_fields = {f["name"]: f for f in field_schema}
    for f in field_schema:
        if f.get("required") and f["name"] not in data:
            errors.append(f"缺少必填字段: {f['name']}")
    for key in data:
        if key not in schema_fields:
            continue
        field_type = schema_fields[key].get("type", "text")
        value = data[key]
        if value is None:
            continue
        if field_type == "number" and not isinstance(value, (int, float)):
            try:
                float(value)
            except (ValueError, TypeError):
                errors.append(f"字段 {key} 应为数值类型")
        if field_type in ("text_list", "tags") and isinstance(value, str):
            try:
                parsed = json.loads(value)
                if not isinstance(parsed, list):
                    data[key] = [value]
                else:
                    data[key] = parsed
            except json.JSONDecodeError:
                # 测试同学在页面或 CSV 中经常用普通文本/换行文本填写评估标准。
                # 对 text_list/tags 做宽松兼容：JSON 数组优先，其次按换行拆分，单行文本作为单元素列表。
                data[key] = [item.strip() for item in value.splitlines() if item.strip()] or [value]
        if field_type == "conversation" and isinstance(value, str):
            try:
                parsed = json.loads(value)
                if isinstance(parsed, list):
                    data[key] = parsed
                else:
                    errors.append(f"字段 {key} 应为 JSON 对话数组")
            except json.JSONDecodeError:
                errors.append(f"字段 {key} 应为 JSON 对话数组")
        if field_type == "tool_call_list" and isinstance(value, str):
            try:
                parsed = json.loads(value)
                if isinstance(parsed, list):
                    data[key] = parsed
                else:
                    errors.append(f"字段 {key} 应为 JSON 工具调用数组")
            except json.JSONDecodeError:
                errors.append(f"字段 {key} 应为 JSON 工具调用数组")
        if field_type == "json" and isinstance(value, str):
            try:
                data[key] = json.loads(value)
            except json.JSONDecodeError:
                errors.append(f"字段 {key} 应为 JSON 对象或数组")
    return errors


def _normalize_record(record: Dict[str, Any], field_schema: list) -> Dict[str, Any]:
    normalized = dict(record or {})
    if field_schema:
        errors = _validate_row_data(normalized, field_schema)
        if errors:
            raise HTTPException(status_code=422, detail="; ".join(errors))
    return normalized


def _canonicalize_record(record: Dict[str, Any]) -> str:
    return json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _like_pattern(value: str) -> str:
    """转义 LIKE 通配符，避免用户输入 % / _ 时匹配范围意外放大。"""

    escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _match_text(expr, keyword: str):
    """在已解码的 JSON 文本值上做模糊匹配。"""

    return expr.like(_like_pattern(keyword), escape="\\")


def _json_text_match(keyword: str):
    """在 data JSON 的叶子值中模糊搜索，不误命中 JSON 字段名。

    SQLite 的 json_tree 会解码 \\uXXXX，且只取叶子值，
    因此数字不会误命中转义序列里的十六进制字符。
    """

    values = func.json_tree(DatasetRow.data).table_valued("value", "type").alias("json_values")
    expr = cast(values.c.value, String)
    return exists(
        select(1)
        .select_from(values)
        .where(
            values.c.type.in_(["text", "integer", "real"]),
            _match_text(expr, keyword),
        )
    )


def _field_text_match(field_name: str, value: str):
    """按单个字段值模糊搜索，避免匹配到 JSON 里的字段名。"""

    escaped_name = field_name.replace("\\", "\\\\").replace('"', '\\"')
    json_path = f'$."{escaped_name}"'
    expr = cast(func.json_extract(DatasetRow.data, json_path), String)
    return _match_text(expr, value)


def _load_import_records(filename: str, content: bytes) -> list[dict[str, Any]]:
    filename_lower = filename.lower()
    if filename_lower.endswith(".csv"):
        import pandas as pd

        df = pd.read_csv(io.BytesIO(content))
        return df.where(df.notna(), None).to_dict(orient="records")
    if filename_lower.endswith(".json"):
        parsed = json.loads(content)
        if not isinstance(parsed, list) or not all(isinstance(item, dict) for item in parsed):
            raise HTTPException(
                status_code=422,
                detail="JSON file must contain a list of objects",
            )
        return parsed
    raise HTTPException(
        status_code=422,
        detail="Unsupported file format. Please upload a CSV or JSON file.",
    )


def _collect_export_columns(dataset: Dataset, rows: list[DatasetRow]) -> list[str]:
    columns: list[str] = []
    seen: set[str] = set()
    # 行 id 放在第一列，便于导出后回溯定位（报告/人工复核/盲测都引用 row id）
    seen.add("id")
    columns.append("id")
    for field in dataset.field_schema or []:
        name = field.get("name")
        if name and name not in seen:
            seen.add(name)
            columns.append(name)
    for row in rows:
        for key in (row.data or {}).keys():
            if key not in seen:
                seen.add(key)
                columns.append(key)
    return columns


def _serialize_csv_value(value: Any) -> Any:
    if isinstance(value, (list, dict)):
        return json.dumps(value, ensure_ascii=False)
    return value


def _build_content_disposition(dataset_name: str, suffix: str) -> str:
    safe_name = (dataset_name or "dataset").strip()
    ascii_fallback = "".join(ch if ord(ch) < 128 and ch not in {'"', "\\"} else "_" for ch in safe_name).strip(" ._")
    ascii_fallback = ascii_fallback or "dataset"
    utf8_name = quote(f"{safe_name}.{suffix}")
    return f"attachment; filename=\"{ascii_fallback}.{suffix}\"; filename*=UTF-8''{utf8_name}"

router = APIRouter(prefix="/datasets", tags=["Datasets"])


# ---------------------------------------------------------------------------
# Dataset CRUD
# ---------------------------------------------------------------------------

@router.get("", response_model=List[DatasetResponse])
def list_datasets(db: Session = Depends(get_db)):
    return db.query(Dataset).all()


@router.post("", response_model=DatasetResponse, status_code=201)
def create_dataset(payload: DatasetCreate, db: Session = Depends(get_db)):
    dataset = Dataset(
        name=payload.name,
        description=payload.description,
        sample_type=payload.sample_type,
        field_schema=[f.model_dump() for f in payload.field_schema],
    )
    db.add(dataset)
    db.commit()
    db.refresh(dataset)
    return dataset


@router.get("/{dataset_id}", response_model=DatasetResponse)
def get_dataset(dataset_id: int, db: Session = Depends(get_db)):
    dataset = db.query(Dataset).filter(Dataset.id == dataset_id).first()
    if not dataset:
        raise HTTPException(status_code=404, detail="Dataset not found")
    return dataset


@router.put("/{dataset_id}", response_model=DatasetResponse)
def update_dataset(
    dataset_id: int, payload: DatasetUpdate, db: Session = Depends(get_db)
):
    dataset = db.query(Dataset).filter(Dataset.id == dataset_id).first()
    if not dataset:
        raise HTTPException(status_code=404, detail="Dataset not found")

    update_data = payload.model_dump(exclude_unset=True)
    new_schema = update_data.pop("field_schema", None)
    if new_schema is not None:
        if dataset.row_count > 0:
            raise HTTPException(
                status_code=400,
                detail="数据集非空，不能修改字段结构；请先清空数据行，或克隆一个新数据集后修改",
            )
        dataset.field_schema = [
            field if isinstance(field, dict) else field.model_dump() for field in new_schema
        ]

    for key, value in update_data.items():
        setattr(dataset, key, value)

    db.commit()
    db.refresh(dataset)
    return dataset


@router.post("/{dataset_id}/clone", response_model=DatasetResponse, status_code=201)
def clone_dataset(
    dataset_id: int,
    payload: DatasetCloneRequest | None = None,
    db: Session = Depends(get_db),
):
    """克隆数据集（含字段定义，默认连同行数据一起复制）。"""

    source = db.query(Dataset).filter(Dataset.id == dataset_id).first()
    if not source:
        raise HTTPException(status_code=404, detail="Dataset not found")

    include_rows = True if payload is None else payload.include_rows
    requested_name = (payload.name.strip() if payload and payload.name else "") or f"{source.name} 副本"

    clone = Dataset(
        name=requested_name,
        description=source.description,
        sample_type=source.sample_type,
        field_schema=list(source.field_schema or []),
        row_count=0,
    )
    db.add(clone)
    db.flush()

    if include_rows:
        source_rows = (
            db.query(DatasetRow)
            .filter(DatasetRow.dataset_id == dataset_id)
            .order_by(DatasetRow.row_index)
            .all()
        )
        for index, row in enumerate(source_rows):
            db.add(
                DatasetRow(
                    dataset_id=clone.id,
                    row_index=index,
                    data=dict(row.data or {}),
                )
            )
        clone.row_count = len(source_rows)

    db.commit()
    db.refresh(clone)
    return clone


@router.delete("/{dataset_id}", status_code=204)
def delete_dataset(dataset_id: int, db: Session = Depends(get_db)):
    dataset = db.query(Dataset).filter(Dataset.id == dataset_id).first()
    if not dataset:
        raise HTTPException(status_code=404, detail="Dataset not found")
    db.delete(dataset)
    db.commit()
    return None


# ---------------------------------------------------------------------------
# Dataset Rows
# ---------------------------------------------------------------------------

@router.post("/{dataset_id}/check-row-ids")
def check_dataset_row_ids(
    dataset_id: int,
    payload: DatasetRowIdsCheckRequest,
    db: Session = Depends(get_db),
):
    """校验用户输入的少量行 id 是否存在于数据集中（不拉取数据集全部 id）。

    按 400 个一批查询，避免 id 数量触发 SQLite 变量上限。
    """

    if not db.query(Dataset).filter(Dataset.id == dataset_id).first():
        raise HTTPException(status_code=404, detail="Dataset not found")

    ids = list(dict.fromkeys(payload.ids))
    valid: set[int] = set()
    for offset in range(0, len(ids), 400):
        chunk = ids[offset : offset + 400]
        valid.update(
            row_id
            for (row_id,) in (
                db.query(DatasetRow.id)
                .filter(
                    DatasetRow.dataset_id == dataset_id,
                    DatasetRow.id.in_(chunk),
                )
                .all()
            )
        )

    return {
        "valid": [value for value in ids if value in valid],
        "invalid": [value for value in ids if value not in valid],
    }


@router.get("/{dataset_id}/rows", response_model=DatasetRowsResponse)
def list_dataset_rows(
    dataset_id: int,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    row_id: int | None = Query(None, description="精确匹配行 ID"),
    row_index: int | None = Query(None, description="精确匹配行序号"),
    search: str | None = Query(None, description="在 data JSON 中模糊搜索"),
    field_filters: str | None = Query(
        None, description='按字段值过滤，JSON 对象格式，如 {"demandType":"装修需求"}'
    ),
    db: Session = Depends(get_db),
):
    dataset = db.query(Dataset).filter(Dataset.id == dataset_id).first()
    if not dataset:
        raise HTTPException(status_code=404, detail="Dataset not found")

    query = db.query(DatasetRow).filter(DatasetRow.dataset_id == dataset_id)

    # 行 ID / 行序号是结构化列，走精确匹配
    if row_id is not None:
        query = query.filter(DatasetRow.id == row_id)
    if row_index is not None:
        query = query.filter(DatasetRow.row_index == row_index)

    # data 是 JSON 列，保留一个整体模糊搜索入口
    keyword = (search or "").strip()
    if keyword:
        query = query.filter(_json_text_match(keyword))

    # 数据集字段单独过滤，只按字段值匹配，不误命中字段名
    if field_filters:
        try:
            parsed_filters = json.loads(field_filters)
        except json.JSONDecodeError:
            raise HTTPException(status_code=400, detail="字段筛选格式错误，需为 JSON 对象")
        if not isinstance(parsed_filters, dict):
            raise HTTPException(status_code=400, detail="字段筛选格式错误，需为 JSON 对象")

        allowed_fields = {field.get("name") for field in dataset.field_schema or []}
        for field_name, field_value in parsed_filters.items():
            if field_name not in allowed_fields:
                continue
            if field_value is None:
                continue
            value = str(field_value).strip()
            if not value:
                continue
            query = query.filter(_field_text_match(field_name, value))

    total = query.count()
    offset = (page - 1) * page_size
    items = (
        query.order_by(DatasetRow.row_index)
        .offset(offset)
        .limit(page_size)
        .all()
    )

    return DatasetRowsResponse(
        total=total,
        page=page,
        page_size=page_size,
        items=items,
    )


@router.post("/{dataset_id}/rows", response_model=DatasetRowResponse, status_code=201)
def add_dataset_row(
    dataset_id: int, payload: DatasetRowCreate, db: Session = Depends(get_db)
):
    dataset = db.query(Dataset).filter(Dataset.id == dataset_id).first()
    if not dataset:
        raise HTTPException(status_code=404, detail="Dataset not found")

    if dataset.field_schema:
        errors = _validate_row_data(payload.data, dataset.field_schema)
        if errors:
            raise HTTPException(status_code=422, detail="; ".join(errors))

    # Determine next row_index
    max_index = (
        db.query(DatasetRow.row_index)
        .filter(DatasetRow.dataset_id == dataset_id)
        .order_by(DatasetRow.row_index.desc())
        .first()
    )
    next_index = (max_index[0] + 1) if max_index else 0

    row = DatasetRow(
        dataset_id=dataset_id,
        row_index=next_index,
        data=payload.data,
    )
    db.add(row)

    dataset.row_count = (
        db.query(DatasetRow).filter(DatasetRow.dataset_id == dataset_id).count() + 1
    )

    db.commit()
    db.refresh(row)
    return row


@router.put("/{dataset_id}/rows/{row_id}", response_model=DatasetRowResponse)
def update_dataset_row(
    dataset_id: int,
    row_id: int,
    payload: DatasetRowUpdate,
    db: Session = Depends(get_db),
):
    """编辑单行数据：按数据集字段定义校验后整体替换 data。"""

    dataset = db.query(Dataset).filter(Dataset.id == dataset_id).first()
    if not dataset:
        raise HTTPException(status_code=404, detail="Dataset not found")

    row = (
        db.query(DatasetRow)
        .filter(DatasetRow.id == row_id, DatasetRow.dataset_id == dataset_id)
        .first()
    )
    if not row:
        raise HTTPException(status_code=404, detail="Dataset row not found")

    normalized = _normalize_record(dict(payload.data), dataset.field_schema or [])
    row.data = normalized
    db.commit()
    db.refresh(row)
    return row


@router.post(
    "/{dataset_id}/rows/{row_id}/clone",
    response_model=DatasetRowResponse,
    status_code=201,
)
def clone_dataset_row(
    dataset_id: int,
    row_id: int,
    payload: DatasetRowCloneRequest | None = None,
    db: Session = Depends(get_db),
):
    """克隆数据行：复制一份或多份，追加到数据集末尾。"""

    dataset = db.query(Dataset).filter(Dataset.id == dataset_id).first()
    if not dataset:
        raise HTTPException(status_code=404, detail="Dataset not found")

    source = (
        db.query(DatasetRow)
        .filter(DatasetRow.id == row_id, DatasetRow.dataset_id == dataset_id)
        .first()
    )
    if not source:
        raise HTTPException(status_code=404, detail="Dataset row not found")

    count = 1 if payload is None else max(1, min(int(payload.count or 1), 50))

    max_index = (
        db.query(DatasetRow.row_index)
        .filter(DatasetRow.dataset_id == dataset_id)
        .order_by(DatasetRow.row_index.desc())
        .first()
    )
    next_index = (max_index[0] + 1) if max_index else 0

    created: DatasetRow | None = None
    for offset in range(count):
        created = DatasetRow(
            dataset_id=dataset_id,
            row_index=next_index + offset,
            data=dict(source.data or {}),
        )
        db.add(created)
    db.flush()

    dataset.row_count = (
        db.query(DatasetRow).filter(DatasetRow.dataset_id == dataset_id).count()
    )

    db.commit()
    db.refresh(created)
    return created


@router.delete("/{dataset_id}/rows/{row_id}", status_code=204)
def delete_dataset_row(
    dataset_id: int, row_id: int, db: Session = Depends(get_db)
):
    row = (
        db.query(DatasetRow)
        .filter(DatasetRow.id == row_id, DatasetRow.dataset_id == dataset_id)
        .first()
    )
    if not row:
        raise HTTPException(status_code=404, detail="Dataset row not found")

    db.delete(row)

    dataset = db.query(Dataset).filter(Dataset.id == dataset_id).first()
    if dataset:
        dataset.row_count = (
            db.query(DatasetRow)
            .filter(DatasetRow.dataset_id == dataset_id)
            .count()
            - 1
        )

    db.commit()
    return None


# ---------------------------------------------------------------------------
# Import
# ---------------------------------------------------------------------------

@router.post("/{dataset_id}/import")
def import_dataset_rows(
    dataset_id: int,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
):
    dataset = db.query(Dataset).filter(Dataset.id == dataset_id).first()
    if not dataset:
        raise HTTPException(status_code=404, detail="Dataset not found")

    content = file.file.read()
    filename = file.filename or ""
    records = _load_import_records(filename, content)

    schema_names = {
        field.get("name") for field in (dataset.field_schema or []) if isinstance(field, dict)
    }
    rows_by_id = {
        row.id: row
        for row in db.query(DatasetRow).filter(DatasetRow.dataset_id == dataset_id).all()
    }
    existing_keys = {_canonicalize_record(row.data or {}) for row in rows_by_id.values()}
    seen_import_keys: set[str] = set()
    normalized_records: list[dict[str, Any]] = []
    skipped_duplicates = 0
    updated_count = 0
    for raw_record in records:
        record = dict(raw_record)
        # 导出文件第一列的 id 是行标识：命中本数据集的行则定向更新该行；
        # 未命中或缺失则作为新行导入。数据集字段里真的定义了 id 时，那是用户
        # 自己的数据列，保留在 data 里，不参与行定位。
        target_row: DatasetRow | None = None
        if "id" in record and "id" not in schema_names:
            try:
                target_row = rows_by_id.get(int(record.pop("id")))
            except (TypeError, ValueError):
                target_row = None

        normalized = _normalize_record(record, dataset.field_schema or [])

        if target_row is not None:
            # 内容无变化的定向刷新不计数，避免“更新 N 条”虚报
            if _canonicalize_record(target_row.data or {}) != _canonicalize_record(normalized):
                target_row.data = normalized
                updated_count += 1
            continue

        canonical = _canonicalize_record(normalized)
        if canonical in existing_keys or canonical in seen_import_keys:
            skipped_duplicates += 1
            continue
        seen_import_keys.add(canonical)
        normalized_records.append(normalized)

    # Determine starting row_index
    max_index = (
        db.query(DatasetRow.row_index)
        .filter(DatasetRow.dataset_id == dataset_id)
        .order_by(DatasetRow.row_index.desc())
        .first()
    )
    start_index = (max_index[0] + 1) if max_index else 0

    for i, record in enumerate(normalized_records):
        row = DatasetRow(
            dataset_id=dataset_id,
            row_index=start_index + i,
            data=record,
        )
        db.add(row)

    dataset.row_count = (
        db.query(DatasetRow).filter(DatasetRow.dataset_id == dataset_id).count()
        + len(normalized_records)
    )

    db.commit()

    return {
        "imported_count": len(normalized_records),
        "updated_count": updated_count,
        "skipped_duplicates": skipped_duplicates,
    }


@router.get("/{dataset_id}/export")
def export_dataset_rows(
    dataset_id: int,
    format: str = Query("csv"),
    db: Session = Depends(get_db),
):
    dataset = db.query(Dataset).filter(Dataset.id == dataset_id).first()
    if not dataset:
        raise HTTPException(status_code=404, detail="Dataset not found")

    rows = (
        db.query(DatasetRow)
        .filter(DatasetRow.dataset_id == dataset_id)
        .order_by(DatasetRow.row_index)
        .all()
    )
    records = []
    for row in rows:
        record = dict(row.data or {})
        # 数据里自带 id 字段时以数据为准，避免覆盖用户自定义列
        record.setdefault("id", row.id)
        records.append(record)
    export_format = (format or "csv").lower()
    dataset_name = (dataset.name or f"dataset-{dataset_id}").strip().replace("/", "-")

    if export_format == "json":
        payload = json.dumps(records, ensure_ascii=False, indent=2)
        return StreamingResponse(
            iter([payload.encode("utf-8")]),
            media_type="application/json; charset=utf-8",
            headers={
                "Content-Disposition": _build_content_disposition(dataset_name, "json")
            },
        )

    if export_format == "csv":
        import csv

        buffer = io.StringIO()
        columns = _collect_export_columns(dataset, rows)
        writer = csv.DictWriter(buffer, fieldnames=columns)
        writer.writeheader()
        for record in records:
            writer.writerow({key: _serialize_csv_value(record.get(key)) for key in columns})
        return StreamingResponse(
            iter([buffer.getvalue().encode("utf-8-sig")]),
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": _build_content_disposition(dataset_name, "csv")
            },
        )

    raise HTTPException(
        status_code=422,
        detail="Unsupported export format. Please choose csv or json.",
    )
