from openkitsune.core import inflight_turn


def test_marker_is_reported_once_and_archived(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(inflight_turn, "_MARKER_DIR", tmp_path)

    inflight_turn.mark_turn_started(
        conversation_id="conv:1",
        session_type="desktop",
        model="m",
    )
    marker = tmp_path / "conv_1.json"
    assert marker.exists()

    # 残留标记 = 上一进程在轮次中途死亡；首次扫描必须报警并归档。
    assert inflight_turn.report_stale_turns() == 1
    assert not marker.exists()
    assert any(p.name.startswith("conv_1.stale-") for p in tmp_path.iterdir())

    # 归档文件不能被重复报警（每次启动都会扫描一次）。
    assert inflight_turn.report_stale_turns() == 0

    # 正常收尾清除不应抛异常（标记可能已被归档）。
    inflight_turn.clear_turn_marker("conv:1")
