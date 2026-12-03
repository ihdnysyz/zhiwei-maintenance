import logging
import os
import time
from datetime import datetime, timezone

import httpx
from sqlalchemy import delete, or_, select, text
from sqlalchemy.orm import defer

from .common import permitted_device
from .conversations import answer_turn, finish_answer, redact
from .db import DB, Chunk, FaultIndex, Job, Scope, add, audit, cfg, find, init_db, set_org, timestamp, uid
from .knowledge import fault_index_entries, parse_file
from .library import apply_publication_scope
from .model_config import get_ai_settings
from .rag import chunk_blocks, embed_documents

log = logging.getLogger("maintenance.worker")


def begin_write(db):
    if db.bind.dialect.name == "sqlite":
        db.execute(text("BEGIN IMMEDIATE"))


def claim():
    instant = timestamp()
    with DB.begin() as db:
        begin_write(db)
        job = db.scalar(select(Job).where(
            or_(Job.state == "pending", (Job.state == "running") & (Job.leased_until < instant)),
            Job.available <= instant,
        ).order_by(Job.available).limit(1).with_for_update(skip_locked=True))
        if job:
            job.state = "running"
            job.lease = uid()
            job.leased_until = instant + (3600 if job.kind in {"parse", "reindex"} else 180)
            job.attempts += 1
        return job


def external_headers():
    return {"Authorization": f"Bearer {cfg.integration_token}"} if cfg.integration_token else {}


def external_result(job):
    with DB.begin() as db:
        begin_write(db)
        row = find(db, job.org, "submission", id=job.target, lock=True)
        if not row or row.status == "created":
            return None
        create = job.kind == "submit" and row.status in {"queued", "retry_queued"}
        if create:
            draft = find(db, job.org, "draft", id=row.key)
            user = find(db, job.org, "user", key=row.owner)
            device = find(db, job.org, "device", id=draft.data["device"]["id"]) if draft else None
            if (not cfg.workorder_enabled or not cfg.workorder_url or not user or user.status != "active"
                    or not device or not permitted_device(user, device.data)):
                return "manual_review", "", False
            row.change("creating")
        request_id, payload, summary = [row.data[k] for k in ("requestId", "payload", "digest")]
    headers = external_headers()
    try:
        base = cfg.workorder_url.rstrip("/")
        if create:
            response = httpx.post(base, json={"requestId": request_id, "payload": payload, "digest": summary},
                                  headers={**headers, "Idempotency-Key": request_id}, timeout=12)
        else:
            response = httpx.get(f"{base}/{request_id}", headers=headers, timeout=12)
        response.raise_for_status()
        result = response.json()
        status = result.get("status", "unknown")
        if result.get("requestId") != request_id:
            return "unknown", "", False
        if status == "created" and isinstance(result.get("number"), str) and result["number"].strip():
            return "created", result["number"].strip()[:64], False
        if status == "not_created":
            return "not_created", "", result.get("sameKeyRetry") is True
        return "processing" if status == "processing" else "unknown", "", False
    except (httpx.HTTPError, ValueError, TypeError, AttributeError):
        return "unknown", "", False


def finish_external(db, job, result):
    if result is None:
        return
    row = find(db, job.org, "submission", id=job.target, lock=True)
    if not row or row.status == "created":
        return
    status, number, retry = result
    previous = row.status
    since = row.data.get("checkSince", timestamp())
    row.change(status, externalNumber=number, sameKeyRetry=retry, checkSince=since)
    if status == "created":
        draft = find(db, job.org, "draft", id=row.key, lock=True)
        ticket = find(db, job.org, "ticket", key=number.upper())
        if ticket and ticket.owner != draft.id:
            row.change("manual_review", note="外部单号与已有记录冲突")
        else:
            if not ticket:
                add(db, job.org, "ticket", key=number.upper(), owner=draft.id)
            draft.change("linked", externalNumber=number)
    elif status in {"unknown", "processing"}:
        if timestamp() - since >= 900:
            row.change("manual_review", note="查询超过 15 分钟，待人工核对")
        else:
            db.add(Job(org=job.org, kind="check", target=row.id, available=timestamp() + 30))
    if row.status != previous:
        labels = {"created": "外部工单已登记", "not_created": "外部系统确认未创建工单",
                  "manual_review": "外部工单待人工核对", "processing": "外部工单处理中", "unknown": "外部工单结果待确认"}
        audit(db, job.org, "worker", labels[row.status], row.id, job.id)


def existing_chunks(db, row):
    set_org(db, row.org)
    return list(db.scalars(select(Chunk).where(Chunk.org == row.org, Chunk.source == row.id)
                           .options(defer(Chunk.embedding)).order_by(Chunk.id)))


def chunk_contents(chunks):
    return [(chunk.id, chunk.position, chunk.body, chunk.ocr) for chunk in chunks]


