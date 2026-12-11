"""P1-19 / R3-10 回归测试（由 scripts/review/repro_privacy.py 改写，含 L1 入库脱敏与 90 天保留期清理）。"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from app.config import load_config
from app.memory.db import DatabaseManager
from app.memory.store import SessionStore, detect_privacy_violation, redact_privacy


@pytest.mark.parametrize(
    ("case_name", "sample", "should_hit", "expected_placeholder"),
    [
        ("手机号带国家码", "我手机 +8613812345678", True, "[手机号]"),
        ("手机号空格分段", "电话 138 1234 5678", True, "[手机号]"),
        ("银行卡4位一组", "卡号 6222 0212 3456 7890 123", True, "[银行卡]"),
        ("身份证空格分段", "身份证 110101 19900101 1234", True, "[身份证]"),
        ("门牌简写", "我住阳光小区5-2-301", True, "[门牌]"),
        ("门牌含号院", "建国路88号院3号楼2单元501", True, "[门牌]"),
        ("中文数字薪资", "我月薪两万五", True, "[金额]"),
        ("存款口语", "我存了20多万", True, "[金额]"),
        ("验证码纯数字", "验证码 384920", True, "[验证码]"),
        ("正常城市", "小美住在示例城区", False, ""),
    ],
)
def test_p1_19_repro_privacy_all_samples(
    case_name: str, sample: str, should_hit: bool, expected_placeholder: str
):
    hit = detect_privacy_violation(sample)
    if should_hit:
        assert hit is not None, f"{case_name} 应命中隐私过滤: {sample}"
        redacted = redact_privacy(sample)
        assert expected_placeholder in redacted
        assert detect_privacy_violation(redacted) is None
    else:
        assert hit is None, f"{case_name} 不应误判: {sample} -> {hit}"
        assert redact_privacy(sample) == sample


async def test_p1_19_l1_redaction_before_insert_and_90_day_retention_cleanup(tmp_path: Path):
    cfg = load_config(root_dir=Path(__file__).resolve().parents[2])
    cfg.data_root = tmp_path / "privacy_l1"
    dbm = DatabaseManager(cfg)
    try:
        await dbm.initialize_all()
        store = SessionStore(await dbm.get_session_db("couple"))
        now = time.time()

        # 1. 入库即脱敏：手机号、验证码、门牌号、薪资均不留明文在 SQLite messages 表中
        seq1 = await store.append_message(
            msg_id="p1",
            sender_id="wx_a",
            sender_name="小美",
            role="user",
            msg_type="text",
            content="我手机 +8613812345678 验证码 384920 住阳光小区5-2-301 月薪两万五",
            quote_summary="原消息含 138 1234 5678",
            created_at=now - 95 * 86400,  # 95 天前
        )
        seq2 = await store.append_message(
            msg_id="p2",
            sender_id="wx_a",
            sender_name="小美",
            role="user",
            msg_type="text",
            content="95天前但尚未提炼的消息",
            created_at=now - 95 * 86400,
        )
        seq3 = await store.append_message(
            msg_id="p3",
            sender_id="wx_a",
            sender_name="小美",
            role="user",
            msg_type="text",
            content="10天前已提炼的消息",
            created_at=now - 10 * 86400,
        )

        recent = await store.get_recent_messages(limit=10)
        m1 = [m for m in recent if m.seq_id == seq1][0]
        assert "13812345678" not in m1.content
        assert "384920" not in m1.content
        assert "5-2-301" not in m1.content
        assert "两万五" not in m1.content
        assert "[手机号]" in m1.content
        assert "[验证码]" in m1.content
        assert "[门牌]" in m1.content
        assert "[金额]" in m1.content
        assert m1.quote_summary is not None and "[手机号]" in m1.quote_summary

        # 2. 90 天保留期清理：只删 >90 天且 is_extracted=1 的消息（seq1），保留未提炼（seq2）与 90 天内（seq3）
        await store.mark_messages_extracted([seq1, seq3])
        deleted = await store.delete_expired_extracted_messages(retention_days=90, now_ts=now)
        assert deleted == 1

        remaining_ids = [m.seq_id for m in await store.get_recent_messages(limit=10)]
        assert seq1 not in remaining_ids
        assert seq2 in remaining_ids
        assert seq3 in remaining_ids
    finally:
        await dbm.close_all()
