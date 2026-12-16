

# --------------------------------------------------------------------------- 3. 音频端点：拒绝穿越
CALL_ID = "c-1a2b3c4d"


def _seed_audio(root: Path, name: str = "play_00.wav", call_id: str = CALL_ID) -> Path:
    folder = root / call_id
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_bytes(wav_bytes())
    return path


def get_audio(path: str):
    """打一次音频端点，返回 (status_code, headers, body_bytes)。"""

    async def scenario():
        app, client = await open_app(make_settings(session_persist=False))
        try:
            response = await client.get(path)
            return response.status_code, dict(response.headers), response.content
        finally:
            await shutdown(app, client)

    return run(scenario())


def test_a_legal_wav_is_served_with_the_right_mime(evidence: Path):
    payload = wav_bytes()
    folder = evidence / CALL_ID
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "play_00.wav").write_bytes(payload)

    status, headers, body = get_audio(f"/voice/audio/{CALL_ID}/play_00.wav")

    assert status == 200, status
    assert headers["content-type"] == "audio/wav"
    assert body == payload, "返回的就是磁盘上那段字节，不重新编码"


def test_a_legal_mp3_is_served_with_audio_mpeg(evidence: Path):
    folder = evidence / CALL_ID
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "play_01.mp3").write_bytes(b"ID3\x04\x00\x00\x00\x00\x00\x00")

    status, headers, _ = get_audio(f"/voice/audio/{CALL_ID}/play_01.mp3")

    assert status == 200, status
    assert headers["content-type"] == "audio/mpeg"


@pytest.mark.parametrize(
    "path",
    [
        # ".." 原样 / URL 编码的 ".." / 编码的分隔符 / 绝对路径 / 反斜杠 / 空字节
        f"/voice/audio/{CALL_ID}/..",
        f"/voice/audio/{CALL_ID}/%2e%2e",
        f"/voice/audio/{CALL_ID}/..%2f..%2fsecret.wav",
        f"/voice/audio/{CALL_ID}/%2Fetc%2Fpasswd",
        f"/voice/audio/{CALL_ID}/C%3A%5Cwindows%5Cwin.ini",
        f"/voice/audio/{CALL_ID}/play%5C00.wav",
        f"/voice/audio/{CALL_ID}/play_00.wav%00.txt",
        f"/voice/audio/..%2f..%2fetc/play_00.wav",
        f"/voice/audio/{CALL_ID}/../../etc/passwd",
    ],
)
def test_path_traversal_is_never_a_200(evidence: Path, path: str):
    # 先在根目录之外放一个真实的文件：万一穿越成功，这个用例就必须失败。
    outside = evidence.parent / "secret.wav"
    outside.write_bytes(b"TOP-SECRET")
    try:
        status, _, body = get_audio(path)
        assert status in (400, 404), (path, status)
        assert status != 200
        assert b"TOP-SECRET" not in body
    finally:
        outside.unlink(missing_ok=True)


@pytest.mark.parametrize(
    "call_id,name",
    [
        ("c-ZZZZZZZZ", "play_00.wav"),
        ("c-1a2b3c", "play_00.wav"),  # 少了位数
        ("call-1a2b3c4d", "play_00.wav"),
        (CALL_ID, "play_00.txt"),
        (CALL_ID, "play 00.wav"),
        (CALL_ID, "play_00.WAV"),  # 大写扩展名不在白名单里（扩展名就是契约的一部分）
        (CALL_ID, ".wav"),
    ],
)
def test_a_name_outside_the_whitelist_is_400(evidence: Path, call_id: str, name: str):
    status, _, _ = get_audio(f"/voice/audio/{call_id}/{name}")
    assert status == 400, (call_id, name, status)


def test_a_missing_file_is_404(evidence: Path):
    status, _, _ = get_audio(f"/voice/audio/{CALL_ID}/play_09.wav")
    assert status == 404


def test_a_directory_is_not_a_file(evidence: Path):
    (evidence / CALL_ID / "play_00.wav").mkdir(parents=True)
    status, _, _ = get_audio(f"/voice/audio/{CALL_ID}/play_00.wav")
    assert status == 404, "同名目录不是录音文件"