def index_settings(settings):
    return tuple(settings.get(key) for key in
                 ("enabled", "chatUrl", "chatApiKey", "embeddingUrl", "embeddingApiKey", "embeddingModel"))


def reindex_result(settings, chunks):
    snapshot = chunk_contents(chunks)
    if not snapshot:
        raise ValueError("没有可重建的已校核切片")
    vectors, model, dims, degraded = embed_documents(settings, [redact(item[2]) for item in snapshot])
    if len(vectors) != len(snapshot):
        raise ValueError("向量数量与切片数量不匹配")
    return snapshot, vectors, model, dims, degraded, index_settings(settings)


def read_reindex(job):
    with DB() as db:
        row = find(db, job.org, "source", id=job.target)
        if not row or row.data.get("reindexState") != "queued":
            return None
        settings = get_ai_settings(db, job.org)
        chunks = existing_chunks(db, row)
    return reindex_result(settings, chunks)


def legacy_parse_status(db, row):
    # An older release queued reindex as parse and lost the display status.
    # Recover from the saved publication history, never create or edit a scope.
    # A block for a narrower batch does not withdraw the source itself.
    scope = db.scalar(select(Scope).where(
        Scope.org == row.org, Scope.source == row.id, Scope.batch == row.data.get("batch", ""),
        Scope.start <= datetime.now(timezone.utc),
    ).order_by(Scope.start.desc(), Scope.id.desc()).limit(1))
    if scope:
        return "published" if scope.status == "bind" else "withdrawn"
    if row.data.get("reviewer") and row.data.get("approvedDigest") == row.data.get("digest"):
        return "approved"
    return "review" if row.data.get("workorderLocator") else "calibration"


def finish_reindex(db, current, row, result, *, legacy=False):
    if not row or result is None or (not legacy and row.data.get("reindexState") != "queued"):
        return
    snapshot, vectors, model, dims, degraded, settings_key = result
    chunks = existing_chunks(db, row)
    if chunk_contents(chunks) != snapshot or index_settings(get_ai_settings(db, row.org)) != settings_key:
        if current.attempts < 3:
            current.state = "pending"
            current.available = timestamp()
            current.error = ""
            return
        current.state = "failed"
        current.error = "资料或向量配置在重建时持续变化，已保留原索引，请重试"
        if legacy:
            row.change(legacy_parse_status(db, row), indexReady=bool(chunks), ragStage="indexed", error="",
                       reindexState="failed", reindexError=current.error)
        else:
            row.change(reindexState="failed", reindexError=current.error)
        return
    db.execute(delete(FaultIndex).where(FaultIndex.org == row.org, FaultIndex.source == row.id))
    codes = []
    for chunk, vector in zip(chunks, vectors):
        chunk.embedding = vector
        chunk.embedding_model = model if vector is not None else ""
        codes.extend(fault_index_entries(row.org, row.id, chunk.id, chunk.position, chunk.body))
    if codes:
        db.execute(FaultIndex.__table__.insert(), codes)
    fields = dict(embeddingModel=model, embeddingDim=dims, embeddedCount=sum(v is not None for v in vectors),
                  keywordOnly=degraded, reindexState="done", reindexError="")
    if legacy:
        fields.update(indexReady=True, ragStage="indexed", error="")
    row.change(legacy_parse_status(db, row) if legacy else None, **fields)
    current.error = "远程向量不可用，已保留正文并回退至本地向量" if degraded else ""
    audit(db, row.org, "worker", "向量索引重建完成（保留资料正文与生效状态）", row.id, current.id)


def parse_source(job):
    with DB() as db:
        row = find(db, job.org, "source", id=job.target)
        if not row:
            raise ValueError("资料记录不存在")
        settings = get_ai_settings(db, job.org)
        chunks = existing_chunks(db, row)
        if not chunks:
            category = row.data["category"]
            blocks = parse_file(row.data["filename"], row.blob, category)
            document = list(chunk_blocks(
                blocks, category,
                chunk_size=settings["chunkSize"], chunk_overlap=settings["chunkOverlap"],
            ))
    if chunks:
        return None, reindex_result(settings, chunks)
    if not document:
        raise ValueError("没有可校核的文字")
    vectors, emb_model, emb_dim, degraded = embed_documents(
        settings, [redact(item[1]) for item in document],
    )
    return (document, vectors, emb_model, emb_dim, degraded, settings["chunkSize"], settings["chunkOverlap"]), None


