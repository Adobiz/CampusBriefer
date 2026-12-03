"""测试 CLI（campus_agent.cli）：capture / plan / digest / ask / import(CSV) / review / done / health / audit。"""

from __future__ import annotations

import json
from pathlib import Path

from campus_agent.cli import main


def _run_cli(capsys, argv: list[str]) -> tuple[int, str, str]:
    code = main(argv)
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_cli_capture_plan_ask_done_health_audit_flow(tmp_path, capsys):
    db = str(tmp_path / "cli_test.db")
    now = "2026-09-01T10:00:00+08:00"

    # 1) capture 复合消息（学习通 + 智慧树 + 钉钉审批）
    msg = (
        "1. 学习通《数据结构》实验三 2026年9月2日 23:59前提交\n"
        "2. 智慧树《创业基础》第4章测试 2026-09-04 18:00截止\n"
        "3. 钉钉 OA审批：Q3差旅报销单 2026-09-01 18:00前签字确认"
    )
    code, out, err = _run_cli(
        capsys,
        ["--db", db, "--offline", "--json", "capture", "--now", now, msg],
    )
    assert code == 0, err
    cap_data = json.loads(out)
    assert cap_data["events_captured"] == 3
    assert cap_data["stats"]["new_items"] == 3

    # 重复捕获幂等
    code, out, _ = _run_cli(
        capsys,
        ["--db", db, "--offline", "--json", "capture", "--now", now, msg],
    )
    assert code == 0
    assert json.loads(out)["stats"]["duplicates"] == 3

    # 2) plan（商务模式 vs 学生模式）
    code, out_biz, _ = _run_cli(
        capsys,
        ["--db", db, "--offline", "--persona", "business", "--json", "plan", "--now", now],
    )
    assert code == 0
    biz_plan = json.loads(out_biz)
    assert biz_plan["mode"] == "business"
    assert len(biz_plan["due_today"]) == 1  # 钉钉审批在今日截止
    assert len(biz_plan["due_soon_72h"]) == 1  # 学习通实验三在 72h 内
    first_item_id = biz_plan["due_today"][0]["id"]

    # 3) ask 自然语言查询学习通本周未交（单平台 + 多平台联合查询）
    code, out_ask, _ = _run_cli(
        capsys,
        ["--db", db, "--offline", "--json", "ask", "--now", now, "我这周在学习通还有哪些没交？"],
    )
    assert code == 0
    ask_data = json.loads(out_ask)
    assert len(ask_data["matched_item_ids"]) == 1
    assert ask_data["citations"][0]["platform"] == "xxt"

    code, out_multi, _ = _run_cli(
        capsys,
        ["--db", db, "--offline", "--json", "ask", "--now", now, "我这周在学习通和智慧树还有哪些没交？"],
    )
    assert code == 0
    multi_data = json.loads(out_multi)
    assert len(multi_data["matched_item_ids"]) == 2
    assert {c["platform"] for c in multi_data["citations"]} == {"xxt", "zhidao"}

    # 4) digest 早报
    code, out_dig, _ = _run_cli(
        capsys,
        ["--db", db, "--offline", "digest", "--kind", "morning", "--now", now],
    )
    assert code == 0
    assert "早报" in out_dig

    # 5) done 标记完成
    code, out_done, _ = _run_cli(
        capsys,
        ["--db", db, "--offline", "--json", "done", first_item_id],
    )
    assert code == 0
    assert json.loads(out_done)["status"] == "done"

    # 6) health & audit
    code, out_health, _ = _run_cli(
        capsys,
        ["--db", db, "--offline", "--json", "health"],
    )
    assert code == 0
    health = json.loads(out_health)
    assert health["items_total"] == 3
    assert health["items_by_status"]["done"] == 1

    code, out_audit, _ = _run_cli(
        capsys,
        ["--db", db, "--offline", "--json", "audit", "--limit", "10"],
    )
    assert code == 0
    assert len(json.loads(out_audit)) >= 4


def test_cli_review_approve_and_csv_import(tmp_path, capsys):
    db = str(tmp_path / "cli_review.db")
    now = "2026-09-01T10:00:00+08:00"

    # 写入一个没有截止日期的低置信事务，触发进入人工复核队列
    code, out, _ = _run_cli(
        capsys,
        ["--db", db, "--offline", "--json", "capture", "--now", now, "班群通知：请留意下周调课安排"],
    )
    assert code == 0
    cap_data = json.loads(out)
    assert len(cap_data["review_tasks_created"]) == 1
    task_id = cap_data["review_tasks_created"][0]

    # review list
    code, out_list, _ = _run_cli(capsys, ["--db", db, "--offline", "--json", "review", "list"])
    assert code == 0
    tasks = json.loads(out_list)
    assert len(tasks) == 1 and tasks[0]["id"] == task_id

    # review approve + 补填截止时间
    code, out_app, _ = _run_cli(
        capsys,
        [
            "--db",
            db,
            "--offline",
            "--json",
            "review",
            "approve",
            task_id,
            "--resolve-due",
            "2026-09-08 18:00",
        ],
    )
    assert code == 0
    assert json.loads(out_app)["state"] == "approved"

    # 再次 review list 应为空
    code, out_empty, _ = _run_cli(capsys, ["--db", db, "--offline", "--json", "review", "list"])
    assert code == 0
    assert json.loads(out_empty) == []

    # 测试 CSV 批量导入（不依赖 openpyxl）
    csv_file = tmp_path / "xxt_hw.csv"
    csv_file.write_text(
        "课程名称,作业名称,截止时间,状态,学期\n"
        "操作系统,第1章进程调度作业,2026-09-10 23:59,未提交,2026秋\n",
        encoding="utf-8",
    )
    mapping = Path(__file__).resolve().parents[1] / "config" / "mappings" / "xxt_homework.example.toml"
    code, out_imp, err_imp = _run_cli(
        capsys,
        ["--db", db, "--offline", "--json", "import", "--file", str(csv_file), "--mapping", str(mapping)],
    )
    assert code == 0, err_imp
    imp = json.loads(out_imp)
    assert imp["rows_read"] == 1
    assert imp["items_created"] == 1
