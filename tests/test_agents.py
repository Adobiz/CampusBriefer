"""测试 agents/ 框架：SpanVerifier、SemanticRouter、LLMExtractor、CaptureAgent、PersonaPlanner、QueryAgent 与 AssistantPipeline 全链路。"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

from campus_agent.agents import (
    AssistantPipeline,
    CaptureAgent,
    CaptureInput,
    ExtractedEvidence,
    ExtractionPayload,
    LLMExtractor,
    PersonaMode,
    PersonaPlanner,
    QueryAgent,
    SemanticRouter,
    SpanVerifier,
    classify_data_class,
    detect_platform,
    is_noise_text,
)
from campus_agent.llm import (
    ImageInput,
    LLMError,
    ModelEndpoint,
    ModelGateway,
    ModelRouter,
    ProviderKind,
)
from campus_agent.models import (
    Account,
    DataClass,
    EvidenceType,
    Item,
    ItemKind,
    ItemStatus,
    Platform,
    RawEvent,
    Role,
    Source,
    SourceTier,
)
from campus_agent.store import Store

TZ = timezone(timedelta(hours=8))
NOW = datetime(2026, 9, 1, 10, 0, tzinfo=TZ)


def _dual_router(mock_handler) -> ModelRouter:
    cloud = ModelEndpoint(
        name="cloud",
        provider=ProviderKind.MOCK,
        model="cloud-v1",
        is_local=False,
        supports_vision=True,
    )
    local = ModelEndpoint(
        name="local",
        provider=ProviderKind.MOCK,
        model="ollama-local",
        is_local=True,
        supports_vision=True,
    )
    return ModelRouter([cloud, local], gateway=ModelGateway(mock_handler=mock_handler))


# ---------------------------------------------------------------- 1. SpanVerifier


def test_span_verifier_accepts_exact_spans_and_rejects_hallucination():
    body = "请在 2026年9月5日 23:59 前提交数据结构实验报告 PDF，命名 学号_姓名_实验三.pdf。"
    due_sub = "2026年9月5日 23:59 前"
    act_sub = "提交数据结构实验报告 PDF"
    due_start = body.index(due_sub)
    act_start = body.index(act_sub)

    payload = ExtractionPayload(
        kind=ItemKind.ASSIGNMENT,
        title="数据结构实验三报告",
        summary_l1="提交数据结构实验报告 PDF，2026-09-05 23:59 截止，命名 学号_姓名_实验三.pdf",
        summary_l2="提交 PDF 报告，注意命名格式。",
        due_at="2026-09-05T23:59:00+08:00",
        due_expr_raw=due_sub,
        course="数据结构",
        action_required=act_sub,
        confidence=0.95,
        field_confidence={"due_at": 0.96, "action_required": 0.92, "course": 0.90},
        evidence=[
            ExtractedEvidence(field="due_at", span=f"{due_start}:{due_start + len(due_sub)}", excerpt=due_sub),
            ExtractedEvidence(field="action_required", span=f"{act_start}:{act_start + len(act_sub)}", excerpt=act_sub),
            # 故意制造一个错误的 span（幻觉）
            ExtractedEvidence(field="course", span="0:4", excerpt="数据结构"),
        ],
    )

    report = SpanVerifier().verify(payload, body, published_at=NOW)
    assert not report.all_fields_invalid
    assert report.verified_due_at == datetime(2026, 9, 5, 23, 59, tzinfo=TZ)
    assert "course" in report.invalid_fields
    assert report.payload.course is None  # 未通过校验的字段必须清空
    assert report.confidence >= 0.90
    assert report.requires_confirmation is False


def test_span_verifier_penalizes_relative_time_without_anchor_and_past_due():
    body = "请本周五 18:00 前完成在线测验。"
    sub = "本周五 18:00 前"
    s = body.index(sub)
    payload = ExtractionPayload(
        kind=ItemKind.QUIZ,
        title="在线测验",
        summary_l1="x" * 120,  # 超过 100 字上限
        due_at="2026-08-20T18:00:00+08:00",  # 早于 published_at
        due_expr_raw=sub,
        due_anchor_at=None,  # 相对时间缺失锚定
        field_confidence={"due_at": 0.90},
        evidence=[ExtractedEvidence(field="due_at", span=f"{s}:{s + len(sub)}", excerpt=sub)],
    )
    report = SpanVerifier().verify(payload, body, published_at=NOW)
    assert len(report.payload.summary_l1) == 100
    assert report.confidence < 0.50
    assert report.requires_confirmation is True
    assert len(report.warnings) >= 2


# ---------------------------------------------------------------- 2. SemanticRouter


def test_semantic_router_noise_privacy_and_domains():
    router = SemanticRouter()

    assert is_noise_text("收到！")
    assert is_noise_text("+1")
    assert router.route_rule("", "谢谢老师").is_noise is True

    assert classify_data_class("请核对期末成绩单与GPA") == DataClass.SENSITIVE
    assert classify_data_class("请上传身份证号与银行卡") == DataClass.RESTRICTED

    campus_dec = router.route_rule("数据结构", "请提交第3章实验报告")
    assert campus_dec.kind == ItemKind.ASSIGNMENT
    assert campus_dec.domain == "campus"

    biz_dec = router.route_rule("费用报销", "请审批 Q3 差旅报销 OA流程")
    assert biz_dec.kind == ItemKind.ADMIN
    assert biz_dec.domain == "business"


# ---------------------------------------------------------------- 3. LLMExtractor


def test_llm_extractor_verifiable_and_sensitive_routing():
    routed_endpoints: list[str] = []

    def handler(ep, msgs, json_mode):
        routed_endpoints.append(ep.name)
        user_msg = msgs[-1].content
        # 找到原文 body 起始位置以返回精确 span
        marker = "从 0 开始）：\n"
        body = user_msg.split(marker, 1)[1].split("\n\n输出 JSON 模板", 1)[0]
        if "成绩单" in body:
            sub = "期末成绩单复核"
            idx = body.index(sub)
            return json.dumps(
                {
                    "kind": "notice",
                    "title": "期末成绩单复核",
                    "summary_l1": "核对期末成绩单，如有异议请于明日提交复核",
                    "summary_l2": "详细复核说明见原文。",
                    "confidence": 0.88,
                    "field_confidence": {"title": 0.9},
                    "evidence": [{"field": "title", "span": f"{idx}:{idx + len(sub)}", "excerpt": sub}],
                },
                ensure_ascii=False,
            )
        due_sub = "2026年9月4日 18:00 前"
        idx = body.index(due_sub)
        return json.dumps(
            {
                "kind": "assignment",
                "title": "数据库实验二",
                "summary_l1": "提交数据库实验二 SQL 脚本，9月4日 18:00 截止",
                "summary_l2": "需提交 SQL 脚本并在学习通上传。",
                "due_at": "2026-09-04T18:00:00+08:00",
                "due_expr_raw": due_sub,
                "confidence": 0.94,
                "field_confidence": {"due_at": 0.95},
                "evidence": [{"field": "due_at", "span": f"{idx}:{idx + len(due_sub)}", "excerpt": due_sub}],
            },
            ensure_ascii=False,
        )

    extractor = LLMExtractor(_dual_router(handler))

    # 普通作业走云端
    raw_hw = RawEvent(
        platform=Platform.XXT,
        event_type="assignment",
        external_id="hw_001",
        occurred_at=NOW,
        payload={"title": "数据库作业", "body": "请在 2026年9月4日 18:00 前在学习通提交数据库实验二 SQL 脚本。"},
    )
    res_hw = asyncio.run(extractor.aextract(raw_hw))
    assert res_hw.summary_source == "llm"
    assert res_hw.endpoint_used == "cloud"
    assert res_hw.item.due_at == datetime(2026, 9, 4, 18, 0, tzinfo=TZ)
    assert res_hw.item.requires_confirmation is False
    assert res_hw.item.sources[0].excerpt == "2026年9月4日 18:00 前"

    # 成绩单敏感通知强制走本地
    raw_grade = RawEvent(
        platform=Platform.DINGTALK,
        event_type="notice",
        external_id="grade_001",
        occurred_at=NOW,
        payload={"title": "通知", "body": "请查收期末成绩单复核安排。"},
    )
    res_grade = asyncio.run(extractor.aextract(raw_grade))
    assert res_grade.endpoint_used == "local"
    assert res_grade.is_local_model is True
    assert res_grade.item.data_class == DataClass.SENSITIVE


def test_llm_extractor_fallback_on_error_and_circuit_breaker():
    def always_fail(ep, msgs, json_mode):
        raise LLMError("service unavailable")

    extractor = LLMExtractor(_dual_router(always_fail), health_window=4)
    raw = RawEvent(
        platform=Platform.DINGTALK,
        event_type="assignment",
        external_id="fail_1",
        occurred_at=NOW,
        payload={"title": "算法作业", "body": "按时提交", "due": "2026-09-03 20:00"},
    )

    res1 = asyncio.run(extractor.aextract(raw))
    assert res1.summary_source == "rule"
    assert res1.item.requires_confirmation is True
    assert res1.item.due_at == datetime(2026, 9, 3, 20, 0, tzinfo=TZ)

    # 连续失败触发熔断
    res2 = asyncio.run(extractor.aextract(raw))
    assert extractor.health.status == "broken"
    assert "熔断" in (res2.fallback_reason or "")


# ---------------------------------------------------------------- 4. CaptureAgent


def test_capture_agent_splits_multi_item_text_and_handles_vision():
    # 1) 无 LLM 确定性多条拆分 + 平台识别 + 幂等
    cap_offline = CaptureAgent(model_router=None)
    forwarded = (
        "【班群通知】本周三件事别忘了：\n"
        "1. 学习通《操作系统》第2章作业，9月3日 23:59 前提交\n"
        "2. 智慧树《创业基础》看完第4章视频并完成章测试\n"
        "3. 云班课周五上午 10:00 轻直播签到"
    )
    r1 = asyncio.run(cap_offline.capture(CaptureInput(text=forwarded, occurred_at=NOW)))
    r2 = asyncio.run(cap_offline.capture(CaptureInput(text=forwarded, occurred_at=NOW)))
    assert len(r1.events) == 3
    assert [e.platform for e in r1.events] == [Platform.XXT, Platform.ZHIDAO, Platform.YBK]
    assert [e.external_id for e in r1.events] == [e.external_id for e in r2.events]  # 重复转发幂等

    # 2) 多模态截图补盲
    def vision_handler(ep, msgs, json_mode):
        assert msgs[-1].images
        return json.dumps(
            {
                "items": [
                    {
                        "platform": "xxt",
                        "event_type": "assignment",
                        "title": "概率论作业四",
                        "body": "学习通截图：概率论作业四请于 2026-09-06 22:00 前上传拍照版。",
                        "course_hint": "概率论",
                    }
                ]
            },
            ensure_ascii=False,
        )

    cap_vlm = CaptureAgent(model_router=_dual_router(vision_handler))
    img = ImageInput(mime_type="image/png", data_b64="iVBORw0KGgo=")
    rv = asyncio.run(cap_vlm.capture(CaptureInput(images=[img], occurred_at=NOW)))
    assert rv.used_vision is True
    assert len(rv.events) == 1
    assert rv.events[0].platform == Platform.XXT
    assert rv.events[0].payload["courseName"] == "概率论"
    assert detect_platform("知到 App 提醒") == Platform.ZHIDAO


# ---------------------------------------------------------------- 5. PersonaPlanner


def test_persona_planner_differs_between_student_and_business():
    src = Source(platform=Platform.DINGTALK, external_id="e1", excerpt="原文证据片段")
    hw = Item(
        id="itm_hw",
        kind=ItemKind.ASSIGNMENT,
        title="数据结构实验三",
        due_at=NOW + timedelta(hours=20),
        confidence=0.92,
        sources=[src],
    )
    admin = Item(
        id="itm_adm",
        kind=ItemKind.ADMIN,
        title="客户合同用章审批",
        due_at=NOW + timedelta(hours=20),
        confidence=0.92,
        sources=[src],
    )
    stale_export = Item(
        id="itm_exp",
        kind=ItemKind.ASSIGNMENT,
        title="智慧树章测试",
        due_at=NOW + timedelta(days=5),
        source_tier=SourceTier.EXPORT,
        data_as_of=NOW - timedelta(hours=60),
        confidence=0.90,
        sources=[Source(platform=Platform.ZHIDAO, external_id="z1", excerpt="章测试")],
    )

    student_plan = PersonaPlanner(PersonaMode.STUDENT).build_plan([hw, admin, stale_export], now=NOW)
    biz_plan = PersonaPlanner(PersonaMode.BUSINESS).build_plan([hw, admin, stale_export], now=NOW)

    # 学生模式下：ADMIN 进人工确认队列，ASSIGNMENT 在 72h 待办里优先
    assert [i.id for i in student_plan.needs_review] == ["itm_adm"]
    assert any(i.id == "itm_hw" for i in student_plan.due_soon_72h)
    assert len(student_plan.stale_warnings) == 1

    # 商务模式下：ADMIN 合同审批不拦截且优先级高于普通作业
    assert not biz_plan.needs_review
    assert biz_plan.due_soon_72h[0].id == "itm_adm"
    assert biz_plan.due_soon_72h[0].priority_score > biz_plan.due_soon_72h[1].priority_score


# ---------------------------------------------------------------- 6. QueryAgent + RBAC


def test_query_agent_rbac_and_citations():
    store = Store(":memory:")
    alice = Account(id="u_alice", display_name="Alice", role=Role.STUDENT)
    bob = Account(id="u_bob", display_name="Bob", role=Role.STUDENT)

    it_alice = Item(
        id="itm_a1",
        kind=ItemKind.ASSIGNMENT,
        title="数据结构实验三",
        summary_l1="提交 PDF，命名 学号_姓名_实验三.pdf",
        course_id="数据结构",
        owner_account_id="u_alice",
        due_at=NOW + timedelta(days=2),
        source_tier=SourceTier.EXPORT,
        data_as_of=NOW - timedelta(hours=10),
        confidence=0.92,
        sources=[
            Source(
                platform=Platform.XXT,
                external_id="x1",
                evidence_type=EvidenceType.EXPORT,
                fetched_at=NOW - timedelta(hours=10),
                url="https://xxt.test/1",
                excerpt="命名 学号_姓名_实验三.pdf",
            )
        ],
    )
    it_bob = Item(
        id="itm_b1",
        kind=ItemKind.ASSIGNMENT,
        title="Bob 的私人论文",
        owner_account_id="u_bob",
        due_at=NOW + timedelta(days=1),
        confidence=0.9,
        sources=[Source(platform=Platform.DINGTALK, external_id="d1", excerpt="私人")],
    )
    it_sensitive = Item(
        id="itm_s1",
        kind=ItemKind.NOTICE,
        title="数据结构期末成绩单",
        owner_account_id="u_alice",
        data_class=DataClass.SENSITIVE,
        confidence=0.9,
        sources=[Source(platform=Platform.XXT, external_id="x2", excerpt="成绩 95")],
    )

    for it in (it_alice, it_bob, it_sensitive):
        store.upsert_item(it)
        for s in it.sources:
            store.add_source(it.id, s)

    qa = QueryAgent(store, model_router=None)
    ans = asyncio.run(qa.ask("我这周在学习通还有哪些没交？", account=alice, now=NOW))

    assert ans.matched_item_ids == ["itm_a1"]
    assert "itm_b1" not in ans.matched_item_ids
    assert "itm_s1" not in ans.matched_item_ids  # 敏感成绩默认隔离
    assert len(ans.citations) == 1
    assert ans.citations[0].url == "https://xxt.test/1"
    assert any("滞后" in note for note in ans.coverage_notes)


# ---------------------------------------------------------------- 7. Full E2E AssistantPipeline


def test_assistant_pipeline_end_to_end_capture_dedup_conflict_and_ask():
    store = Store(":memory:")
    alice = Account(id="u_alice", display_name="Alice", role=Role.STUDENT)

    def mock_llm(ep, msgs, json_mode):
        user = msgs[-1].content
        if "碎片信息采集器" in msgs[0].content:
            return json.dumps(
                {
                    "items": [
                        {
                            "platform": "xxt",
                            "event_type": "assignment",
                            "title": "编译原理实验一",
                            "body": "学习通通知：编译原理实验一截止时间为 2026年9月6日 23:59，提交压缩包。",
                            "course_hint": "编译原理",
                        }
                    ]
                },
                ensure_ascii=False,
            )
        if "事务问答助手" in msgs[0].content:
            return "你有一项编译原理实验一存在时间冲突，请核对原文 [itm_merged]。"

        marker = "从 0 开始）：\n"
        body = user.split(marker, 1)[1].split("\n\n输出 JSON 模板", 1)[0]
        if "2026年9月6日 23:59" in body:
            sub = "2026年9月6日 23:59"
            due_iso = "2026-09-06T23:59:00+08:00"
        else:
            sub = "2026年9月3日 18:00"
            due_iso = "2026-09-03T18:00:00+08:00"
        idx = body.index(sub)
        return json.dumps(
            {
                "kind": "assignment",
                "title": "编译原理实验一",
                "summary_l1": f"提交编译原理实验一压缩包，截止 {sub}",
                "summary_l2": body,
                "due_at": due_iso,
                "due_expr_raw": sub,
                "course": "编译原理",
                "confidence": 0.93,
                "field_confidence": {"due_at": 0.95},
                "evidence": [
                    {"field": "due_at", "span": f"{idx}:{idx + len(sub)}", "excerpt": sub},
                    {"field": "course", "span": f"{body.index('编译原理')}:{body.index('编译原理') + 4}", "excerpt": "编译原理"},
                ],
            },
            ensure_ascii=False,
        )

    pipeline = AssistantPipeline(store, model_router=_dual_router(mock_llm), persona=PersonaMode.HYBRID)

    # 第 1 路：钉钉实时待办（截止 9月3日 18:00）
    ding_evt = RawEvent(
        platform=Platform.DINGTALK,
        event_type="assignment",
        external_id="dt_001",
        occurred_at=NOW,
        payload={
            "title": "编译原理实验一",
            "body": "钉钉群同步：编译原理实验一需在 2026年9月3日 18:00 前提交。",
            "courseName": "编译原理",
        },
    )
    r_ding = asyncio.run(pipeline.ingest_raw_events([ding_evt], owner_account_id=alice.id))
    assert r_ding.stats.new_items == 1

    # 第 2 路：用户转发的学习通通知（同课同名，但截止 9月6日 23:59 -> 相差 >24h 触发跨平台冲突）
    r_cap = asyncio.run(
        pipeline.capture_and_ingest(
            CaptureInput(
                text="转发学习通通知：编译原理实验一截止时间为 2026年9月6日 23:59，提交压缩包。",
                occurred_at=NOW,
            ),
            owner_account_id=alice.id,
        )
    )
    assert r_cap.ingest.stats.conflicts_detected == 1
    assert len(r_cap.ingest.review_tasks) == 1  # 自动进入人工确认队列

    # 规划视图应将该条放进 needs_review，而非普通待办
    plan = pipeline.plan(now=NOW, audience=alice)
    assert len(plan.needs_review) == 1
    assert plan.needs_review[0].status == ItemStatus.CONFLICT
    assert len(plan.needs_review[0].sources) == 2

    # 问答助手能查到该冲突事项并附带引用
    qa_res = asyncio.run(pipeline.ask("有没有冲突的事项？", account=alice, now=NOW))
    assert qa_res.used_llm is True
    assert len(qa_res.matched_item_ids) == 1
    assert len(qa_res.citations) == 1