def run(job):
    try:
        if job.kind == "parse":
            result, legacy = parse_source(job)
        elif job.kind == "reindex":
            result = read_reindex(job)
        elif job.kind in {"submit", "check"}:
            result = external_result(job)
        elif job.kind == "turn":
            with DB() as db:
                row = find(db, job.org, "turn", id=job.target)
                session = find(db, job.org, "session", id=row.owner) if row else None
                result = (answer_turn(db, job.org, row)
                          if session and session.status != "deleted" and row.status == "queued" else None)
        else:
            raise ValueError("不支持的后台操作")
        with DB.begin() as db:
            begin_write(db)
            current = db.get(Job, job.id, with_for_update=True)
            if not current or current.lease != job.lease:
                return
            current.state = "done"
            if job.kind == "reindex":
                row = find(db, job.org, "source", id=job.target, lock=True)
                finish_reindex(db, current, row, result)
            elif job.kind == "parse":
                row = find(db, job.org, "source", id=job.target, lock=True)
                if row and row.status == "queued" and legacy is not None:
                    finish_reindex(db, current, row, legacy, legacy=True)
                elif row and row.status == "queued":
                    set_org(db, job.org)
                    document, vectors, emb_model, emb_dim, degraded, chunk_size, chunk_overlap = result
                    db.execute(delete(FaultIndex).where(FaultIndex.org == job.org, FaultIndex.source == row.id))
                    db.execute(delete(Chunk).where(Chunk.org == job.org, Chunk.source == row.id))
                    codes = []
                    embedded_count = 0
                    for (position, body, ocr), vector in zip(document, vectors):
                        chunk_id = uid()
                        if vector is not None:
                            embedded_count += 1
                        db.add(Chunk(id=chunk_id, org=job.org, source=row.id, position=position, body=body, ocr=ocr,
                                     embedding=vector, embedding_model=emb_model if vector is not None else ""))
                        codes.extend(fault_index_entries(job.org, row.id, chunk_id, position, body))
                    if codes:
                        db.execute(FaultIndex.__table__.insert(), codes)
                    case_review = row.data.get("category") == "case" and bool(row.data.get("workorderLocator"))
                    fields = dict(
                        indexReady=True, ragStage="indexed", chunkCount=len(document),
                        embeddedCount=embedded_count, embeddingModel=emb_model, embeddingDim=emb_dim,
                        chunkSize=chunk_size, chunkOverlap=chunk_overlap,
                        ocr=any(item[2] for item in document), keywordOnly=degraded,
                    )
                    if row.data.get("publishOnParse") and not case_review:
                        row.change(approvedDigest=row.data["digest"], **fields)
                        published = apply_publication_scope(db, row, until_scheduled=True)
                        label = (f"RAG 索引完成（{len(document)} 切片 · {emb_model}），已自动生效" if published
                                 else "RAG 索引完成；保留已生效的新版本，未自动发布旧版")
                    else:
                        row.change("review" if case_review else "calibration", **fields)
                        label = "案例校验完成，已送独立审核" if case_review else f"RAG 索引完成（{len(document)} 切片），等待校核"
                    audit(db, job.org, "worker", label, row.id, job.id)
            elif job.kind == "turn":
                row = find(db, job.org, "turn", id=job.target)
                session = find(db, job.org, "session", id=row.owner, lock=True) if row else None
                if session and session.status != "deleted" and row.status == "queued" and result:
                    finish_answer(db, job.org, session, row, result)
                    current.error = "模型生成降级，已返回增强检索结果" if result.get("modelDegraded") else ""
            else:
                finish_external(db, job, result)
    except Exception as exc:
        log.warning("job %s (%s): %s", job.id, job.kind, type(exc).__name__)
        with DB.begin() as db:
            begin_write(db)
            current = db.get(Job, job.id, with_for_update=True)
            if not current or current.lease != job.lease:
                return
            display = str(exc)[:250] if isinstance(exc, ValueError) else "后台处理失败，请核对文件及服务状态"
            current.error = display
            current.state = "failed"
            if job.kind in {"parse", "reindex"}:
                row = find(db, job.org, "source", id=job.target, lock=True)
                if row and job.kind == "reindex" and row.data.get("reindexState") == "queued":
                    row.change(reindexState="failed", reindexError=display)
                elif row and job.kind == "parse" and row.status == "queued":
                    if existing_chunks(db, row):
                        row.change(legacy_parse_status(db, row), indexReady=True, ragStage="indexed", error="",
                                   reindexState="failed", reindexError=display)
                    else:
                        row.change("failed", ragStage="failed", error=display)
            elif job.kind == "turn":
                row = find(db, job.org, "turn", id=job.target, lock=True)
                if row and row.status == "queued":
                    row.change("done", decision="error", referenceIds=[],
                               answer="问答服务暂时不可用。请重试或将问题转交专家。")
            elif job.attempts < 3:
                current.kind = "check"
                current.state = "pending"
                current.available = timestamp() + 20 * job.attempts
            audit(db, job.org, "worker", "后台任务异常", job.target, job.id)


def main():
    logging.basicConfig(level=logging.INFO)
    if os.getenv("WORKER_INIT", "true").lower() == "true":
        init_db()
    while True:
        try:
            job = claim()
            if job:
                run(job)
            else:
                time.sleep(0.3)
        except Exception as exc:
            log.warning("worker loop error: %s", type(exc).__name__)
            time.sleep(1.0)


if __name__ == "__main__":
    main()

