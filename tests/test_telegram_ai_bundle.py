import pytest
from unittest.mock import AsyncMock, MagicMock
from app.telegram_notifier import (
    split_text_into_chunks,
    build_property_detail_view,
    send_ai_discussion_bundle,
)
from app.database import ensure_seeded, load_all_properties


def test_split_text_into_chunks_short():
    short_text = "이것은 짧은 텍스트입니다."
    chunks = split_text_into_chunks(short_text, max_chunk_size=100)
    assert len(chunks) == 1
    assert chunks[0] == short_text


def test_split_text_into_chunks_long():
    paragraphs = [f"## 섹션 {i}\n" + ("가나다라마바사 " * 50) for i in range(20)]
    long_text = "\n\n".join(paragraphs)
    assert len(long_text) > 5000

    chunks = split_text_into_chunks(long_text, max_chunk_size=1500)
    assert len(chunks) > 1
    for chunk in chunks:
        assert len(chunk) <= 1500
        assert chunk.strip() != ""



def test_build_property_detail_view_aitext_no_truncation_notice():
    ensure_seeded()
    props = load_all_properties()
    assert len(props) > 0
    sample_case = props[0].case_no

    text, kb = build_property_detail_view(sample_case, tab="aitext")
    # 기존에 문제되던 "(이하 생략)"이 없어야 함
    assert "(이하 생략)" not in text
    assert "이하생략" not in text
    # 텔레그램 메시지 제한(4096자)을 넘지 않아야 함
    assert len(text) < 4096
    assert "<pre>" in text
    assert "</pre>" in text


@pytest.mark.asyncio
async def test_send_ai_discussion_bundle_mock():
    ensure_seeded()
    props = load_all_properties()
    assert len(props) > 0
    sample_case = props[0].case_no

    mock_client = AsyncMock()
    mock_post_resp = MagicMock()
    mock_post_resp.status_code = 200
    mock_post_resp.json.return_value = {"ok": True, "result": {"message_id": 999}}
    mock_client.post.return_value = mock_post_resp

    success = await send_ai_discussion_bundle(
        client=mock_client,
        token="MOCK_TOKEN",
        chat_id=12345678,
        case_no=sample_case,
    )

    assert success is True
    # sendMessage와 sendDocument가 모두 호출되었는지 확인
    call_urls = [call.args[0] for call in mock_client.post.call_args_list]
    assert any("sendMessage" in url for url in call_urls)
    assert any("sendDocument" in url for url in call_urls)

    # sendDocument 호출 인자 검증
    doc_call = next(c for c in mock_client.post.call_args_list if "sendDocument" in c.args[0])
    files = doc_call.kwargs.get("files")
    assert files is not None
    assert "document" in files
    filename, file_bytes, mime = files["document"]
    assert filename.endswith("_AI토론상세.md")
    assert len(file_bytes) > 0
    assert "text/markdown" in mime
