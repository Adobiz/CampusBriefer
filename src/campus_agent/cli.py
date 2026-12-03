"""campus-agent 命令行入口（个人 / 小团队统一事务助理 CLI）。

常用命令：
    python -m campus_agent capture "1. 学习通数据结构作业 2026-09-05 23:59前提交"
    python -m campus_agent capture --image shot.png --platform xxt
    python -m campus_agent plan --persona student|business|hybrid
    python -m campus_agent digest --kind morning|evening|weekly
    python -m campus_agent ask "我这周在学习通还有哪些没交？"
    python -m campus_agent import --file data/inbox/xxt.xlsx --mapping config/mappings/xxt_homework.toml
    python -m campus_agent review list|approve|reject
    python -m campus_agent done <item_id>
    python -m campus_agent health
    python -m campus_agent audit --limit 20
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Sequence

from .agents import (
    ActionPlan,
    AssistantPipeline,
    CaptureInput,
    PersonaMode,
)
from .config import AppConfig, ConfigError
from .connectors.dingtalk import DingTalkClient
from .delivery import digest as digest_mod
from .extract import TZ_CN, parse_datetime
from .imports.runner import ImportRunner
from .llm import ImageInput, ModelRouter
from .models import Account, Item, ItemStatus, Platform, Role, utcnow
from .orchestrator import (
    DigestScheduleConfig,
    DigestScheduler,
    DingTalkBotHandler,
    DingTalkSender,
    DingTalkStreamRunner,
    IncomingBotMessage,
)
from .store import Store


# ---------------------------------------------------------------- 公共辅助


def _default_config_path() -> Path:
    return Path("config/app.toml")


def _load_runtime(
    args: argparse.Namespace,
) -> tuple[AppConfig, Store, ModelRouter | None, PersonaMode]:
    cfg_path: Path | None = Path(args.config) if getattr(args, "config", None) else None
    if cfg_path is not None:
        cfg = AppConfig.load(cfg_path)
    elif _default_config_path().exists():
        cfg = AppConfig.load(_default_config_path())
    else:
        cfg = AppConfig(root=Path.cwd())

    db_path = Path(args.db) if getattr(args, "db", None) else cfg.db_path
    if str(db_path) != ":memory:":
        db_path.parent.mkdir(parents=True, exist_ok=True)

    persona_raw = getattr(args, "persona", None) or cfg.persona_mode or "hybrid"
    persona = PersonaMode(str(persona_raw).strip().lower())

    router: ModelRouter | None = None
    if not getattr(args, "offline", False) and cfg.llm:
        try:
            router = cfg.model_router()
        except ValueError:
            router = None

    store = Store(db_path)
    return cfg, store, router, persona


def _parse_now(raw: str | None) -> datetime:
    if not raw:
        return utcnow().astimezone(TZ_CN)
    dt = parse_datetime(raw)
    if dt is None:
        raise ValueError(f"无法解析时间：{raw}")
    return dt.astimezone(TZ_CN)


def _fmt_dt(dt: datetime | None) -> str:
    if dt is None:
        return "未注明截止时间"
    aware = dt.astimezone(TZ_CN) if dt.tzinfo else dt.replace(tzinfo=TZ_CN)
    return aware.strftime("%Y-%m-%d %H:%M")


def _print_json(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2, default=str))


def _item_brief_dict(it: Item) -> dict[str, Any]:
    return {
        "id": it.id,
        "kind": it.kind.value,
        "status": it.status.value,
        "title": it.title,
        "course_id": it.course_id,
        "due_at": _fmt_dt(it.due_at) if it.due_at else None,
        "priority_score": it.priority_score,
        "confidence": it.confidence,
        "requires_confirmation": it.requires_confirmation,
        "summary_l1": it.summary_l1,
        "platforms": [s.platform.value for s in it.sources],
        "urls": [s.url for s in it.sources if s.url],
    }


# ---------------------------------------------------------------- 子命令实现


def _cmd_capture(args: argparse.Namespace) -> int:
    _, store, router, persona = _load_runtime(args)
    try:
        text_parts: list[str] = []
        if args.file:
            text_parts.append(Path(args.file).read_text(encoding="utf-8"))
        if args.text:
            joined = " ".join(args.text)
            if joined.strip() == "-":
                text_parts.append(sys.stdin.read())
            else:
                text_parts.append(joined)
        text = "\n".join(p for p in text_parts if p.strip()).strip()

        images: list[ImageInput] = [ImageInput.from_file(p) for p in (args.image or [])]
        if not text and not images:
            print("错误：请提供文本内容、`--file` 或 `--image`。", file=sys.stderr)
            return 2

        platform_hint = Platform(args.platform) if args.platform else None
        now = _parse_now(args.now)

        pipeline = AssistantPipeline(store, model_router=router, persona=persona)
        report = asyncio.run(
            pipeline.capture_and_ingest(
                CaptureInput(
                    text=text,
                    images=images,
                    platform_hint=platform_hint,
                    actor=args.actor,
                    occurred_at=now,
                    source_url=args.url,
                ),
                owner_account_id=args.account,
            )
        )

        payload = {
            "detected_platform": report.capture.detected_platform.value,
            "data_class": report.capture.data_class.value,
            "used_llm": report.capture.used_llm,
            "used_vision": report.capture.used_vision,
            "events_captured": len(report.capture.events),
            "stats": report.ingest.stats.as_dict(),
            "skipped_noise": report.ingest.skipped_noise,
            "review_tasks_created": [t.id for t in report.ingest.review_tasks],
            "warnings": report.capture.warnings,
        }
        if args.json:
            _print_json(payload)
            return 0

        st = report.ingest.stats
        print(
            f"[捕获完成] 平台={report.capture.detected_platform.value} | "
            f"敏感级别={report.capture.data_class.value} | "
            f"拆出事件={len(report.capture.events)}"
        )
        print(
            f"  入库结果：新增 {st.new_items} / 合并 {st.updated_items} / "
            f"重复跳过 {st.duplicates} / 冲突 {st.conflicts_detected} / 噪音过滤 {report.ingest.skipped_noise}"
        )
        if report.ingest.review_tasks:
            print(f"  人工确认队列新增 {len(report.ingest.review_tasks)} 条：")
            for t in report.ingest.review_tasks:
                print(f"    - {t.id} (item={t.item_id}): {t.reason}")
        for w in report.capture.warnings:
            print(f"  [提示] {w}")
        return 0
    finally:
        store.close()


def _render_plan_text(plan: ActionPlan) -> str:
    lines = [plan.headline, f"生成时刻：{_fmt_dt(plan.generated_at)}", ""]

    def _add_group(title: str, items: list[Item]) -> None:
        if not items:
            return
        lines.append(f"## {title}（{len(items)}）")
        for it in items:
            plats = "/".join(sorted({s.platform.value for s in it.sources})) or "manual"
            course = f" [{it.course_id}]" if it.course_id else ""
            due = _fmt_dt(it.due_at)
            summary = it.summary_l1 or (it.body_raw[:60].replace("\n", " ") if it.body_raw else "")
            lines.append(
                f"  - [{it.id}] {it.title}{course} | 截止：{due} | 来源：{plats} | 分数：{it.priority_score:.2f}"
            )
            if summary and summary != it.title:
                lines.append(f"      要点：{summary}")
            if it.conflicts:
                c_vals = " vs ".join(f"{v.platform.value}:{v.value}" for c in it.conflicts for v in c.values)
                lines.append(f"      冲突：{c_vals}")
        lines.append("")

    _add_group("已逾期", plan.overdue)
    _add_group("今日截止", plan.due_today)
    _add_group("72 小时内", plan.due_soon_72h)
    _add_group("需人工确认 / 冲突", plan.needs_review)
    _add_group("稍后 / 无明确截止", plan.upcoming)
    _add_group("公告", plan.notices)

    if plan.stale_warnings:
        lines.append("## 数据时效预警")
        for w in plan.stale_warnings:
            lines.append(f"  ! {w}")
        lines.append("")

    return "\n".join(lines).rstrip()


def _cmd_plan(args: argparse.Namespace) -> int:
    _, store, router, persona = _load_runtime(args)
    try:
        now = _parse_now(args.now)
        account = store.get_account(args.account) if args.account else None
        pipeline = AssistantPipeline(store, model_router=router, persona=persona)
        plan = pipeline.plan(now=now, audience=account)

        if args.json:
            _print_json(
                {
                    "mode": plan.mode.value,
                    "generated_at": plan.generated_at.isoformat(),
                    "headline": plan.headline,
                    "overdue": [_item_brief_dict(i) for i in plan.overdue],
                    "due_today": [_item_brief_dict(i) for i in plan.due_today],
                    "due_soon_72h": [_item_brief_dict(i) for i in plan.due_soon_72h],
                    "needs_review": [_item_brief_dict(i) for i in plan.needs_review],
                    "upcoming": [_item_brief_dict(i) for i in plan.upcoming],
                    "notices": [_item_brief_dict(i) for i in plan.notices],
                    "stale_warnings": plan.stale_warnings,
                }
            )
            return 0

        print(_render_plan_text(plan))
        return 0
    finally:
        store.close()


def _cmd_digest(args: argparse.Namespace) -> int:
    _, store, _, _ = _load_runtime(args)
    try:
        now = _parse_now(args.now)
        items = store.list_items()
        sources_by_item = {it.id: list(it.sources) for it in items}

        if args.kind == "morning":
            env = digest_mod.build_morning_digest(items, sources_by_item, now)
        elif args.kind == "evening":
            env = digest_mod.build_evening_digest(items, sources_by_item, now)
        else:
            env = digest_mod.build_weekly_digest(items, sources_by_item, now)

        if args.json:
            _print_json(env.model_dump(mode="json"))
        else:
            print(digest_mod.to_markdown(env))
        return 0
    finally:
        store.close()


def _cmd_ask(args: argparse.Namespace) -> int:
    _, store, router, persona = _load_runtime(args)
    try:
        question = " ".join(args.question).strip()
        if not question:
            print("错误：请输入要查询的问题。", file=sys.stderr)
            return 2

        now = _parse_now(args.now)
        account = store.get_account(args.account) if args.account else None
        if account is None and args.account:
            account = Account(id=args.account, display_name=args.account, role=Role(args.role))

        pipeline = AssistantPipeline(store, model_router=router, persona=persona)
        ans = asyncio.run(
            pipeline.ask(
                question,
                account=account,
                now=now,
                allow_sensitive=bool(args.allow_sensitive),
            )
        )

        if args.json:
            _print_json(
                {
                    "question": ans.question,
                    "answer": ans.answer,
                    "used_llm": ans.used_llm,
                    "endpoint_used": ans.endpoint_used,
                    "matched_item_ids": ans.matched_item_ids,
                    "citations": [
                        {
                            "item_id": c.item_id,
                            "title": c.title,
                            "platform": c.platform.value,
                            "url": c.url,
                            "excerpt": c.excerpt,
                            "due_at": c.due_at.isoformat() if c.due_at else None,
                            "data_as_of": c.data_as_of.isoformat() if c.data_as_of else None,
                        }
                        for c in ans.citations
                    ],
                    "coverage_notes": ans.coverage_notes,
                }
            )
            return 0

        print(ans.answer)
        if ans.citations:
            print("\n引用来源：")
            for idx, c in enumerate(ans.citations, 1):
                url_part = f" | 链接：{c.url}" if c.url else ""
                due_part = f" | 截止：{_fmt_dt(c.due_at)}" if c.due_at else ""
                print(f"  [{idx}] {c.item_id} · {c.title}（{c.platform.value}{due_part}{url_part}）")
        return 0
    finally:
        store.close()


def _cmd_import(args: argparse.Namespace) -> int:
    _, store, _, _ = _load_runtime(args)
    try:
        runner = ImportRunner()
        try:
            result = asyncio.run(
                runner.run(
                    store,
                    mapping_path=Path(args.mapping),
                    file_path=Path(args.file),
                    dry_run=bool(args.dry_run),
                    exporter=args.exporter,
                )
            )
        except ModuleNotFoundError as exc:
            if "openpyxl" in str(exc):
                print(
                    "错误：导入 .xlsx 需要安装 openpyxl（请运行 `uv pip install openpyxl`），或先将表格另存为 CSV 导入。",
                    file=sys.stderr,
                )
                return 2
            raise

        if args.json:
            _print_json(result.as_dict())
            return 0

        mode_tag = " [DRY-RUN]" if result.dry_run else ""
        print(
            f"[导入完成{mode_tag}] run={result.import_run_id} | 读取 {result.rows_read} 行 | "
            f"新增 {result.items_created} / 更新 {result.items_updated} / 重复跳过 {result.skipped_duplicates}"
        )
        for w in result.warnings:
            print(f"  [提示] {w}")
        return 0
    finally:
        store.close()


def _find_review_task(store: Store, target: str) -> dict[str, Any] | None:
    for task in store.list_review_tasks():
        if task["id"] == target or task["item_id"] == target:
            return task
    return None


def _cmd_review(args: argparse.Namespace) -> int:
    _, store, _, _ = _load_runtime(args)
    try:
        action = args.review_action
        if action == "list":
            tasks = store.list_review_tasks(state=None if args.all else "pending")
            if args.json:
                _print_json(tasks)
                return 0
            if not tasks:
                print("人工确认队列为空。")
                return 0
            print(f"人工确认队列（共 {len(tasks)} 条）：")
            for t in tasks:
                item = store.get_item(t["item_id"])
                title = item.title if item else "（事务不存在）"
                print(f"  - [{t['id']}] state={t['state']} | item={t['item_id']} ({title})")
                print(f"      原因：{t['reason']}")
                if item and item.conflicts:
                    for c in item.conflicts:
                        vals = " vs ".join(f"{v.platform.value}={v.value}" for v in c.values)
                        print(f"      冲突({c.field})：{vals}")
            return 0

        task = _find_review_task(store, args.target)
        if task is None:
            print(f"错误：未找到复核任务或事务 {args.target}", file=sys.stderr)
            return 1

        new_state = "approved" if action == "approve" else "rejected"
        store.decide_review_task(task["id"], new_state, reviewer_account_id=args.reviewer)
        item = store.get_item(task["item_id"])
        if item is not None:
            if action == "approve":
                item.requires_confirmation = False
                if args.resolve_due:
                    dt = parse_datetime(args.resolve_due)
                    if dt is None:
                        print(f"错误：无法解析 --resolve-due 时间 {args.resolve_due}", file=sys.stderr)
                        return 2
                    item.due_at = dt
                if item.status == ItemStatus.CONFLICT:
                    item.status = ItemStatus.OPEN
                    item.conflicts = []
                if item.confidence < 0.85:
                    item.confidence = 0.85
            else:
                item.status = ItemStatus.CANCELLED
            item.last_updated_at = utcnow()
            store.upsert_item(item)

        store.audit(
            "review_decision",
            "review_task",
            task["id"],
            actor_account_id=args.reviewer,
            detail={"item_id": task["item_id"], "state": new_state, "resolve_due": args.resolve_due},
        )

        if args.json:
            _print_json({"task_id": task["id"], "item_id": task["item_id"], "state": new_state})
        else:
            print(f"已裁决复核任务 {task['id']}（item={task['item_id']}）-> {new_state}")
        return 0
    finally:
        store.close()


def _cmd_done(args: argparse.Namespace) -> int:
    _, store, _, _ = _load_runtime(args)
    try:
        item = store.get_item(args.item_id)
        if item is None:
            print(f"错误：未找到事务 {args.item_id}", file=sys.stderr)
            return 1
        item.status = ItemStatus.DONE
        item.last_updated_at = utcnow()
        store.upsert_item(item)
        store.audit("mark_done", "item", item.id, detail={"title": item.title})
        if args.json:
            _print_json({"id": item.id, "status": item.status.value})
        else:
            print(f"已完成事务：{item.id} · {item.title}")
        return 0
    finally:
        store.close()


def _cmd_health(args: argparse.Namespace) -> int:
    cfg, store, router, persona = _load_runtime(args)
    try:
        items = store.list_items()
        pending_reviews = store.list_review_tasks(state="pending")
        endpoints_info = []
        if router is not None:
            for ep in router.endpoints.values():
                key_ok = ep.is_local or bool(ep.resolve_api_key())
                endpoints_info.append(
                    {
                        "name": ep.name,
                        "provider": ep.provider.value,
                        "model": ep.model,
                        "is_local": ep.is_local,
                        "supports_vision": ep.supports_vision,
                        "credential_ready": key_ok,
                    }
                )

        by_status: dict[str, int] = {}
        for it in items:
            by_status[it.status.value] = by_status.get(it.status.value, 0) + 1

        report = {
            "config_path": str(cfg.source_path) if cfg.source_path else "(默认内置配置)",
            "db_path": str(args.db or cfg.db_path),
            "persona_mode": persona.value,
            "events_total": store.count_events(),
            "items_total": len(items),
            "items_by_status": by_status,
            "pending_reviews": len(pending_reviews),
            "llm_endpoints": endpoints_info,
            "missing_secrets": cfg.missing_secrets(),
        }
        if args.json:
            _print_json(report)
            return 0

        print(f"campus-agent 健康检查 | 模式：{persona.value}")
        print(f"  配置：{report['config_path']}")
        print(f"  数据库：{report['db_path']}")
        print(
            f"  数据量：原始事件 {report['events_total']} | 事务 {report['items_total']} "
            f"({by_status or '空'}) | 待复核 {report['pending_reviews']}"
        )
        if endpoints_info:
            print("  模型端点：")
            for ep in endpoints_info:
                loc = "本地" if ep["is_local"] else "云端"
                cred = "就绪" if ep["credential_ready"] else "缺少API Key"
                vis = " 支持视觉" if ep["supports_vision"] else ""
                print(f"    - {ep['name']} [{loc}/{ep['provider']}] {ep['model']} ({cred}{vis})")
        else:
            print("  模型端点：未配置（当前运行在纯确定性离线模式）")
        if report["missing_secrets"]:
            print("  缺失密钥提示：" + "；".join(report["missing_secrets"]))
        return 0
    finally:
        store.close()


def _cmd_audit(args: argparse.Namespace) -> int:
    _, store, _, _ = _load_runtime(args)
    try:
        rows = store.list_audit(limit=args.limit)
        if args.json:
            _print_json(rows)
            return 0
        if not rows:
            print("暂无审计记录。")
            return 0
        for row in rows:
            print(
                f"{row['at']} | action={row['action']} | {row['target_type']}:{row['target_id']} | {row.get('detail_json') or ''}"
            )
        return 0
    finally:
        store.close()


def _cmd_bot(args: argparse.Namespace) -> int:
    cfg, store, router, persona = _load_runtime(args)
    try:
        dt_table = cfg.dingtalk_table or {}
        allowed = dt_table.get("allowed_staff_ids") or None
        push_users = [str(u) for u in (dt_table.get("push_user_ids") or []) if str(u).strip()]

        pipeline = AssistantPipeline(store, model_router=router, persona=persona)
        bot_handler = DingTalkBotHandler(
            store,
            pipeline,
            allowed_staff_ids=set(allowed) if allowed else None,
        )

        action = args.bot_action

        if action == "simulate":
            now = _parse_now(args.now)
            images = [ImageInput.from_file(p) for p in (args.image or [])]
            if args.interactive:
                print(
                    f"[钉钉单聊模拟器] 当前模式={persona.value}，发送人={args.sender}。"
                    "输入消息回车体验，输入 quit/exit 退出。"
                )
                while True:
                    try:
                        line = input("\n你 > ").strip()
                    except (EOFError, KeyboardInterrupt):
                        print("\n已退出模拟。")
                        return 0
                    if line.lower() in {"quit", "exit", "/quit"}:
                        return 0
                    if not line:
                        continue
                    reply = asyncio.run(
                        bot_handler.handle(
                            IncomingBotMessage(
                                sender_staff_id=args.sender,
                                sender_nick=args.nick,
                                text=line,
                                received_at=now,
                            )
                        )
                    )
                    print(f"\n🤖 [{reply.title}]\n{reply.markdown}")
            else:
                text = " ".join(args.text or []).strip()
                if text == "-":
                    text = sys.stdin.read().strip()
                if not text and not images:
                    print("错误：请提供模拟消息文本、`--image` 或使用 `--interactive`。", file=sys.stderr)
                    return 2
                reply = asyncio.run(
                    bot_handler.handle(
                        IncomingBotMessage(
                            sender_staff_id=args.sender,
                            sender_nick=args.nick,
                            text=text,
                            images=images,
                            received_at=now,
                        )
                    )
                )
                if args.json:
                    _print_json({"title": reply.title, "intent": reply.intent, "markdown": reply.markdown})
                else:
                    print(f"[{reply.title}]\n{reply.markdown}")
                return 0

        if action == "push-digest":
            dt_cfg = cfg.dingtalk_config()
            targets = [args.to] if args.to else (push_users or bot_handler.known_dingtalk_staff_ids())
            if not targets:
                print(
                    "错误：未指定接收人。请传 `--to <钉钉staffId>`，或在 config/app.toml 配置 `[dingtalk].push_user_ids`。",
                    file=sys.stderr,
                )
                return 2
            now = _parse_now(args.now)

            async def _push() -> bool:
                async with DingTalkClient(dt_cfg) as dt_client:
                    sender = DingTalkSender(dt_client, store=store, channel="oto", default_user_ids=targets)
                    scheduler = DigestScheduler(store, sender, bot_handler=bot_handler, push_user_ids=targets)
                    return await scheduler.push_digest(args.kind, now=now, user_ids=targets)

            ok = asyncio.run(_push())
            if args.json:
                _print_json({"ok": ok, "kind": args.kind, "targets": targets})
            else:
                print(f"{'推送成功' if ok else '推送失败'}：kind={args.kind} -> {', '.join(targets)}")
            return 0 if ok else 1

        if action == "serve":
            dt_cfg = cfg.dingtalk_config()
            sched_cfg = DigestScheduleConfig(
                morning_hm=str(dt_table.get("morning_hm") or "07:30"),
                evening_hm=str(dt_table.get("evening_hm") or "20:30"),
                weekly_hm=str(dt_table.get("weekly_hm") or "08:00"),
            )

            async def _serve() -> None:
                async with DingTalkClient(dt_cfg) as dt_client:
                    sender = DingTalkSender(dt_client, store=store, channel="oto", default_user_ids=push_users)
                    scheduler = DigestScheduler(
                        store,
                        sender,
                        bot_handler=bot_handler,
                        push_user_ids=push_users,
                        config=sched_cfg,
                    )
                    runner = DingTalkStreamRunner(dt_client, bot_handler, scheduler=scheduler)
                    print(
                        f"campus-agent 手机钉钉单聊机器人启动中（Stream 长连接，无需公网 IP）...\n"
                        f"  角色模式：{persona.value} | 定时简报：{'开启' if not args.no_scheduler else '关闭'}"
                        f"（早 {sched_cfg.morning_hm} / 晚 {sched_cfg.evening_hm}）"
                    )
                    await runner.run_forever(enable_scheduler=not args.no_scheduler)

            try:
                asyncio.run(_serve())
            except KeyboardInterrupt:
                print("\n已停止钉钉机器人服务。")
            except RuntimeError as exc:
                print(f"错误：{exc}", file=sys.stderr)
                return 2
            return 0

        return 2
    finally:
        store.close()


# ---------------------------------------------------------------- 参数解析


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="campus-agent",
        description="校园与商务统一事务管理 Agent CLI（钉钉 / 学习通 / 智慧树 / 云班课）",
    )
    parser.add_argument("--config", help="配置文件路径（默认 config/app.toml）")
    parser.add_argument("--db", help="覆写 SQLite 数据库路径")
    parser.add_argument("--persona", choices=["student", "business", "hybrid"], help="覆写角色模式")
    parser.add_argument("--offline", action="store_true", help="强制离线模式（不调用 LLM）")
    parser.add_argument("--json", action="store_true", help="输出 JSON 格式")

    sub = parser.add_subparsers(dest="command", required=True)

    # capture
    p_cap = sub.add_parser("capture", help="补盲采集转发的群聊文本、公告或平台截图")
    p_cap.add_argument("text", nargs="*", help="消息文本（传 '-' 从标准输入读取）")
    p_cap.add_argument("--file", help="从文本文件读取内容")
    p_cap.add_argument("--image", action="append", help="附带截图路径（可多次传入）")
    p_cap.add_argument("--platform", choices=[p.value for p in Platform], help="显式指定来源平台")
    p_cap.add_argument("--url", help="原文链接")
    p_cap.add_argument("--actor", help="发送人")
    p_cap.add_argument("--account", help="归属账号 ID")
    p_cap.add_argument("--now", help="指定消息发布时刻（ISO 8601）")
    p_cap.set_defaults(func=_cmd_capture)

    # plan
    p_plan = sub.add_parser("plan", help="生成当前角色（学生/商务/双轨）的统一行动视图")
    p_plan.add_argument("--account", help="按指定账号过滤/计算相关度")
    p_plan.add_argument("--now", help="指定当前时间（ISO 8601）")
    p_plan.set_defaults(func=_cmd_plan)

    # digest
    p_dig = sub.add_parser("digest", help="生成早报 / 晚报 / 周报简报")
    p_dig.add_argument("--kind", choices=["morning", "evening", "weekly"], default="morning")
    p_dig.add_argument("--now", help="指定当前时间（ISO 8601）")
    p_dig.set_defaults(func=_cmd_digest)

    # ask / query
    p_ask = sub.add_parser("ask", aliases=["query"], help="自然语言查询统一事务库（带引用溯源）")
    p_ask.add_argument("question", nargs="+", help="提问内容")
    p_ask.add_argument("--account", help="提问者账号 ID")
    p_ask.add_argument("--role", choices=[r.value for r in Role], default="student", help="临时账号角色")
    p_ask.add_argument("--allow-sensitive", action="store_true", help="显式允许查询本人敏感条目")
    p_ask.add_argument("--now", help="指定当前时间（ISO 8601）")
    p_ask.set_defaults(func=_cmd_ask)

    # import
    p_imp = sub.add_parser("import", help="导入学习通/智慧树/云班课导出的 Excel 或 CSV 文件")
    p_imp.add_argument("--file", required=True, help="导出文件路径")
    p_imp.add_argument("--mapping", required=True, help="字段映射 TOML 路径")
    p_imp.add_argument("--dry-run", action="store_true", help="仅预演，不落库")
    p_imp.add_argument("--exporter", help="导出操作人标识")
    p_imp.set_defaults(func=_cmd_import)

    # review
    p_rev = sub.add_parser("review", help="查看或裁决人工确认队列")
    p_rev.add_argument("review_action", choices=["list", "approve", "reject"], help="队列操作")
    p_rev.add_argument("target", nargs="?", help="复核任务 ID 或事务 ID（approve/reject 必填）")
    p_rev.add_argument("--all", action="store_true", help="list 时包含已裁决任务")
    p_rev.add_argument("--resolve-due", help="approve 冲突时指定裁决后的截止时间（ISO 8601）")
    p_rev.add_argument("--reviewer", default="cli_user", help="裁决人标识")
    p_rev.set_defaults(func=_cmd_review)

    # done
    p_done = sub.add_parser("done", help="将指定事务标记为已完成")
    p_done.add_argument("item_id", help="事务 ID")
    p_done.set_defaults(func=_cmd_done)

    # health
    p_health = sub.add_parser("health", help="查看配置、模型端点、数据库与待复核健康状态")
    p_health.set_defaults(func=_cmd_health)

    # audit
    p_audit = sub.add_parser("audit", help="查看不可篡改的审计日志")
    p_audit.add_argument("--limit", type=int, default=20, help="返回条数")
    p_audit.set_defaults(func=_cmd_audit)

    # bot (手机钉钉单聊机器人)
    p_bot = sub.add_parser("bot", help="手机钉钉单聊机器人（Stream 长连接启动 / 本地模拟 / 主动推简报）")
    bot_sub = p_bot.add_subparsers(dest="bot_action", required=True)

    p_bot_serve = bot_sub.add_parser("serve", help="启动钉钉 Stream 长连接单聊机器人（含定时早晚报）")
    p_bot_serve.add_argument("--no-scheduler", action="store_true", help="仅监听对话，不启用定时早晚报推送")
    p_bot_serve.set_defaults(func=_cmd_bot)

    p_bot_sim = bot_sub.add_parser("simulate", help="在本地终端模拟手机钉钉单聊对话与转发截图")
    p_bot_sim.add_argument("text", nargs="*", help="模拟发送的消息内容")
    p_bot_sim.add_argument("--interactive", "-i", action="store_true", help="进入交互式单聊模拟模式")
    p_bot_sim.add_argument("--image", action="append", help="模拟发送截图文件路径")
    p_bot_sim.add_argument("--sender", default="local_staff", help="模拟钉钉 senderStaffId")
    p_bot_sim.add_argument("--nick", default="测试用户", help="模拟钉钉昵称")
    p_bot_sim.add_argument("--now", help="指定当前时间（ISO 8601）")
    p_bot_sim.set_defaults(func=_cmd_bot)

    p_bot_push = bot_sub.add_parser("push-digest", help="立即向手机钉钉单聊主动推送一份早报/晚报/周报")
    p_bot_push.add_argument("--kind", choices=["morning", "evening", "weekly"], default="morning")
    p_bot_push.add_argument("--to", help="目标用户钉钉 staffId（不传则使用配置或最近互动用户）")
    p_bot_push.add_argument("--now", help="指定当前时间（ISO 8601）")
    p_bot_push.set_defaults(func=_cmd_bot)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "review" and args.review_action in {"approve", "reject"} and not args.target:
        parser.error(f"review {args.review_action} 需要提供任务 ID 或事务 ID")
    try:
        return int(args.func(args))
    except (ConfigError, ValueError, FileNotFoundError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