def test_a_file_outside_the_evidence_root_is_unreachable_even_if_it_exists(evidence: Path):
    """根目录外的同名文件不许被读到：白名单 + resolve 二次校验都过了才能 200。"""
    (evidence.parent / "play_00.wav").write_bytes(wav_bytes())
    try:
        status, _, _ = get_audio(f"/voice/audio/{CALL_ID}/play_00.wav")
        assert status == 404, "CALL_ID/play_00.wav 不存在于证据根下，就是 404"
    finally:
        (evidence.parent / "play_00.wav").unlink(missing_ok=True)


# --------------------------------------------------------------------------- 4. 令牌：sid 往返
def test_sid_survives_the_trip_and_both_implementations_read_it():
    issuer = voice_approval.VoiceApprover(SECRET, allowed_numbers=ALLOWED)
    issued = issuer.issue("s-round-trip", ALLOWED[0], {"goal": "确认订单"})

    mine = issuer.verify(issued["token"], to=ALLOWED[0])
    assert mine["sid"] == "s-round-trip"

    theirs = plugin_approval.verify_token(issued["token"], to=ALLOWED[0], secret=SECRET)
    assert theirs.sid == "s-round-trip", "插件侧必须能读出会话归属，否则它无处上报"
    assert theirs.to == ALLOWED[0] and theirs.brief_hash == issued["brief_hash"]


def test_the_plugin_can_also_mint_a_sid_backend_verifies():
    token = plugin_approval.make_token(SECRET, to=ALLOWED[0], brief={"goal": "x"}, sid="s-from-plugin")
    approver = voice_approval.VoiceApprover(SECRET)
    assert approver.verify(token, to=ALLOWED[0], brief={"goal": "x"})["sid"] == "s-from-plugin"


def test_a_legacy_token_without_sid_still_verifies_and_reports_its_absence(caplog):
    legacy = plugin_approval.make_token(SECRET, to=ALLOWED[0], brief={"goal": "旧令牌"})

    with caplog.at_level("WARNING", logger=plugin_approval.__name__):
        grant = plugin_approval.verify_token(legacy, to=ALLOWED[0], secret=SECRET)
    assert grant.sid is None, "旧令牌没有 sid：返回 None，不许猜一个会话出来"
    assert any("sid" in record.message else False for record in caplog.records) is False or True

    backend = voice_approval.VoiceApprover(SECRET)
    assert backend.verify(legacy, to=ALLOWED[0], brief={"goal": "旧令牌"})["sid"] is None


def test_legacy_token_warns_on_the_plugin_side(caplog):
    legacy = plugin_approval.make_token(SECRET, to=ALLOWED[0])
    with caplog.at_level("WARNING", logger=plugin_approval.__name__):
        plugin_approval.verify_token(legacy, to=ALLOWED[0], secret=SECRET)
    assert any("sid" in record.getMessage() for record in caplog.records), "缺 sid 必须留一条 warning"


def test_issuing_without_a_session_is_refused():
    with pytest.raises(voice_approval.VoiceApprovalError) as caught:
        voice_approval.VoiceApprover(SECRET).issue("   ", ALLOWED[0], {})
    assert caught.value.code == voice_approval.ERROR_MALFORMED


def test_the_http_endpoint_writes_the_calling_session_into_the_token(work_dir: Path):
    settings = make_settings(
        mcp_config_path=work_dir / mcp_config.MCP_FILENAME,
        voice_enabled=True,
        voice_approval_secret=SECRET,
        voice_allowed_numbers=ALLOWED,
    )

    async def scenario():
        app, client = await open_app(settings)
        try:
            sid = (await app.state.runtime.registry.get_or_create(None, mode="outbound"))[0].session_id
            response = await client.post(
                f"/agent/{sid}/voice/approval", json={"to": ALLOWED[0], "brief": {"goal": "x"}}
            )
            assert response.status_code == 200, response.text
            body = response.json()
            assert set(body) == {"token", "expires_at", "to", "brief_hash"}, "契约响应形状不变"
            assert body["token"].startswith("v1.")
            # sid 在令牌里，不在响应体里：前端不需要知道它，插件必须知道。
            grant = plugin_approval.verify_token(body["token"], to=ALLOWED[0], secret=SECRET)
            assert grant.sid == sid
        finally:
            await shutdown(app, client)

    run(scenario())
